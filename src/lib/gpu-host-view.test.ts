import assert from "node:assert/strict";
import test from "node:test";
import {
  HOST_STALE_MINUTES,
  HOST_UNREPORTING_MINUTES,
  allocationDisplayName,
  analyzeHostAllocations,
  buildHostRows,
  computeCompactSegmentHeights,
  computePopoverPosition,
  withoutRetiredHosts,
  diskUsedPct,
  hostHealthDotStatus,
  hostReportStatus,
  indexHostsByName,
  isAllocationNearCap,
  isContainerPlumbingMount,
  isHamiSharedHost,
  isRamBackedMount,
  shouldToggleRowOnKeyDown,
  sortHostRows,
  unattributedGpuMemoryMb,
  worstAlertableDisk,
} from "./gpu-host-view";
import type { GpuLatest, HostLatest } from "./gpu-types";
import type { NormalizedDiskMetric } from "./gpu-report";

function gpu(overrides: Partial<GpuLatest> = {}): GpuLatest {
  return {
    hostname: "h200-ci-1",
    gpu_index: 0,
    gpu_name: "NVIDIA H200",
    gpu_util: 10,
    mem_used_mb: 1000,
    mem_total_mb: 143771,
    temperature_c: 40,
    power_draw_w: 100,
    power_limit_w: 700,
    reported_at: "2026-09-02T19:00:00.000Z",
    ...overrides,
  };
}

const gpuType = (name: string | null) => name ?? "Unknown";

test("a host stays fresh right up to the stale threshold", () => {
  assert.equal(hostReportStatus(0), "fresh");
  assert.equal(hostReportStatus(HOST_STALE_MINUTES), "fresh");
});

test("a host turns stale past five minutes and unreporting past ten", () => {
  assert.equal(hostReportStatus(HOST_STALE_MINUTES + 1), "stale");
  assert.equal(hostReportStatus(HOST_UNREPORTING_MINUTES), "stale");
  assert.equal(hostReportStatus(HOST_UNREPORTING_MINUTES + 1), "unreporting");
});

test("hostHealthDotStatus marks fresh cordoned hosts as cordoned and preserves silence states", () => {
  assert.equal(hostHealthDotStatus("fresh", false), "fresh");
  assert.equal(hostHealthDotStatus("fresh", true), "cordoned");
  assert.equal(hostHealthDotStatus("stale", false), "stale");
  assert.equal(hostHealthDotStatus("stale", true), "stale");
  assert.equal(hostHealthDotStatus("unreporting", false), "unreporting");
  assert.equal(hostHealthDotStatus("unreporting", true), "unreporting");
});

test("host temperature is the hottest GPU, not an average", () => {
  const rows = buildHostRows(
    [
      gpu({ gpu_index: 0, temperature_c: 41 }),
      gpu({ gpu_index: 1, temperature_c: 87 }),
      gpu({ gpu_index: 2, temperature_c: 52 }),
    ],
    gpuType,
  );
  assert.equal(rows.length, 1);
  assert.equal(rows[0].maxTemperatureC, 87);
});

test("host power sums only the GPUs that reported it", () => {
  const rows = buildHostRows(
    [
      gpu({ gpu_index: 0, power_draw_w: 120, power_limit_w: 700 }),
      gpu({ gpu_index: 1, power_draw_w: null, power_limit_w: null }),
      gpu({ gpu_index: 2, power_draw_w: 80, power_limit_w: 700 }),
    ],
    gpuType,
  );
  assert.equal(rows[0].powerDrawW, 200);
  assert.equal(rows[0].powerLimitW, 1400);
});

test("hosts reporting no temperature or power stay null rather than zero", () => {
  const rows = buildHostRows(
    [gpu({ temperature_c: null, power_draw_w: null, power_limit_w: null })],
    gpuType,
  );
  assert.equal(rows[0].maxTemperatureC, null);
  assert.equal(rows[0].powerDrawW, null);
  assert.equal(rows[0].powerLimitW, null);
});

