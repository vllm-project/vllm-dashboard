import assert from "node:assert/strict";
import test from "node:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { GpuHostTable } from "./gpu-host-table";
import type { HostLatest } from "../lib/gpu-types";
import type { NormalizedDiskMetric } from "../lib/gpu-report";
import type { HostRow } from "../lib/gpu-host-view";

const NOW = new Date("2026-09-02T19:05:00.000Z").getTime();

function hostRow(overrides: Partial<HostRow> = {}): HostRow {
  return {
    hostname: "h200-ci-1",
    gpuType: "H200",
    gpuCount: 2,
    gpuUtil: 120,
    memUsedMb: 2000,
    memTotalMb: 287542,
    maxTemperatureC: 61,
    powerDrawW: 300,
    powerLimitW: 1400,
    lastSeen: "2026-09-02T19:04:00.000Z",
    gpus: [
      {
        index: 0,
        gpuUtil: 55,
        memUsedMb: 1000,
        memTotalMb: 143771,
        temperatureC: 61,
        powerDrawW: 300,
        powerLimitW: 700,
      },
      {
        index: 1,
        gpuUtil: 65,
        memUsedMb: 1000,
        memTotalMb: 143771,
        temperatureC: 58,
        powerDrawW: null,
        powerLimitW: null,
      },
    ],
    ...overrides,
  };
}

function disk(overrides: Partial<NormalizedDiskMetric> = {}): NormalizedDiskMetric {
  return {
    mount_point: "/",
    device: "/dev/nvme0n1p2",
    fstype: "ext4",
    role: "system",
    used_bytes: 40 * 1024 ** 3,
    total_bytes: 100 * 1024 ** 3,
    error: null,
    ...overrides,
  };
}

function hostLatest(overrides: Partial<HostLatest> = {}): HostLatest {
  return {
    hostname: "h200-ci-1",
    cpu_util: 42,
    cpu_count: 64,
    ram_used_bytes: 96 * 1024 ** 3,
    ram_total_bytes: 256 * 1024 ** 3,
    ram_available_bytes: 160 * 1024 ** 3,
    disks: [disk()],
    reporter_status: "ok",
    last_error: null,
    node_conditions: null,
    mig_slices: null,
    reported_at: "2026-09-02T19:04:30.000Z",
    ...overrides,
  };
}

function render(
  hostRows: HostRow[],
  hosts: HostLatest[],
  defaultExpanded: string | null = null,
): string {
  return renderToStaticMarkup(
    createElement(GpuHostTable, {
      hostRows,
      hosts,
      now: NOW,
      defaultExpanded,
    }),
  );
}

test("a fresh host renders a health dot, hostname, and metric bars", () => {
  const markup = render([hostRow()], [hostLatest()]);

  assert.match(markup, /bg-emerald-500[^>]*title="fresh" aria-label="Status: fresh"/);
  assert.match(markup, /h200-ci-1/);
  assert.doesNotMatch(markup, /Stale|Unreporting/);
  // CPU 42%, RAM 37.5% -> 38%, disk 40%.
  assert.match(markup, />42%</);
  assert.match(markup, />38%</);
  assert.match(markup, />40%</);
});

test("a fresh cordoned node shows a yellow dot without dimming the row", () => {
  const markup = render(
    [hostRow({ hostname: "gpu-node-1" })],
    [
      hostLatest({
        hostname: "gpu-node-1",
        node_conditions: {
          ready: true,
          disk_pressure: false,
          memory_pressure: false,
          pid_pressure: false,
          unschedulable: true,
        },
      }),
    ],
  );

  assert.match(markup, /bg-amber-500[^>]*title="cordoned" aria-label="Status: cordoned"/);
  assert.doesNotMatch(markup, /aria-label="Status: fresh"/);
  assert.doesNotMatch(markup, /opacity-50/);
  assert.doesNotMatch(markup, /Stale|Unreporting/);
  assert.match(markup, />just now</);
});

