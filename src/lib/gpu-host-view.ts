import type { GpuAllocation, GpuLatest, HostLatest } from "./gpu-types";
import type { NormalizedDiskMetric } from "./gpu-report";

/** A host is dimmed as Stale once its newest report is this old. */
export const HOST_STALE_MINUTES = 5;
/** A host is badged Unreporting once its newest report is this old. */
export const HOST_UNREPORTING_MINUTES = 10;
/**
 * Minimum excess live VRAM (MiB) above summed pod live memory before showing
 * an "Unattributed GPU memory" sliver (absorbs driver context & scrape skew).
 */
export const UNATTRIBUTED_VRAM_THRESHOLD_MB = 512;

export type HostReportStatus = "fresh" | "stale" | "unreporting";
export type HostHealthDotStatus = HostReportStatus | "cordoned";

/**
 * Freshness of a host's newest report. "Unreporting" says only that no report
 * arrived, never that the machine is down: a stopped timer, a broken
 * nvidia-smi, a bad secret or an ingestion failure look identical from here.
 */
export function hostReportStatus(minutesAgo: number): HostReportStatus {
  if (minutesAgo > HOST_UNREPORTING_MINUTES) return "unreporting";
  if (minutesAgo > HOST_STALE_MINUTES) return "stale";
  return "fresh";
}

/**
 * Dot status in the host summary table. Reporting silence takes precedence
 * over a Kubernetes cordon so a silent cordoned node keeps its stale/red
 * indicator; a fresh cordoned node shows yellow instead of green.
 */
export function hostHealthDotStatus(
  reportStatus: HostReportStatus,
  cordoned: boolean,
): HostHealthDotStatus {
  if (reportStatus !== "fresh") return reportStatus;
  return cordoned ? "cordoned" : "fresh";
}

export interface HostGpuRow {
  index: number;
  /** Null when the GPU can't report utilization (MIG without DCGM). */
  gpuUtil: number | null;
  memUsedMb: number;
  memTotalMb: number;
  temperatureC: number | null;
  powerDrawW: number | null;
  powerLimitW: number | null;
  allocations?: GpuAllocation[];
}

export interface HostRow {
  hostname: string;
  gpuType: string;
  gpuCount: number;
  /** Average over the GPUs that reported utilization; null if none did. */
  gpuUtil: number | null;
  memUsedMb: number;
  memTotalMb: number;
  /** Hottest GPU on the host, or null when no GPU reported a temperature. */
  maxTemperatureC: number | null;
  /** Host totals, summed over the GPUs that reported them. */
  powerDrawW: number | null;
  powerLimitW: number | null;
  lastSeen: string;
  gpus: HostGpuRow[];
}

function addNullable(total: number | null, value: number | null): number | null {
  if (value == null) return total;
  return (total ?? 0) + value;
}

function maxNullable(current: number | null, value: number | null): number | null {
  if (value == null) return current;
  return current == null ? value : Math.max(current, value);
}

/**
 * Drops hosts the alert worker has retired (by hand after a rename, or after a
 * week silent) that have not reported since. A host's newest report across
 * its GPU rows and its host row decides, so a host that comes back with only
 * a heartbeat (or only GPU rows) shows again.
 *
 * Args:
 *   latest: Latest per-GPU rows.
 *   hosts: Latest host rows.
 *   retiredAt: Retirement time (ISO) keyed by lowercased hostname.
 *
 * Returns:
 *   Both lists without the rows of hosts still retired.
 */
export function withoutRetiredHosts(
  latest: GpuLatest[],
  hosts: HostLatest[],
  retiredAt: Map<string, string>,
): { latest: GpuLatest[]; hosts: HostLatest[] } {
  const newestMs = new Map<string, number>();
  for (const row of [...latest, ...hosts]) {
    const key = row.hostname.toLowerCase();
    newestMs.set(key, Math.max(newestMs.get(key) ?? -Infinity, Date.parse(row.reported_at)));
  }
  const visible = (hostname: string): boolean => {
    const key = hostname.toLowerCase();
    const retired = retiredAt.get(key);
    return retired === undefined || (newestMs.get(key) ?? -Infinity) > Date.parse(retired);
  };
  return {
    latest: latest.filter((row) => visible(row.hostname)),
    hosts: hosts.filter((row) => visible(row.hostname)),
  };
}