test("host utilization averages only the GPUs that reported it", () => {
  const [row] = buildHostRows(
    [
      gpu({ gpu_index: 0, gpu_util: 40 }),
      gpu({ gpu_index: 1, gpu_util: null }),
      gpu({ gpu_index: 2, gpu_util: 60 }),
    ],
    gpuType,
  );
  assert.equal(row.gpuUtil, 50);
  assert.deepEqual(row.gpus.map((g) => g.gpuUtil), [40, null, 60]);
});

test("host totals add every GPU and keep the newest report", () => {
  const [row] = buildHostRows(
    [
      gpu({ gpu_index: 0, mem_used_mb: 100, mem_total_mb: 1000, reported_at: "2026-09-02T19:00:00.000Z" }),
      gpu({ gpu_index: 1, mem_used_mb: 200, mem_total_mb: 2000, reported_at: "2026-09-02T19:01:00.000Z" }),
    ],
    gpuType,
  );
  assert.equal(row.gpuCount, 2);
  assert.equal(row.memUsedMb, 300);
  assert.equal(row.memTotalMb, 3000);
  assert.equal(row.lastSeen, "2026-09-02T19:01:00.000Z");
});

test("a host with no GPU utilization stays null and sorts last", () => {
  const rows = buildHostRows(
    [
      gpu({ hostname: "mithril-h200-1", gpu_util: null }),
      gpu({ hostname: "h200-ci-1", gpu_util: 0 }),
      gpu({ hostname: "h200-ci-2", gpu_util: 30 }),
    ],
    gpuType,
  );
  assert.equal(rows.find((r) => r.hostname === "mithril-h200-1")?.gpuUtil, null);
  for (const direction of ["asc", "desc"] as const) {
    assert.equal(sortHostRows(rows, new Map(), "gpuUtil", direction).at(-1)?.hostname, "mithril-h200-1");
  }
});

test("hosts are sorted, GPUs ordered by index, last seen is the newest report", () => {
  const rows = buildHostRows(
    [
      gpu({ hostname: "h200-ci-2", gpu_index: 1, reported_at: "2026-09-02T19:00:30.000Z" }),
      gpu({ hostname: "h200-ci-2", gpu_index: 0, reported_at: "2026-09-02T19:00:00.000Z" }),
      gpu({ hostname: "dgxb200-01", gpu_index: 0 }),
    ],
    gpuType,
  );
  assert.deepEqual(rows.map((r) => r.hostname), ["dgxb200-01", "h200-ci-2"]);
  assert.deepEqual(rows[1].gpus.map((g) => g.index), [0, 1]);
  assert.equal(rows[1].lastSeen, "2026-09-02T19:00:30.000Z");
});

function disk(overrides: Partial<NormalizedDiskMetric> = {}): NormalizedDiskMetric {
  return {
    mount_point: "/",
    device: "/dev/nvme0n1p2",
    fstype: "ext4",
    role: "system",
    used_bytes: 50,
    total_bytes: 100,
    error: null,
    ...overrides,
  };
}

test("worstAlertableDisk picks the fullest alertable mount", () => {
  const worst = worstAlertableDisk([
    disk({ mount_point: "/", role: "system", used_bytes: 40 }),
    disk({ mount_point: "/data", role: "data", used_bytes: 90 }),
    disk({ mount_point: "/workspace", role: "workspace", used_bytes: 70 }),
  ]);
  assert.equal(worst?.disk.mount_point, "/data");
  assert.equal(worst?.usedPct, 90);
});

test("worstAlertableDisk counts 'other' mounts like every other role", () => {
  const worst = worstAlertableDisk([
    disk({ mount_point: "/mnt/local", role: "other", used_bytes: 99 }),
    disk({ mount_point: "/", role: "system", used_bytes: 40 }),
  ]);
  assert.equal(worst?.disk.mount_point, "/mnt/local");
});

test("worstAlertableDisk skips error mounts with no usage values", () => {
  const worst = worstAlertableDisk([
    disk({
      mount_point: "/data",
      role: "data",
      used_bytes: null,
      total_bytes: null,
      error: "i/o error",
    }),
    disk({ mount_point: "/", role: "system", used_bytes: 40 }),
  ]);
  assert.equal(worst?.disk.mount_point, "/");
});