test("a fresh uncordoned node keeps the green dot", () => {
  const markup = render(
    [hostRow({ hostname: "gpu-node-2" })],
    [
      hostLatest({
        hostname: "gpu-node-2",
        node_conditions: {
          ready: true,
          disk_pressure: false,
          memory_pressure: false,
          pid_pressure: false,
          unschedulable: false,
        },
      }),
    ],
  );

  assert.match(markup, /bg-emerald-500[^>]*title="fresh" aria-label="Status: fresh"/);
});

test("a cordoned node that stops reporting still shows stale or unreporting", () => {
  const cordoned = {
    ready: true,
    disk_pressure: false,
    memory_pressure: false,
    pid_pressure: false,
    unschedulable: true,
  };
  const markup = render(
    [
      hostRow({
        hostname: "gpu-node-stale",
        lastSeen: "2026-09-02T18:58:00.000Z",
      }),
      hostRow({
        hostname: "gpu-node-dead",
        lastSeen: "2026-09-02T18:40:00.000Z",
      }),
    ],
    [
      hostLatest({ hostname: "gpu-node-stale", node_conditions: cordoned }),
      hostLatest({ hostname: "gpu-node-dead", node_conditions: cordoned }),
    ],
  );

  assert.match(markup, /bg-amber-500[^>]*title="stale" aria-label="Status: stale"/);
  assert.match(markup, /bg-red-500[^>]*title="unreporting" aria-label="Status: unreporting"/);
  assert.doesNotMatch(markup, /aria-label="Status: cordoned"/);
  assert.match(markup, />Stale</);
  assert.match(markup, />Unreporting</);
});

test("initial render with now=0 still shows a yellow dot for a cordoned node", () => {
  const markup = renderToStaticMarkup(
    createElement(GpuHostTable, {
      hostRows: [hostRow({ hostname: "gpu-node-1" })],
      hosts: [
        hostLatest({
          hostname: "gpu-node-1",
          node_conditions: {
            ready: true,
            disk_pressure: false,
            memory_pressure: false,
            pid_pressure: false,
            unschedulable: true,
          },
        }),
      ],
      now: 0,
    }),
  );

  assert.match(markup, /bg-amber-500[^>]*title="cordoned" aria-label="Status: cordoned"/);
});

test("stale and unreporting hosts keep their badges and dot colors", () => {
  const markup = render(
    [
      hostRow({
        hostname: "h200-ci-stale",
        lastSeen: "2026-09-02T18:58:00.000Z",
      }),
      hostRow({
        hostname: "h200-ci-dead",
        lastSeen: "2026-09-02T18:40:00.000Z",
      }),
    ],
    [],
  );

  assert.match(markup, /aria-label="Status: stale"/);
  assert.match(markup, /aria-label="Status: unreporting"/);
  assert.match(markup, />Stale</);
  assert.match(markup, />Unreporting</);
  assert.match(markup, />7m ago</);
  assert.match(markup, />25m ago</);
});

test("a host without host metrics shows empty cells and a graceful drill-down", () => {
  const markup = render([hostRow()], [], "h200-ci-1");

  // CPU, RAM, and Disk cells all render the em-dash empty state.
  const dashes = markup.match(/>—</g) ?? [];
  assert.ok(dashes.length >= 3, `expected >= 3 empty cells, got ${dashes.length}`);
  assert.match(markup, /No host-level metrics reported yet/);
  // GPU detail still renders in the drill-down.
  assert.match(markup, /GPU 0/);
  assert.match(markup, /No disk metrics reported/);
});

test("the disk cell shows the worst mount, including an 'other' mount", () => {
  const markup = render(
    [hostRow()],
    [
      hostLatest({
        disks: [
          disk({
            mount_point: "/dev/shm",
            device: "tmpfs",
            fstype: "tmpfs",
            role: "other",
            used_bytes: 99 * 1024 ** 3,
          }),
          disk({
            mount_point: "/data",
            device: "/dev/nvme1n1",
            role: "data",
            used_bytes: 60 * 1024 ** 3,
          }),
        ],
      }),
    ],
  );

  // The 99% mount drives the cell even though its role is 'other'.
  assert.match(markup, />99%</);
});