/** Collapses per-GPU rows into one row per host, sorted by hostname. */
export function buildHostRows(
  latest: GpuLatest[],
  gpuType: (name: string | null) => string,
): HostRow[] {
  const map = new Map<string, HostRow>();
  for (const g of latest) {
    const gpu: HostGpuRow = {
      index: g.gpu_index,
      gpuUtil: g.gpu_util,
      memUsedMb: g.mem_used_mb,
      memTotalMb: g.mem_total_mb,
      temperatureC: g.temperature_c,
      powerDrawW: g.power_draw_w,
      powerLimitW: g.power_limit_w,
      ...(g.allocations ? { allocations: g.allocations } : {}),
    };
    const existing = map.get(g.hostname);
    if (!existing) {
      map.set(g.hostname, {
        hostname: g.hostname,
        gpuType: gpuType(g.gpu_name),
        gpuCount: 1,
        gpuUtil: null,
        memUsedMb: g.mem_used_mb,
        memTotalMb: g.mem_total_mb,
        maxTemperatureC: g.temperature_c,
        powerDrawW: g.power_draw_w,
        powerLimitW: g.power_limit_w,
        lastSeen: g.reported_at,
        gpus: [gpu],
      });
      continue;
    }
    existing.gpuCount++;
    existing.memUsedMb += g.mem_used_mb;
    existing.memTotalMb += g.mem_total_mb;
    existing.maxTemperatureC = maxNullable(existing.maxTemperatureC, g.temperature_c);
    existing.powerDrawW = addNullable(existing.powerDrawW, g.power_draw_w);
    existing.powerLimitW = addNullable(existing.powerLimitW, g.power_limit_w);
    existing.gpus.push(gpu);
    if (g.reported_at > existing.lastSeen) existing.lastSeen = g.reported_at;
  }
  for (const row of map.values()) {
    row.gpus.sort((a, b) => a.index - b.index);
    const utils = row.gpus.flatMap((g) => (g.gpuUtil == null ? [] : [g.gpuUtil]));
    row.gpuUtil = utils.length > 0 ? utils.reduce((a, b) => a + b, 0) / utils.length : null;
  }
  return [...map.values()].sort((a, b) => a.hostname.localeCompare(b.hostname));
}


/**
 * Mounts that are container or pod plumbing rather than real host storage:
 * overlay snapshots of the root filesystem, per-container shm mounts, kubelet
 * projected service-account volumes. They duplicate a real mount (an overlay
 * shows the same usage as the underlying disk) or can never fill up, and a
 * busy node accumulates dozens of them, so the drill-down filters them out.
 */
export function isContainerPlumbingMount(
  disk: Pick<NormalizedDiskMetric, "mount_point" | "device">,
): boolean {
  if (disk.device?.startsWith("overlay")) return true;
  const mount = disk.mount_point ?? "";
  return /^\/(run\/.+|var\/lib\/kubelet|sys\/fs\/cgroup)(\/|$)/.test(mount);
}

/** RAM-backed filesystems consume memory, not disk; the UI labels them. */
export function isRamBackedMount(disk: Pick<NormalizedDiskMetric, "fstype">): boolean {
  return disk.fstype === "tmpfs" || disk.fstype === "ramfs";
}

/** Percentage used, or null when the mount reported no usage (error mounts). */
export function diskUsedPct(
  disk: Pick<NormalizedDiskMetric, "used_bytes" | "total_bytes">,
): number | null {
  if (disk.used_bytes == null || disk.total_bytes == null) return null;
  if (disk.total_bytes <= 0) return null;
  return (disk.used_bytes / disk.total_bytes) * 100;
}

