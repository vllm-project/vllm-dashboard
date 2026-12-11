import assert from "node:assert/strict";
import test from "node:test";
import {
  ALLOCATION_STALE_GAP_MS,
  attachAllocationsToLatest,
  normalizeStoredAllocationRow,
  queryAgentLabelsByPodNames,
  queryGpuAllocations,
  queryLatestEnrichedGpuAllocations,
  toPublicGpuAllocation,
  type AgentPodLabel,
  type StoredGpuAllocationRow,
} from "./gpu-allocations";
import type { GpuLatest } from "./gpu-types";
import { selectLatestAgentSnapshots } from "./gpu-data";

function storedRow(
  overrides: Partial<StoredGpuAllocationRow> = {},
): StoredGpuAllocationRow {
  return {
    hostname: "gpu-node-1",
    gpu_index: 0,
    allocation_key: "01a26301-1111",
    kind: "public",
    pod_name: "buildkite-01a26301-1111-abcde",
    pipeline: "ci",
    build_number: 109990,
    job_uuid: "01a26301-1111",
    job_url: "https://buildkite.com/vllm/ci/builds/109990#01a26301-1111",
    queue: "b200-k8s-hami",
    mem_quota_mb: 40000,
    mem_used_mb: 28400,
    reported_at: "2026-12-10T12:00:00.000Z",
    ...overrides,
  };
}

function gpuLatest(overrides: Partial<GpuLatest> = {}): GpuLatest {
  return {
    hostname: "gpu-node-1",
    gpu_index: 0,
    gpu_name: "NVIDIA B200",
    gpu_util: 65,
    mem_used_mb: 28400,
    mem_total_mb: 184320,
    temperature_c: 55,
    power_draw_w: 400,
    power_limit_w: 1000,
    reported_at: "2026-12-10T12:00:10.000Z",
    ...overrides,
  };
}

test("normalizeStoredAllocationRow coerces Date and numeric strings cleanly", () => {
  const row = normalizeStoredAllocationRow({
    hostname: "gpu-node-1",
    gpu_index: "2",
    allocation_key: "other:deadbeef",
    kind: "other",
    pod_name: "  ",
    pipeline: null,
    build_number: null,
    job_uuid: null,
    job_url: null,
    queue: null,
    mem_quota_mb: "90000",
    mem_used_mb: "45123.5",
    reported_at: new Date("2026-12-10T12:00:00.000Z"),
  });
  assert.equal(row.gpu_index, 2);
  assert.equal(row.kind, "other");
  assert.equal(row.pod_name, null);
  assert.equal(row.mem_quota_mb, 90000);
  assert.equal(row.mem_used_mb, 45123.5);
  assert.equal(row.reported_at, "2026-12-10T12:00:00.000Z");
});

test("toPublicGpuAllocation enriches allowlisted public jobs and strips pod_name", () => {
  const labels = new Map<string, AgentPodLabel>([
    [
      "buildkite-01a26301-1111-abcde",
      { jobLabel: "(B200) V1 Attention Shard 1/8", buildNumber: 109990 },
    ],
  ]);
  const pub = toPublicGpuAllocation(
    storedRow({ build_number: null }),
    labels,
  );
  assert.equal(pub.kind, "public");
  assert.equal(pub.job_label, "(B200) V1 Attention Shard 1/8");
  assert.equal(pub.build_number, 109990);
  assert.equal("pod_name" in pub, false);
});

test("toPublicGpuAllocation anonymizes non-allowlisted pipelines and 'other' rows", () => {
  const labels = new Map<string, AgentPodLabel>([
    ["secret-pod", { jobLabel: "Private Benchmark", buildNumber: 42 }],
  ]);
  const nonAllowlisted = toPublicGpuAllocation(
    storedRow({
      kind: "public",
      pod_name: "secret-pod",
      pipeline: "private-pipeline",
      job_url: "https://buildkite.com/vllm/private-pipeline/builds/42#abc",
    }),
    labels,
  );
  assert.deepEqual(nonAllowlisted, {
    allocation_key: "01a26301-1111",
    kind: "other",
    pipeline: null,
    build_number: null,
    job_uuid: null,
    job_label: null,
    job_url: null,
    queue: null,
    mem_quota_mb: 40000,
    mem_used_mb: 28400,
  });
});