test("tmpfs mounts are labeled as RAM-backed in the drill-down", () => {
  const markup = render(
    [hostRow()],
    [
      hostLatest({
        disks: [
          disk({
            mount_point: "/dev/shm",
            device: "tmpfs",
            fstype: "tmpfs",
            role: "other",
            used_bytes: 10 * 1024 ** 3,
          }),
        ],
      }),
    ],
    "h200-ci-1",
  );

  assert.match(markup, /\/dev\/shm/);
  assert.match(markup, /RAM-backed/);
});

test("the drill-down surfaces a degraded reporter and its last error", () => {
  const markup = render(
    [hostRow()],
    [
      hostLatest({
        reporter_status: "degraded",
        last_error: "nvidia-smi timed out after 30s",
      }),
    ],
    "h200-ci-1",
  );

  assert.match(markup, /reporter: degraded/);
  assert.match(markup, /last error: nvidia-smi timed out after 30s/);
});

test("a cordoned-but-Ready node is visibly marked as both", () => {
  const markup = render(
    [hostRow()],
    [
      hostLatest({
        node_conditions: {
          ready: true,
          disk_pressure: true,
          memory_pressure: false,
          pid_pressure: false,
          unschedulable: true,
        },
      }),
    ],
    "h200-ci-1",
  );

  assert.match(markup, />Ready</);
  assert.match(markup, />Cordoned</);
  assert.match(markup, />DiskPressure</);
  assert.doesNotMatch(markup, /MemoryPressure/);
});

test("a NotReady node renders the NotReady chip", () => {
  const markup = render(
    [hostRow()],
    [
      hostLatest({
        node_conditions: {
          ready: false,
          disk_pressure: false,
          memory_pressure: true,
          pid_pressure: false,
          unschedulable: false,
        },
      }),
    ],
    "h200-ci-1",
  );

  assert.match(markup, />NotReady</);
  assert.match(markup, />MemoryPressure</);
  assert.doesNotMatch(markup, />Cordoned</);
});

test("mounts with a per-mount error show the error instead of a bar", () => {
  const markup = render(
    [hostRow()],
    [
      hostLatest({
        disks: [
          disk({
            mount_point: "/mnt/ephemeral",
            device: "/dev/nvme2n1",
            role: "workspace",
            used_bytes: null,
            total_bytes: null,
            error: "i/o error while statfs",
          }),
        ],
      }),
    ],
    "h200-ci-1",
  );

  assert.match(markup, /\/mnt\/ephemeral/);
  assert.match(markup, /i\/o error while statfs/);
});

test("the drill-down lists per-GPU utilization, memory, and temperature", () => {
  const markup = render([hostRow()], [hostLatest()], "h200-ci-1");

  assert.match(markup, /GPU 0/);
  assert.match(markup, /GPU 1/);
  assert.match(markup, />55%</);
  assert.match(markup, />65%</);
  assert.match(markup, /61°C/);
});

test("an empty roster keeps the deployment hint", () => {
  const markup = render([], []);

  assert.match(markup, /No GPU data found/);
});

test("the drill-down hides container plumbing mounts and says how many", () => {
  const markup = render(
    [hostRow()],
    [
      hostLatest({
        disks: [
          disk({ mount_point: "/" }),
          disk({ mount_point: "/data", device: "/dev/md127", role: "data" }),
          disk({ device: "overlay_0-569", mount_point: null, role: "other" }),
          disk({
            mount_point:
              "/run/containerd/io.containerd.grpc.v1.cri/sandboxes/abc123/shm",
            device: "shm",
            fstype: "tmpfs",
            role: "other",
          }),
          disk({
            mount_point:
              "/var/lib/kubelet/pods/0102f2e2/volumes/kubernetes.io~projected/kube-api-access-gjhj7",
            device: "tmpfs",
            fstype: "tmpfs",
            role: "other",
          }),
        ],
      }),
    ],
    "h200-ci-1",
  );

  assert.match(markup, /\/data/);
  assert.doesNotMatch(markup, /overlay_0-569/);
  assert.doesNotMatch(markup, /sandboxes/);
  assert.doesNotMatch(markup, /kube-api-access/);
  assert.match(markup, /3 container\/pod mounts hidden/);
});