export interface WorstDisk {
  disk: NormalizedDiskMetric;
  usedPct: number;
}

/**
 * The mount with the highest usage, or null when no mount reported usage.
 * Every role counts, matching the infra disk alert; mounts with a per-mount
 * error (no usage values) are skipped.
 */
export function worstAlertableDisk(
  disks: NormalizedDiskMetric[] | null,
): WorstDisk | null {
  if (!disks) return null;
  let worst: WorstDisk | null = null;
  for (const disk of disks) {
    const usedPct = diskUsedPct(disk);
    if (usedPct == null) continue;
    if (!worst || usedPct > worst.usedPct) worst = { disk, usedPct };
  }
  return worst;
}

/**
 * One HostLatest per hostname, keeping the newest row when duplicates slip
 * in. queryHostLatest already returns one row per host; this keeps the
 * client-side join safe regardless.
 */
export function indexHostsByName(hosts: HostLatest[]): Map<string, HostLatest> {
  const map = new Map<string, HostLatest>();
  for (const host of hosts) {
    const existing = map.get(host.hostname);
    if (!existing || host.reported_at > existing.reported_at) {
      map.set(host.hostname, host);
    }
  }
  return map;
}

export type HostSortKey =
  | "host"
  | "gpuType"
  | "gpuUtil"
  | "gpuTemp"
  | "gpuMemory"
  | "cpu"
  | "ram"
  | "disk"
  | "lastSeen";

export type SortDirection = "asc" | "desc";

/** Sort keys whose useful first click is highest-first; the rest sort A→Z. */
export const DESCENDING_FIRST_SORT_KEYS: ReadonlySet<HostSortKey> = new Set([
  "gpuUtil",
  "gpuTemp",
  "gpuMemory",
  "cpu",
  "ram",
  "disk",
  "lastSeen",
]);

function hostSortValue(
  row: HostRow,
  host: HostLatest | undefined,
  key: HostSortKey,
): string | number | null {
  switch (key) {
    case "host":
      return row.hostname;
    case "gpuType":
      return row.gpuType;
    case "gpuUtil":
      return row.gpuUtil;
    case "gpuTemp":
      return row.maxTemperatureC;
    case "gpuMemory":
      return row.memTotalMb > 0 ? (row.memUsedMb / row.memTotalMb) * 100 : null;
    case "cpu":
      return host?.cpu_util ?? null;
    case "ram":
      return host?.ram_used_bytes != null &&
        host.ram_total_bytes != null &&
        host.ram_total_bytes > 0
        ? (host.ram_used_bytes / host.ram_total_bytes) * 100
        : null;
    case "disk":
      return worstAlertableDisk(host?.disks ?? null)?.usedPct ?? null;
    case "lastSeen":
      return Date.parse(row.lastSeen);
  }
}

/**
 * Returns a new array of rows sorted by the given column. Rows with no value
 * for the column (unreported CPU/RAM/disk, no temperature) always sort last,
 * regardless of direction, so missing data never masquerades as "best".
 */
export function sortHostRows(
  rows: HostRow[],
  hostsByName: Map<string, HostLatest>,
  key: HostSortKey,
  direction: SortDirection,
): HostRow[] {
  const sign = direction === "asc" ? 1 : -1;
  return [...rows].sort((a, b) => {
    const aValue = hostSortValue(a, hostsByName.get(a.hostname), key);
    const bValue = hostSortValue(b, hostsByName.get(b.hostname), key);
    if (aValue == null && bValue == null) return 0;
    if (aValue == null) return 1;
    if (bValue == null) return -1;
    const compared =
      typeof aValue === "string" && typeof bValue === "string"
        ? aValue.localeCompare(bValue)
        : Number(aValue) - Number(bValue);
    if (compared !== 0) return compared * sign;
    return a.hostname.localeCompare(b.hostname);
  });
}

