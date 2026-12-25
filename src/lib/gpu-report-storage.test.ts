import assert from "node:assert/strict";
import test from "node:test";
import type postgres from "postgres";
import {
  buildGpuAllocationRows,
  buildGpuRollups,
  storeGpuReport,
} from "./gpu-report-storage";
import { attachAllocationsToLatest, queryGpuAllocations } from "./gpu-allocations";
import type { NormalizedGpuMetric, NormalizedGpuReport } from "./gpu-report";
import type { GpuLatest } from "./gpu-types";

type GpuAllocationRow = ReturnType<typeof buildGpuAllocationRows>["rows"][number];

function gpu(overrides: Partial<NormalizedGpuMetric> = {}): NormalizedGpuMetric {
  return {
    index: 0,
    name: "NVIDIA H200",
    gpu_util: 40,
    mem_used_mb: 50,
    mem_total_mb: 100,
    temperature_c: null,
    power_draw_w: null,
    power_limit_w: null,
    dead_proc_mem_mb: null,
    recovery_action: null,
    remapped_rows_failure: null,
    ecc_uncorrected: null,
    allocations: null,
    ...overrides,
  };
}

test("rollups count utilization samples apart from memory samples", () => {
  const bucket = new Date("2026-10-22T00:00:00Z");
  const rollups = buildGpuRollups(
    [
      gpu({ index: 0, gpu_util: 40 }),
      gpu({ index: 1, gpu_util: null, mem_used_mb: 100 }),
      gpu({ index: 2, name: null, gpu_util: 10 }),
    ],
    "h200-ci-2",
    bucket,
  );
  assert.deepEqual(rollups, [
    {
      time_bucket: bucket,
      hostname: "h200-ci-2",
      gpu_name: "NVIDIA H200",
      mem_pct_sum: 150,
      gpu_util_sum: 40,
      gpu_util_count: 1,
      sample_count: 2,
    },
    {
      time_bucket: bucket,
      hostname: "h200-ci-2",
      gpu_name: "Unknown",
      mem_pct_sum: 50,
      gpu_util_sum: 10,
      gpu_util_count: 1,
      sample_count: 1,
    },
  ]);
});

test("rollups give zero-memory GPUs a 0% memory sample", () => {
  const [rollup] = buildGpuRollups([gpu({ mem_total_mb: 0 })], "h", new Date(0));
  assert.equal(rollup.mem_pct_sum, 0);
});

test("buildGpuAllocationRows tracks idle K8s GPUs separately from unreporting GPUs", () => {
  const reportedAt = new Date("2026-12-10T00:00:00Z");
  const update = buildGpuAllocationRows(
    [
      gpu({ index: 0, allocations: null }),
      gpu({ index: 1, allocations: [] }),
      gpu({
        index: 2,
        allocations: [
          {
            allocation_key: "job-1",
            kind: "public",
            pod_name: "buildkite-job-1-abc",
            pipeline: "ci",
            build_number: 100,
            job_uuid: "job-1",
            job_url: "https://buildkite.com/vllm/ci/builds/100#job-1",
            queue: "b200-k8s-hami",
            mem_quota_mb: 40000,
            mem_used_mb: 12000,
          },
        ],
      }),
    ],
    "gpu-node-1",
    reportedAt,
  );
  assert.deepEqual(update.reportedGpuIndices, [1, 2]);
  assert.equal(update.rows.length, 1);
  assert.equal(update.rows[0].hostname, "gpu-node-1");
  assert.equal(update.rows[0].gpu_index, 2);
  assert.equal(update.rows[0].allocation_key, "job-1");
  assert.equal(update.rows[0].reported_at, reportedAt);
});