test("attachAllocationsToLatest attaches fresh rows and drops stale ones past ALLOCATION_STALE_GAP_MS", () => {
  const gpuTime = new Date("2026-12-10T12:05:00.000Z").getTime();
  const justFresh = new Date(gpuTime - ALLOCATION_STALE_GAP_MS).toISOString();
  const justStale = new Date(gpuTime - ALLOCATION_STALE_GAP_MS - 1).toISOString();

  const result = attachAllocationsToLatest(
    [
      gpuLatest({ gpu_index: 0, reported_at: new Date(gpuTime).toISOString() }),
      gpuLatest({ gpu_index: 1, reported_at: new Date(gpuTime).toISOString() }),
      gpuLatest({ hostname: "h200-ci-1", gpu_index: 0, reported_at: new Date(gpuTime).toISOString() }),
    ],
    [
      storedRow({ gpu_index: 0, reported_at: justFresh }),
      storedRow({ gpu_index: 1, reported_at: justStale }),
    ],
    new Map(),
  );

  assert.equal(result[0].allocations?.length, 1);
  assert.equal(result[1].allocations, undefined);
  assert.equal(result[2].allocations, undefined);
});

type AllocDb = Parameters<typeof queryGpuAllocations>[0];

function stubDb(run: () => Promise<unknown>): AllocDb {
  return (async () => run()) as unknown as AllocDb;
}

test("queryGpuAllocations returns empty when gpu_allocations table is absent (42P01)", async () => {
  const db = stubDb(async () => {
    throw Object.assign(new Error('relation "gpu_allocations" does not exist'), {
      code: "42P01",
    });
  });
  assert.deepEqual(await queryGpuAllocations(db), []);
});

test("queryGpuAllocations propagates unexpected DB errors", async () => {
  const db = stubDb(async () => {
    throw new Error("connection reset");
  });
  await assert.rejects(queryGpuAllocations(db), /connection reset/);
});

test("queryAgentLabelsByPodNames skips DB when pod list is empty and deduplicates inputs", async () => {
  let called = 0;
  const db = (async () => {
    called++;
    return [{ pod_name: "pod-a", job_label: "Step A", build_number: 7 }];
  }) as unknown as AllocDb;

  const empty = await queryAgentLabelsByPodNames([], db);
  assert.equal(empty.size, 0);
  assert.equal(called, 0);

  const labels = await queryAgentLabelsByPodNames(["pod-a", "pod-a", ""], db);
  assert.equal(called, 1);
  assert.deepEqual(labels.get("pod-a"), { jobLabel: "Step A", buildNumber: 7 });
});

test("ALLOCATION_STALE_GAP_MS is 2 minutes and normalizeStoredAllocationRow handles public & string timestamps", () => {
  assert.equal(ALLOCATION_STALE_GAP_MS, 120_000);
  const row = normalizeStoredAllocationRow({
    hostname: "gpu-node-1",
    gpu_index: 0,
    allocation_key: "j1",
    kind: "public",
    pod_name: "pod-1",
    pipeline: "ci",
    build_number: null,
    job_uuid: "j1",
    job_url: "https://buildkite.com/vllm/ci/builds/1#j1",
    queue: "b200-k8s-hami",
    mem_quota_mb: 40000,
    mem_used_mb: null,
    reported_at: "2026-12-10T12:00:00.000Z",
  });
  assert.equal(row.kind, "public");
  assert.equal(row.build_number, null);
  assert.equal(row.mem_used_mb, null);
  assert.equal(row.reported_at, "2026-12-10T12:00:00.000Z");
});

test("toPublicGpuAllocation strips identity on kind='other' even with allowlisted pipeline, and handles missing enrichment", () => {
  const otherWithPipeline = toPublicGpuAllocation(
    storedRow({ kind: "other", pipeline: "ci", pod_name: "p1" }),
    new Map([["p1", { jobLabel: "Leak", buildNumber: 9 }]]),
  );
  assert.equal(otherWithPipeline.kind, "other");
  assert.equal(otherWithPipeline.pipeline, null);
  assert.equal(otherWithPipeline.job_label, null);

  const nullPipeline = toPublicGpuAllocation(
    storedRow({ kind: "public", pipeline: null }),
    new Map(),
  );
  assert.equal(nullPipeline.kind, "other");

  const unenriched = toPublicGpuAllocation(
    storedRow({ kind: "public", build_number: null, pod_name: "missing-pod" }),
    new Map(),
  );
  assert.equal(unenriched.kind, "public");
  assert.equal(unenriched.build_number, null);
  assert.equal(unenriched.job_label, null);
});