/** True for Kubernetes GPU nodes managed by HAMi (virtual shares > physical GPUs). */
export function isHamiSharedHost(
  row: Pick<HostRow, "gpuCount">,
  host: Pick<HostLatest, "allocatable_gpus"> | undefined,
): boolean {
  return (
    host?.allocatable_gpus != null &&
    row.gpuCount > 0 &&
    host.allocatable_gpus > row.gpuCount
  );
}

/**
 * Live card VRAM (MiB) not accounted for by active pod allocations on this GPU.
 * Returns 0 when allocation telemetry is absent for the host, any allocation's
 * live memory is unread (null), or the difference is below
 * UNATTRIBUTED_VRAM_THRESHOLD_MB. When `hostReportsAllocations` is true, a GPU
 * with no allocation rows still surfaces >= 512 MiB live VRAM as unattributed
 * rather than letting the UI label a busy card as idle.
 */
export function unattributedGpuMemoryMb(
  gpu: Pick<HostGpuRow, "memUsedMb" | "allocations">,
  hostReportsAllocations = false,
): number {
  const allocs = gpu.allocations ?? (hostReportsAllocations ? [] : undefined);
  if (!allocs) return 0;
  let attributed = 0;
  for (const alloc of allocs) {
    if (alloc.mem_used_mb == null) return 0;
    attributed += alloc.mem_used_mb;
  }
  const diff = gpu.memUsedMb - attributed;
  return diff >= UNATTRIBUTED_VRAM_THRESHOLD_MB ? diff : 0;
}

/** True when an allocation's live VRAM reaches >= 90% of its quota or the card. */
export function isAllocationNearCap(
  alloc: Pick<GpuAllocation, "mem_quota_mb" | "mem_used_mb">,
  gpuTotalMb: number,
): boolean {
  if (alloc.mem_used_mb == null) return false;
  if (alloc.mem_quota_mb > 0 && alloc.mem_used_mb / alloc.mem_quota_mb >= 0.9) {
    return true;
  }
  if (gpuTotalMb > 0 && alloc.mem_used_mb / gpuTotalMb >= 0.9) {
    return true;
  }
  return false;
}

/** Human-readable display label for one GPU Allocation on public /gpu. */
export function allocationDisplayName(
  alloc: Pick<GpuAllocation, "kind" | "job_label" | "pipeline" | "build_number">,
): string {
  if (alloc.kind === "other") return "Other workload";
  if (alloc.job_label) return alloc.job_label;
  if (alloc.pipeline && alloc.build_number != null) {
    return `${alloc.pipeline} #${alloc.build_number}`;
  }
  return alloc.pipeline ?? "Buildkite job";
}

export interface HostAllocationSummary {
  hasAllocations: boolean;
  distinctJobs: number;
  primaryQueue: string | null;
  /** Palette index (0..N) assigned deterministically per public allocation_key. */
  colorIndexByKey: Map<string, number>;
  /** Number of GPUs occupied by each allocation_key on this host. */
  gpuCountByKey: Map<string, number>;
}