test("worstAlertableDisk returns null without usable mounts", () => {
  assert.equal(worstAlertableDisk(null), null);
  assert.equal(worstAlertableDisk([]), null);
  assert.equal(
    worstAlertableDisk([
      disk({ used_bytes: null, total_bytes: null, error: "i/o error" }),
    ]),
    null,
  );
});

test("diskUsedPct guards against zero totals and missing values", () => {
  assert.equal(diskUsedPct(disk({ used_bytes: 25, total_bytes: 100 })), 25);
  assert.equal(diskUsedPct(disk({ used_bytes: 0, total_bytes: 0 })), null);
  assert.equal(
    diskUsedPct(disk({ used_bytes: null, total_bytes: null })),
    null,
  );
});

test("isRamBackedMount flags tmpfs and ramfs only", () => {
  assert.equal(isRamBackedMount(disk({ fstype: "tmpfs" })), true);
  assert.equal(isRamBackedMount(disk({ fstype: "ramfs" })), true);
  assert.equal(isRamBackedMount(disk({ fstype: "ext4" })), false);
  assert.equal(isRamBackedMount(disk({ fstype: "overlay" })), false);
});

test("isContainerPlumbingMount hides pod plumbing but keeps real mounts", () => {
  // Overlay snapshots duplicate the underlying disk.
  assert.equal(
    isContainerPlumbingMount(disk({ device: "overlay_0-569", mount_point: null })),
    true,
  );
  // Per-container shm and kubelet service-account volumes multiply per pod.
  assert.equal(
    isContainerPlumbingMount(
      disk({ mount_point: "/run/containerd/io.containerd.grpc.v1.cri/sandboxes/abc/shm" }),
    ),
    true,
  );
  assert.equal(
    isContainerPlumbingMount(
      disk({ mount_point: "/var/lib/kubelet/pods/0102f2e2/volumes/kubernetes.io~projected/kube-api-access-gjhj7" }),
    ),
    true,
  );
  assert.equal(isContainerPlumbingMount(disk({ mount_point: "/run/lock" })), true);
  // Real host mounts stay visible.
  assert.equal(isContainerPlumbingMount(disk({ mount_point: "/" })), false);
  assert.equal(isContainerPlumbingMount(disk({ mount_point: "/data" })), false);
  assert.equal(isContainerPlumbingMount(disk({ mount_point: "/dev/shm" })), false);
  assert.equal(isContainerPlumbingMount(disk({ mount_point: "/run" })), false);
});

function hostLatest(overrides: Partial<HostLatest> = {}): HostLatest {
  return {
    hostname: "h200-ci-1",
    cpu_util: 42,
    cpu_count: 64,
    ram_used_bytes: 96,
    ram_total_bytes: 256,
    ram_available_bytes: 160,
    disks: null,
    reporter_status: "ok",
    last_error: null,
    node_conditions: null,
    mig_slices: null,
    reported_at: "2026-09-02T19:00:00.000Z",
    ...overrides,
  };
}

test("indexHostsByName keeps one row per host, the newest one", () => {
  const map = indexHostsByName([
    hostLatest({ cpu_util: 10, reported_at: "2026-09-02T18:59:00.000Z" }),
    hostLatest({ hostname: "h200-ci-2" }),
    hostLatest({ cpu_util: 55, reported_at: "2026-09-02T19:00:00.000Z" }),
  ]);
  assert.equal(map.size, 2);
  assert.equal(map.get("h200-ci-1")?.cpu_util, 55);
  assert.equal(map.get("h200-ci-2")?.cpu_util, 42);
});

function sortableFixture(): { rows: ReturnType<typeof buildHostRows>; hosts: Map<string, HostLatest> } {
  const rows = buildHostRows(
    [
      gpu({ hostname: "h200-ci-1", gpu_util: 20, temperature_c: 61, mem_used_mb: 1000 }),
      gpu({ hostname: "h200-ci-2", gpu_util: 90, temperature_c: null, mem_used_mb: 2000 }),
      gpu({ hostname: "dgxb200-01", gpu_util: 50, temperature_c: 75, mem_used_mb: 500 }),
    ],
    gpuType,
  );
  const hosts = indexHostsByName([
    hostLatest({ hostname: "h200-ci-1", cpu_util: 42 }),
    hostLatest({
      hostname: "h200-ci-2",
      cpu_util: 10,
      disks: [disk({ mount_point: "/data", role: "data", used_bytes: 90, total_bytes: 100 })],
    }),
  ]);
  return { rows, hosts };
}