test("allocation lifecycle: create -> replace -> empty removal -> collection failure through storeGpuReport and read path", async () => {
  let table: GpuAllocationRow[] = [];

  // Stateful fake postgres.Sql honoring DELETE/INSERT/SELECT on gpu_allocations
  const makeTx = () => {
    const fn = ((
      first: TemplateStringsArray | GpuAllocationRow[] | Record<string, unknown>,
      ...params: unknown[]
    ) => {
      // Called as tx(rows, ...columns) helper to wrap INSERT values synchronously
      if (!Array.isArray(first) || !("raw" in first)) {
        return { __rows: first };
      }
      const sql = first.join(" ");
      if (sql.includes("DELETE FROM gpu_allocations")) {
        const hostname = String(params[0]);
        const reportedIndices = new Set((params[1] as number[]) ?? []);
        table = table.filter(
          (r) => !(r.hostname === hostname && reportedIndices.has(r.gpu_index)),
        );
        return Promise.resolve([]);
      }
      if (sql.includes("INSERT INTO gpu_allocations")) {
        const payload = params[0] as { __rows: GpuAllocationRow[] };
        table.push(...payload.__rows.map((r) => ({ ...r })));
        return Promise.resolve([]);
      }
      if (sql.includes("FROM gpu_allocations")) {
        return Promise.resolve(table.map((r) => ({ ...r })));
      }
      return Promise.resolve([]);
    }) as unknown as postgres.Sql;
    (fn as unknown as Record<string, unknown>).json = (v: unknown) => v;
    (fn as unknown as Record<string, unknown>).begin = async (
      cb: (tx: postgres.Sql) => Promise<unknown>,
    ) => cb(fn);
    return fn;
  };

  const fakeDb = makeTx();
  const baseReport = (
    allocations: NormalizedGpuMetric["allocations"],
  ): NormalizedGpuReport => ({
    hostname: "gpu-shared-1",
    gpus: [gpu({ index: 0, mem_used_mb: 50000, mem_total_mb: 184320, allocations })],
    host: null,
    reporter_status: "ok",
    last_error: null,
    node_conditions: null,
    mig_slices: null,
    root_owned_slots: null,
    allocatable_gpus: 20,
    capacity_gpus: 20,
    gpu_query_hung: null,
    gpu_query_error: null,
    docker_ok: null,
    docker_error: null,
    fabric_ok: null,
    fabric_error: null,
    network_probes: null,
    xids: null,
  });

  const makeAlloc = (key: string, memUsed: number) => ({
    allocation_key: key,
    kind: "public" as const,
    pod_name: `buildkite-${key}-abc`,
    pipeline: "ci" as const,
    build_number: 110001,
    job_uuid: key,
    job_url: `https://buildkite.com/vllm/ci/builds/110001#${key}`,
    queue: "b200-k8s-hami",
    mem_quota_mb: 40960,
    mem_used_mb: memUsed,
  });

  const latestAt = (iso: string): GpuLatest[] => [
    {
      hostname: "gpu-shared-1",
      gpu_index: 0,
      gpu_name: "NVIDIA B200",
      gpu_util: 60,
      mem_used_mb: 50000,
      mem_total_mb: 184320,
      temperature_c: 55,
      power_draw_w: 400,
      power_limit_w: 1000,
      reported_at: iso,
    },
  ];

  // 1. Creation: 2 allocations written and read back
  const t0 = new Date("2026-12-10T10:00:00Z");
  await storeGpuReport(
    baseReport([makeAlloc("job-1", 20000), makeAlloc("job-2", 15000)]),
    t0,
    fakeDb,
  );
  let stored = await queryGpuAllocations(fakeDb as never);
  let attached = attachAllocationsToLatest(latestAt(t0.toISOString()), stored, new Map());
  assert.deepEqual(
    attached[0].allocations?.map((a) => a.allocation_key),
    ["job-1", "job-2"],
  );

  // 2. Replacement: atomic replace leaves only job-3
  const t1 = new Date("2026-12-10T10:00:30Z");
  await storeGpuReport(baseReport([makeAlloc("job-3", 30000)]), t1, fakeDb);
  stored = await queryGpuAllocations(fakeDb as never);
  attached = attachAllocationsToLatest(latestAt(t1.toISOString()), stored, new Map());
  assert.deepEqual(
    attached[0].allocations?.map((a) => a.allocation_key),
    ["job-3"],
  );

  // 3. Collection failure (allocations omitted / null): preserves existing row until >2 min stale
  const t2 = new Date("2026-12-10T10:01:30Z");
  await storeGpuReport(baseReport(null), t2, fakeDb);
  stored = await queryGpuAllocations(fakeDb as never);
  assert.equal(stored.length, 1);
  attached = attachAllocationsToLatest(latestAt(t2.toISOString()), stored, new Map());
  assert.equal(attached[0].allocations?.length, 1);

  const tStale = new Date("2026-12-10T10:03:00Z");
  attached = attachAllocationsToLatest(latestAt(tStale.toISOString()), stored, new Map());
  assert.equal(attached[0].allocations, undefined);

  // 4. Empty removal (allocations: []): deletes host rows cleanly
  const t3 = new Date("2026-12-10T10:03:30Z");
  await storeGpuReport(baseReport([]), t3, fakeDb);
  stored = await queryGpuAllocations(fakeDb as never);
  assert.equal(stored.length, 0);
  attached = attachAllocationsToLatest(latestAt(t3.toISOString()), stored, new Map());
  assert.equal(attached[0].allocations, undefined);

  // 5. Mixed-GPU partial update: GPU 0 has a stored job; a follow-up report with
  // GPU 0 allocations=null and GPU 1 allocations=[] preserves GPU 0's allocation.
  const t4 = new Date("2026-12-10T10:04:00Z");
  await storeGpuReport(baseReport([makeAlloc("job-keep", 25000)]), t4, fakeDb);
  const t5 = new Date("2026-12-10T10:04:30Z");
  await storeGpuReport(
    {
      ...baseReport(null),
      gpus: [
        gpu({ index: 0, mem_used_mb: 25000, mem_total_mb: 184320, allocations: null }),
        gpu({ index: 1, mem_used_mb: 0, mem_total_mb: 184320, allocations: [] }),
      ],
    },
    t5,
    fakeDb,
  );
  stored = await queryGpuAllocations(fakeDb as never);
  assert.equal(stored.length, 1);
  assert.equal(stored[0].gpu_index, 0);
  assert.equal(stored[0].allocation_key, "job-keep");
});