test("attachAllocationsToLatest preserves empty input, multiple allocations per GPU, and drops invalid timestamps", () => {
  const base = [gpuLatest({ gpu_index: 0 }), gpuLatest({ gpu_index: 1 })];
  const untouched = attachAllocationsToLatest(base, [], new Map());
  assert.equal(untouched.length, 2);
  assert.equal(untouched[0].allocations, undefined);

  const labels = new Map<string, AgentPodLabel>([
    ["pod-1", { jobLabel: "Step 1", buildNumber: 100 }],
    ["pod-2", { jobLabel: "Step 2", buildNumber: 101 }],
  ]);
  const multi = attachAllocationsToLatest(
    [
      gpuLatest({ gpu_index: 0, reported_at: "2026-12-10T12:00:10.000Z" }),
      gpuLatest({ gpu_index: 1, reported_at: "not-a-date" }),
      gpuLatest({ gpu_index: 2, reported_at: "2026-12-10T12:00:10.000Z" }),
    ],
    [
      storedRow({ gpu_index: 0, allocation_key: "j1", pod_name: "pod-1" }),
      storedRow({ gpu_index: 0, allocation_key: "j2", pod_name: "pod-2" }),
      storedRow({ gpu_index: 1, allocation_key: "j3", reported_at: "2026-12-10T12:00:00.000Z" }),
      storedRow({ gpu_index: 2, allocation_key: "j4", reported_at: "not-a-date" }),
    ],
    labels,
  );
  assert.equal(multi[0].allocations?.length, 2);
  assert.deepEqual(
    multi[0].allocations?.map((a) => a.job_label),
    ["Step 1", "Step 2"],
  );
  assert.equal(multi[1].allocations, undefined);
  assert.equal(multi[2].allocations, undefined);
});

test("queryLatestEnrichedGpuAllocations queries labels only for non-null public pod names", async () => {
  const seenParams: unknown[][] = [];
  let callIndex = 0;
  const db = (async (_strings: TemplateStringsArray, ...params: unknown[]) => {
    seenParams.push(params);
    if (callIndex++ === 0) {
      return [
        storedRow({ allocation_key: "j1", kind: "public", pod_name: "pod-pub" }),
        storedRow({ allocation_key: "j2", kind: "public", pod_name: null }),
        storedRow({ allocation_key: "other:1", kind: "other", pod_name: "pod-priv" }),
      ];
    }
    return [{ pod_name: "pod-pub", job_label: "Public Step", build_number: 55 }];
  }) as unknown as AllocDb;

  const { rows, labelsByPod } = await queryLatestEnrichedGpuAllocations(db);
  assert.equal(rows.length, 3);
  assert.deepEqual(seenParams[1], [["pod-pub"]]);
  assert.deepEqual(labelsByPod.get("pod-pub"), {
    jobLabel: "Public Step",
    buildNumber: 55,
  });
});

test("queryAgentLabelsByPodNames filters empty strings before querying Postgres", async () => {
  let captured: unknown[] = [];
  const db = (async (_strings: TemplateStringsArray, ...params: unknown[]) => {
    captured = params;
    return [];
  }) as unknown as AllocDb;
  await queryAgentLabelsByPodNames(["", "pod-x", "pod-x"], db);
  assert.deepEqual(captured, [["pod-x"]]);
});

test("selectLatestAgentSnapshots keeps the newest host when an agent moves between hosts", () => {
  const { hostnames, agents } = selectLatestAgentSnapshots([
    {
      gpu_hostname: "host-a",
      agent_name: "agent-1",
      hostname: "host-a",
      queues: ["h200"],
      job_id: "old-job",
      job_label: "Old job",
      build_number: 1,
      job_url: "https://buildkite.com/vllm/ci/builds/1#old-job",
      polled_at: "2026-12-10T10:00:00Z",
    },
    {
      gpu_hostname: "host-b",
      agent_name: "agent-1",
      hostname: "host-b",
      queues: ["h200"],
      job_id: "new-job",
      job_label: "New job",
      build_number: 2,
      job_url: "https://buildkite.com/vllm/ci/builds/2#new-job",
      polled_at: "2026-12-10T10:30:00Z",
    },
  ]);

  assert.deepEqual(hostnames, ["host-a", "host-b"]);
  assert.equal(agents.length, 1);
  assert.equal(agents[0].hostname, "host-b");
  assert.equal(agents[0].job?.id, "new-job");
});