test("sortHostRows orders by average GPU utilization in both directions", () => {
  const { rows, hosts } = sortableFixture();
  assert.deepEqual(
    sortHostRows(rows, hosts, "gpuUtil", "desc").map((r) => r.hostname),
    ["h200-ci-2", "dgxb200-01", "h200-ci-1"],
  );
  assert.deepEqual(
    sortHostRows(rows, hosts, "gpuUtil", "asc").map((r) => r.hostname),
    ["h200-ci-1", "dgxb200-01", "h200-ci-2"],
  );
});

test("sortHostRows keeps rows with no value last in both directions", () => {
  const { rows, hosts } = sortableFixture();
  assert.deepEqual(
    sortHostRows(rows, hosts, "gpuTemp", "desc").map((r) => r.hostname),
    ["dgxb200-01", "h200-ci-1", "h200-ci-2"],
  );
  assert.deepEqual(
    sortHostRows(rows, hosts, "gpuTemp", "asc").map((r) => r.hostname),
    ["h200-ci-1", "dgxb200-01", "h200-ci-2"],
  );
});

test("sortHostRows reads host-level metrics from the joined host row", () => {
  const { rows, hosts } = sortableFixture();
  // dgxb200-01 has no host row at all, so it sorts last on cpu; on disk both
  // h200-ci-1 (no disks reported) and dgxb200-01 are null and tie-break by name.
  assert.deepEqual(
    sortHostRows(rows, hosts, "cpu", "desc").map((r) => r.hostname),
    ["h200-ci-1", "h200-ci-2", "dgxb200-01"],
  );
  assert.deepEqual(
    sortHostRows(rows, hosts, "disk", "desc").map((r) => r.hostname),
    ["h200-ci-2", "dgxb200-01", "h200-ci-1"],
  );
});

test("sortHostRows sorts hostnames alphabetically and never mutates the input", () => {
  const { rows, hosts } = sortableFixture();
  const before = rows.map((r) => r.hostname);
  assert.deepEqual(
    sortHostRows(rows, hosts, "host", "desc").map((r) => r.hostname),
    ["h200-ci-2", "h200-ci-1", "dgxb200-01"],
  );
  assert.deepEqual(rows.map((r) => r.hostname), before);
});

const RETIRED_AT = "2026-01-10T12:00:00.000Z";
const BEFORE = "2026-01-08T00:00:00.000Z";
const AFTER = "2026-01-12T00:00:00.000Z";

function visibleNames(
  latest: GpuLatest[],
  hosts: HostLatest[],
  retiredAt: Map<string, string>,
): { latest: string[]; hosts: string[]; table: string[] } {
  const out = withoutRetiredHosts(latest, hosts, retiredAt);
  return {
    latest: out.latest.map((r) => r.hostname),
    hosts: out.hosts.map((r) => r.hostname),
    // The page's host table is built from the GPU rows.
    table: buildHostRows(out.latest, gpuType).map((r) => r.hostname),
  };
}

test("withoutRetiredHosts hides a retired host that has not reported since", () => {
  const retiredAt = new Map([["node-a", RETIRED_AT]]);
  const names = visibleNames(
    [gpu({ hostname: "node-a", reported_at: BEFORE }), gpu({ hostname: "node-b", reported_at: AFTER })],
    [hostLatest({ hostname: "node-a", reported_at: BEFORE }), hostLatest({ hostname: "node-b", reported_at: AFTER })],
    retiredAt,
  );
  assert.deepEqual(names, { latest: ["node-b"], hosts: ["node-b"], table: ["node-b"] });
});