/** Precomputes per-host color indices, multi-GPU spans, and active job counts. */
export function analyzeHostAllocations(row: Pick<HostRow, "gpus">): HostAllocationSummary {
  const colorIndexByKey = new Map<string, number>();
  const gpuSetByKey = new Map<string, Set<number>>();
  const queueCounts = new Map<string, number>();
  let nextColor = 0;
  let hasAllocations = false;

  for (const gpu of row.gpus) {
    if (!gpu.allocations || gpu.allocations.length === 0) continue;
    hasAllocations = true;
    for (const alloc of gpu.allocations) {
      let gpus = gpuSetByKey.get(alloc.allocation_key);
      if (!gpus) {
        gpus = new Set<number>();
        gpuSetByKey.set(alloc.allocation_key, gpus);
      }
      gpus.add(gpu.index);
      if (alloc.kind === "public" && !colorIndexByKey.has(alloc.allocation_key)) {
        colorIndexByKey.set(alloc.allocation_key, nextColor);
        nextColor += 1;
      }
      if (alloc.kind === "public" && alloc.queue) {
        queueCounts.set(alloc.queue, (queueCounts.get(alloc.queue) ?? 0) + 1);
      }
    }
  }

  let primaryQueue: string | null = null;
  let primaryQueueCount = 0;
  for (const [queue, count] of queueCounts) {
    if (count > primaryQueueCount) {
      primaryQueue = queue;
      primaryQueueCount = count;
    }
  }

  const gpuCountByKey = new Map<string, number>();
  for (const [key, gpus] of gpuSetByKey) {
    gpuCountByKey.set(key, gpus.size);
  }

  return {
    hasAllocations,
    distinctJobs: gpuSetByKey.size,
    primaryQueue,
    colorIndexByKey,
    gpuCountByKey,
  };
}

export interface PopoverAnchorRect {
  left: number;
  top: number;
  bottom: number;
  width: number;
}

export interface PopoverPosition {
  placement: "above" | "below";
  left: number;
  top: number | null;
  bottom: number | null;
  maxHeight: number;
}

/**
 * Viewport-aware fixed position for a portal-rendered GPU allocation popover.
 * Opens above the bar when space permits; otherwise chooses the side with more
 * vertical room and returns a `maxHeight` bound so tall lists scroll internally
 * instead of clipping outside the viewport.
 */
export function computePopoverPosition(
  anchor: PopoverAnchorRect,
  viewport: { width: number; height: number },
  popoverSize: { width: number; height: number } = { width: 320, height: 260 },
): PopoverPosition {
  const gap = 8;
  const margin = 12;
  const maxLeft = Math.max(margin, viewport.width - popoverSize.width - margin);
  const centeredLeft = anchor.left + anchor.width / 2 - popoverSize.width / 2;
  const left = Math.min(Math.max(centeredLeft, margin), maxLeft);

  const spaceAbove = Math.max(0, anchor.top - gap - margin);
  const spaceBelow = Math.max(0, viewport.height - anchor.bottom - gap - margin);
  const placeAbove =
    spaceAbove >= popoverSize.height || spaceAbove >= spaceBelow;

  if (placeAbove) {
    return {
      placement: "above",
      left,
      top: null,
      bottom: Math.max(margin, viewport.height - anchor.top + gap),
      maxHeight: Math.max(120, Math.min(440, spaceAbove)),
    };
  }
  return {
    placement: "below",
    left,
    top: anchor.bottom + gap,
    bottom: null,
    maxHeight: Math.max(120, Math.min(440, spaceBelow)),
  };
}

/**
 * Fits compact vertical bar segment heights (percentage of bar height) inside a
 * shared 100% budget while preserving a minimum clickable height per segment.
 * Prevents overflowing and clipping trailing job links when many small slices
 * share a GPU alongside one large quota.
 */
export function computeCompactSegmentHeights(
  rawPcts: readonly number[],
  minPct = 6,
): number[] {
  if (rawPcts.length === 0) return [];
  const clamped = rawPcts.map((pct) =>
    pct > 0 ? Math.max(pct, minPct) : 0,
  );
  const total = clamped.reduce((sum, h) => sum + h, 0);
  if (total <= 100) return clamped;
  const scale = 100 / total;
  return clamped.map((h) => h * scale);
}

/**
 * Keyboard row-toggle guard: only toggle expansion when Enter/Space originates
 * on the row element itself, never when activating a nested link or button.
 */
export function shouldToggleRowOnKeyDown(event: {
  key: string;
  target: unknown;
  currentTarget: unknown;
}): boolean {
  if (event.target !== event.currentTarget) return false;
  return event.key === "Enter" || event.key === " ";
}