test("HAMi shared host renders badge, clickable quota segments, unattributed VRAM, and dual-layer drill-down", () => {
  const sharedRow = hostRow({
    hostname: "gpu-shared-1",
    gpuType: "B200",
    gpuCount: 2,
    gpus: [
      {
        index: 0,
        gpuUtil: 72,
        memUsedMb: 60000,
        memTotalMb: 184320,
        temperatureC: 60,
        powerDrawW: 500,
        powerLimitW: 1000,
        allocations: [
          {
            allocation_key: "job-1",
            kind: "public",
            pipeline: "ci",
            build_number: 109990,
            job_uuid: "job-1",
            job_label: "(B200) V1 Attention Shard 1/8",
            job_url: "https://buildkite.com/vllm/ci/builds/109990#job-1",
            queue: "b200-k8s-hami",
            mem_quota_mb: 40960,
            mem_used_mb: 38000,
          },
          {
            allocation_key: "job-2",
            kind: "public",
            pipeline: "vllm-omni",
            build_number: 22271,
            job_uuid: "job-2",
            job_label: null,
            job_url: "https://buildkite.com/vllm/vllm-omni/builds/22271#job-2",
            queue: "b200-k8s-hami",
            mem_quota_mb: 40960,
            mem_used_mb: 10000,
          },
          {
            allocation_key: "other:abc123",
            kind: "other",
            pipeline: null,
            build_number: null,
            job_uuid: null,
            job_label: null,
            job_url: null,
            queue: null,
            mem_quota_mb: 40960,
            mem_used_mb: 10000,
          },
        ],
      },
      {
        index: 1,
        gpuUtil: 0,
        memUsedMb: 0,
        memTotalMb: 184320,
        temperatureC: 35,
        powerDrawW: 100,
        powerLimitW: 1000,
        allocations: [],
      },
    ],
  });

  const markup = render(
    [sharedRow],
    [hostLatest({ hostname: "gpu-shared-1", allocatable_gpus: 20 })],
    "gpu-shared-1",
  );

  // HAMi badge + active jobs subline
  assert.match(markup, />HAMi</);
  assert.match(markup, /b200-k8s-hami · 3 active jobs/);
  // Clickable Buildkite links on both compact bars and drill-down
  assert.match(markup, /href="https:\/\/buildkite\.com\/vllm\/ci\/builds\/109990#job-1"/);
  assert.match(markup, /href="https:\/\/buildkite\.com\/vllm\/vllm-omni\/builds\/22271#job-2"/);
  // Step name + pending label fallback + anonymized other workload
  assert.match(markup, /\(B200\) V1 Attention Shard 1\/8/);
  assert.match(markup, /vllm-omni #22271/);
  assert.match(markup, /pending label/);
  assert.match(markup, /Other workload/);
  // Unattributed VRAM (60000 - 58000 = 2000 MiB >= 512)
  assert.match(markup, /Unattributed GPU memory/);
  // Idle GPU 1 in drill-down
  assert.match(markup, /Idle — 0 \/ 180\.0 GB allocated/);
});

test("HAMi host with missing allocations and busy VRAM renders solid bar instead of Idle", () => {
  const busyWithoutAllocations = hostRow({
    hostname: "gpu-shared-no-alloc",
    gpuType: "B200",
    gpuCount: 2,
    gpus: [
      {
        index: 0,
        gpuUtil: 80,
        memUsedMb: 50000,
        memTotalMb: 184320,
        temperatureC: 62,
        powerDrawW: 520,
        powerLimitW: 1000,
      },
      {
        index: 1,
        gpuUtil: 0,
        memUsedMb: 0,
        memTotalMb: 184320,
        temperatureC: 35,
        powerDrawW: 100,
        powerLimitW: 1000,
      },
    ],
  });

  const markup = render(
    [busyWithoutAllocations],
    [hostLatest({ hostname: "gpu-shared-no-alloc", allocatable_gpus: 20 })],
    "gpu-shared-no-alloc",
  );

  // Keeps HAMi badge and explains allocation breakdown is unavailable, while
  // showing actual VRAM (48.8 GB / 180.0 GB) and never labeling a busy card Idle.
  assert.match(markup, />HAMi</);
  assert.match(markup, /48\.8 GB \/ 180\.0 GB/);
  assert.match(markup, /Allocation breakdown unavailable or no active jobs/);
  assert.doesNotMatch(markup, /Idle —/);
});

test("sibling GPU without pods but with 50000 MiB VRAM renders Unattributed GPU memory instead of Idle", () => {
  const mixedHost = hostRow({
    hostname: "gpu-shared-mixed",
    gpuType: "B200",
    gpuCount: 2,
    gpus: [
      {
        index: 0,
        gpuUtil: 50,
        memUsedMb: 40000,
        memTotalMb: 184320,
        temperatureC: 58,
        powerDrawW: 400,
        powerLimitW: 1000,
        allocations: [
          {
            allocation_key: "job-1",
            kind: "public",
            pipeline: "ci",
            build_number: 110001,
            job_uuid: "job-1",
            job_label: "V1 Attention",
            job_url: "https://buildkite.com/vllm/ci/builds/110001#job-1",
            queue: "b200-k8s-hami",
            mem_quota_mb: 40960,
            mem_used_mb: 40000,
          },
        ],
      },
      {
        index: 1,
        gpuUtil: 60,
        memUsedMb: 50000,
        memTotalMb: 184320,
        temperatureC: 60,
        powerDrawW: 450,
        powerLimitW: 1000,
        // No allocation rows for GPU 1 while host is actively reporting allocations
      },
    ],
  });

  const markup = render(
    [mixedHost],
    [hostLatest({ hostname: "gpu-shared-mixed", allocatable_gpus: 20 })],
    "gpu-shared-mixed",
  );

  assert.match(markup, /Unattributed GPU memory/);
  assert.match(markup, /48\.8 GB/);
  assert.doesNotMatch(markup, /Idle —/);
});

test("non-HAMi Kubernetes host keeps the original single-bar look even when allocations are present", () => {
  const nonHamiRow = hostRow({
    hostname: "gpu-unshared-1",
    gpuType: "B200",
    gpuCount: 2,
    gpus: [
      {
        index: 0,
        gpuUtil: 55,
        memUsedMb: 40000,
        memTotalMb: 184320,
        temperatureC: 58,
        powerDrawW: 400,
        powerLimitW: 1000,
        allocations: [
          {
            allocation_key: "job-1",
            kind: "public",
            pipeline: "ci",
            build_number: 110022,
            job_uuid: "job-1",
            job_label: "(B200) V1 Attention",
            job_url: "https://buildkite.com/vllm/ci/builds/110022#job-1",
            queue: "b200-k8s",
            mem_quota_mb: 184320,
            mem_used_mb: 40000,
          },
        ],
      },
      {
        index: 1,
        gpuUtil: 0,
        memUsedMb: 0,
        memTotalMb: 184320,
        temperatureC: 35,
        powerDrawW: 100,
        powerLimitW: 1000,
      },
    ],
  });

  // allocatable_gpus === gpuCount (2 === 2) -> not a HAMi shared node
  const markup = render(
    [nonHamiRow],
    [hostLatest({ hostname: "gpu-unshared-1", allocatable_gpus: 2 })],
    "gpu-unshared-1",
  );

  // Keeps the original look: no HAMi badge, no active-jobs subline, no segmented
  // allocation links or dual-layer drill-down table.
  assert.doesNotMatch(markup, />HAMi</);
  assert.doesNotMatch(markup, /active job/);
  assert.doesNotMatch(markup, /GPU Allocations \(solid = live VRAM/);
  assert.doesNotMatch(markup, /buildkite\.com\/vllm\/ci\/builds\/110022/);
  // Still renders original live VRAM tooltip and drill-down memory ratio.
  assert.match(markup, /39\.1 GB \/ 180\.0 GB/);
});