test("withoutRetiredHosts walks a host through retired, back, and retired again", () => {
  const gpus = [gpu({ hostname: "node-a", reported_at: BEFORE })];
  const host = [hostLatest({ hostname: "node-a", reported_at: BEFORE })];
  // Not retired: shown though silent (it stays badged Unreporting).
  assert.deepEqual(visibleNames(gpus, host, new Map()).table, ["node-a"]);
  // Retired, still silent: hidden.
  assert.deepEqual(visibleNames(gpus, host, new Map([["node-a", RETIRED_AT]])).table, []);
  // Back with only a heartbeat (no GPU report since): its stale GPU rows show too.
  const heartbeat = [hostLatest({ hostname: "node-a", reported_at: AFTER })];
  assert.deepEqual(visibleNames(gpus, heartbeat, new Map([["node-a", RETIRED_AT]])), {
    latest: ["node-a"],
    hosts: ["node-a"],
    table: ["node-a"],
  });
  // Back with only GPU rows: shown, host row too.
  const freshGpus = [gpu({ hostname: "node-a", reported_at: AFTER })];
  assert.deepEqual(visibleNames(freshGpus, host, new Map([["node-a", RETIRED_AT]])).hosts, ["node-a"]);
  // Retired again after that report: hidden again.
  const later = "2026-01-13T00:00:00.000Z";
  assert.deepEqual(visibleNames(freshGpus, heartbeat, new Map([["node-a", later]])).table, []);
});

test("withoutRetiredHosts matches mixed case, whole names only, and the exact retirement time", () => {
  // The worker stores retired names lowercased; reporters may not.
  const retiredAt = new Map([["node-a", RETIRED_AT]]);
  const names = visibleNames(
    [gpu({ hostname: "Node-A", reported_at: RETIRED_AT }), gpu({ hostname: "node-a2", reported_at: BEFORE })],
    [],
    retiredAt,
  );
  assert.deepEqual(names.latest, ["node-a2"]);
  // A mixed-case host that reported after its retirement is back.
  const back = visibleNames([gpu({ hostname: "Node-A", reported_at: AFTER })], [], retiredAt);
  assert.deepEqual(back.latest, ["Node-A"]);
});

test("isHamiSharedHost detects HAMi nodes by allocatable_gpus > physical gpuCount", () => {
  assert.equal(isHamiSharedHost({ gpuCount: 8 }, { allocatable_gpus: 80 }), true);
  assert.equal(isHamiSharedHost({ gpuCount: 8 }, { allocatable_gpus: 8 }), false);
  assert.equal(isHamiSharedHost({ gpuCount: 0 }, { allocatable_gpus: 8 }), false);
  assert.equal(isHamiSharedHost({ gpuCount: 8 }, { allocatable_gpus: null }), false);
  assert.equal(isHamiSharedHost({ gpuCount: 8 }, undefined), false);
});

test("unattributedGpuMemoryMb flags excess VRAM >= 512 MiB only when every allocation has live memory", () => {
  const pubAlloc = (memUsedMb: number | null) => ({
    allocation_key: "j1",
    kind: "public" as const,
    pipeline: "ci",
    build_number: 10,
    job_uuid: "j1",
    job_label: "Step 1",
    job_url: "https://buildkite.com/vllm/ci/builds/10#j1",
    queue: "b200-k8s-hami",
    mem_quota_mb: 40000,
    mem_used_mb: memUsedMb,
  });

  assert.equal(
    unattributedGpuMemoryMb({ memUsedMb: 20511, allocations: [pubAlloc(20000)] }),
    0,
  );
  assert.equal(
    unattributedGpuMemoryMb({ memUsedMb: 20512, allocations: [pubAlloc(20000)] }),
    512,
  );
  assert.equal(
    unattributedGpuMemoryMb({ memUsedMb: 50000, allocations: [pubAlloc(null)] }),
    0,
  );
  assert.equal(
    unattributedGpuMemoryMb({ memUsedMb: 50000, allocations: undefined }),
    0,
  );
});

test("isAllocationNearCap checks 90% of quota or 90% of card capacity", () => {
  assert.equal(isAllocationNearCap({ mem_quota_mb: 40000, mem_used_mb: 36000 }, 180000), true);
  assert.equal(isAllocationNearCap({ mem_quota_mb: 40000, mem_used_mb: 35999 }, 180000), false);
  assert.equal(isAllocationNearCap({ mem_quota_mb: 0, mem_used_mb: 162000 }, 180000), true);
  assert.equal(isAllocationNearCap({ mem_quota_mb: 0, mem_used_mb: 100 }, 180000), false);
  assert.equal(isAllocationNearCap({ mem_quota_mb: 0, mem_used_mb: 100 }, 0), false);
  assert.equal(isAllocationNearCap({ mem_quota_mb: 40000, mem_used_mb: null }, 180000), false);
});

test("allocationDisplayName falls back from job_label to pipeline #build and anonymizes 'other'", () => {
  assert.equal(
    allocationDisplayName({
      kind: "other",
      job_label: "should-never-show",
      pipeline: "private-pipeline",
      build_number: 5,
    }),
    "Other workload",
  );
  assert.equal(
    allocationDisplayName({
      kind: "public",
      job_label: "(B200) V1 Attention",
      pipeline: "ci",
      build_number: 100,
    }),
    "(B200) V1 Attention",
  );
  assert.equal(
    allocationDisplayName({
      kind: "public",
      job_label: null,
      pipeline: "vllm-omni",
      build_number: 22271,
    }),
    "vllm-omni #22271",
  );
  assert.equal(
    allocationDisplayName({
      kind: "public",
      job_label: null,
      pipeline: "ci",
      build_number: null,
    }),
    "ci",
  );
  assert.equal(
    allocationDisplayName({
      kind: "public",
      job_label: null,
      pipeline: null,
      build_number: 42,
    }),
    "Buildkite job",
  );
});

test("analyzeHostAllocations assigns consistent colors across multi-GPU jobs and picks primary queue", () => {
  const mk = (key: string, queue: string | null, kind: "public" | "other" = "public") => ({
    allocation_key: key,
    kind,
    pipeline: kind === "public" ? "ci" : null,
    build_number: kind === "public" ? 1 : null,
    job_uuid: kind === "public" ? key : null,
    job_label: null,
    job_url: null,
    queue,
    mem_quota_mb: 40000,
    mem_used_mb: 10000,
  });

  // Idle / bare-metal host reports hasAllocations = false
  const empty = analyzeHostAllocations({
    gpus: [
      {
        index: 0,
        gpuUtil: 0,
        memUsedMb: 0,
        memTotalMb: 180000,
        temperatureC: 35,
        powerDrawW: 100,
        powerLimitW: 1000,
        allocations: [],
      },
    ],
  });
  assert.equal(empty.hasAllocations, false);
  assert.equal(empty.distinctJobs, 0);
  assert.equal(empty.primaryQueue, null);

  const summary = analyzeHostAllocations({
    gpus: [
      {
        index: 0,
        gpuUtil: 50,
        memUsedMb: 10000,
        memTotalMb: 180000,
        temperatureC: 50,
        powerDrawW: 200,
        powerLimitW: 1000,
        allocations: [
          mk("job-a", "b200-k8s-hami"),
          mk("other:1", "private-queue", "other"),
          mk("other:2", "private-queue", "other"),
        ],
      },
      {
        index: 1,
        gpuUtil: 50,
        memUsedMb: 10000,
        memTotalMb: 180000,
        temperatureC: 50,
        powerDrawW: 200,
        powerLimitW: 1000,
        allocations: [mk("job-a", "b200-k8s-hami"), mk("job-b", "b200-k8s"), mk("job-c", "b200-k8s")],
      },
    ],
  });

  assert.equal(summary.hasAllocations, true);
  assert.equal(summary.distinctJobs, 5);
  // Tie between b200-k8s-hami (2) and b200-k8s (2) keeps first encountered; private-queue ignored
  assert.equal(summary.primaryQueue, "b200-k8s-hami");
  assert.equal(summary.gpuCountByKey.get("job-a"), 2);
  assert.equal(summary.gpuCountByKey.get("job-b"), 1);
  assert.equal(summary.colorIndexByKey.get("job-a"), 0);
  assert.equal(summary.colorIndexByKey.get("job-b"), 1);
  assert.equal(summary.colorIndexByKey.has("other:1"), false);
});

test("unattributedGpuMemoryMb surfaces busy unallocated GPU when host reports allocations", () => {
  assert.equal(
    unattributedGpuMemoryMb({ memUsedMb: 50000, allocations: undefined }, false),
    0,
  );
  assert.equal(
    unattributedGpuMemoryMb({ memUsedMb: 50000, allocations: undefined }, true),
    50000,
  );
  assert.equal(
    unattributedGpuMemoryMb({ memUsedMb: 200, allocations: undefined }, true),
    0,
  );
});

test("computePopoverPosition flips below near top of viewport and clamps horizontally", () => {
  // First table row near top: not enough space above -> flip below
  const topRow = computePopoverPosition(
    { left: 500, top: 120, bottom: 162, width: 14 },
    { width: 1440, height: 900 },
  );
  assert.equal(topRow.placement, "below");
  assert.equal(topRow.top, 170);
  assert.equal(topRow.bottom, null);
  assert.ok(topRow.maxHeight >= 120 && topRow.maxHeight <= 440);

  // Short viewport caps maxHeight to available vertical space so tall lists scroll
  const tightRow = computePopoverPosition(
    { left: 500, top: 100, bottom: 142, width: 14 },
    { width: 1440, height: 340 },
  );
  assert.equal(tightRow.placement, "below");
  assert.equal(tightRow.maxHeight, 340 - 142 - 8 - 12);

  // Mid-table row: opens above
  const midRow = computePopoverPosition(
    { left: 500, top: 500, bottom: 542, width: 14 },
    { width: 1440, height: 900 },
  );
  assert.equal(midRow.placement, "above");
  assert.equal(midRow.top, null);
  assert.equal(midRow.bottom, 408);
  assert.equal(midRow.maxHeight, 440);

  // Near left & right edges: clamped inside [12, width - 320 - 12]
  const leftEdge = computePopoverPosition(
    { left: 20, top: 500, bottom: 542, width: 14 },
    { width: 1000, height: 900 },
  );
  assert.equal(leftEdge.left, 12);

  const rightEdge = computePopoverPosition(
    { left: 980, top: 500, bottom: 542, width: 14 },
    { width: 1000, height: 900 },
  );
  assert.equal(rightEdge.left, 1000 - 320 - 12);
});

test("shouldToggleRowOnKeyDown ignores keyboard activation on nested links", () => {
  const rowEl = { tagName: "TR" };
  const linkEl = { tagName: "A" };
  assert.equal(
    shouldToggleRowOnKeyDown({ key: "Enter", target: rowEl, currentTarget: rowEl }),
    true,
  );
  assert.equal(
    shouldToggleRowOnKeyDown({ key: " ", target: rowEl, currentTarget: rowEl }),
    true,
  );
  assert.equal(
    shouldToggleRowOnKeyDown({ key: "Tab", target: rowEl, currentTarget: rowEl }),
    false,
  );
  assert.equal(
    shouldToggleRowOnKeyDown({ key: "Enter", target: linkEl, currentTarget: rowEl }),
    false,
  );
  assert.equal(
    shouldToggleRowOnKeyDown({ key: " ", target: linkEl, currentTarget: rowEl }),
    false,
  );
});

test("computeCompactSegmentHeights fits 90% + five 2% allocations inside a 100% budget", () => {
  const heights = computeCompactSegmentHeights([90, 2, 2, 2, 2, 2]);
  assert.equal(heights.length, 6);
  const sum = heights.reduce((acc, h) => acc + h, 0);
  assert.ok(Math.abs(sum - 100) < 1e-6, `expected sum ~100, got ${sum}`);
  for (const h of heights) {
    assert.ok(h > 0, `every segment must remain visible, got ${h}`);
  }
  // Under-budget shares keep their min-clamped heights without scaling up
  assert.deepEqual(computeCompactSegmentHeights([20, 2]), [20, 6]);
  assert.deepEqual(computeCompactSegmentHeights([]), []);
});
