"use client";

import { Fragment, useEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import type { GpuAllocation, GpuHostAgent, HostLatest } from "@/lib/gpu-types";
import type {
  NormalizedDiskMetric,
  NormalizedNodeConditions,
} from "@/lib/gpu-report";
import {
  DESCENDING_FIRST_SORT_KEYS,
  allocationDisplayName,
  analyzeHostAllocations,
  computeCompactSegmentHeights,
  computePopoverPosition,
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
  type HostAllocationSummary,
  type HostGpuRow,
  type HostHealthDotStatus,
  type HostRow,
  type HostSortKey,
  type PopoverAnchorRect,
  type SortDirection,
} from "@/lib/gpu-host-view";

const COLUMN_COUNT = 9;

const SORTABLE_COLUMNS: { key: HostSortKey; label: string }[] = [
  { key: "host", label: "Host" },
  { key: "gpuType", label: "GPU Type" },
  { key: "gpuUtil", label: "GPU Utilization" },
  { key: "gpuTemp", label: "GPU Temp" },
  { key: "gpuMemory", label: "Per-GPU Memory" },
  { key: "cpu", label: "CPU" },
  { key: "ram", label: "RAM" },
  { key: "disk", label: "Disk (worst)" },
  { key: "lastSeen", label: "Last Seen" },
];

/** Distinct categorical palette for co-located and multi-GPU jobs on one host. */
const JOB_PALETTE = [
  { solid: "#2563eb", tint: "rgba(37, 99, 235, 0.28)" },
  { solid: "#0d9488", tint: "rgba(13, 148, 136, 0.28)" },
  { solid: "#d97706", tint: "rgba(217, 119, 6, 0.28)" },
  { solid: "#9333ea", tint: "rgba(147, 51, 234, 0.28)" },
  { solid: "#db2777", tint: "rgba(219, 39, 119, 0.28)" },
  { solid: "#16a34a", tint: "rgba(22, 163, 74, 0.28)" },
  { solid: "#0284c7", tint: "rgba(2, 132, 199, 0.28)" },
  { solid: "#ea580c", tint: "rgba(234, 88, 12, 0.28)" },
] as const;

const OTHER_WORKLOAD_COLOR = {
  solid: "#71717a",
  tint: "rgba(113, 113, 122, 0.28)",
};

const UNATTRIBUTED_PATTERN =
  "repeating-linear-gradient(-45deg, rgba(239,68,68,0.55), rgba(239,68,68,0.55) 2px, rgba(239,68,68,0.14) 2px, rgba(239,68,68,0.14) 5px)";

interface HoveredJob {
  hostname: string;
  key: string;
}

interface PopoverState {
  hostname: string;
  gpuIndex: number;
  activeKey: string | null;
  anchorRect: PopoverAnchorRect;
}

function allocationColors(
  alloc: Pick<GpuAllocation, "kind" | "allocation_key">,
  meta: HostAllocationSummary,
): { solid: string; tint: string } {
  if (alloc.kind !== "public") return OTHER_WORKLOAD_COLOR;
  const idx = meta.colorIndexByKey.get(alloc.allocation_key) ?? 0;
  return JOB_PALETTE[idx % JOB_PALETTE.length];
}

function formatMemory(mb: number): string {
  if (mb >= 1024) return `${(mb / 1024).toFixed(1)} GB`;
  return `${Math.round(mb)} MB`;
}

function formatTemperature(celsius: number | null): string {
  return celsius == null ? "—" : `${Math.round(celsius)}°C`;
}

function formatPower(drawW: number | null, limitW: number | null): string {
  if (drawW == null) return "—";
  const draw = `${Math.round(drawW)} W`;
  return limitW == null ? draw : `${draw} / ${Math.round(limitW)} W`;
}

function formatBytes(bytes: number): string {
  const gib = bytes / 1024 ** 3;
  if (gib >= 1024) return `${(gib / 1024).toFixed(1)} TB`;
  if (gib >= 1) return `${Math.round(gib)} GB`;
  return `${Math.round(bytes / 1024 ** 2)} MB`;
}

function formatAgo(minutes: number): string {
  if (minutes < 60) return `${minutes}m ago`;
  if (minutes < 1440) return `${Math.round(minutes / 60)}h ago`;
  return `${Math.round(minutes / 1440)}d ago`;
}

function HealthDot({ status }: { status: HostHealthDotStatus }) {
  const color =
    status === "unreporting"
      ? "bg-red-500"
      : status === "stale" || status === "cordoned"
        ? "bg-amber-500"
        : "bg-emerald-500";
  return (
    <span
      className={`inline-block h-2.5 w-2.5 rounded-full ${color}`}
      title={status}
      aria-label={`Status: ${status}`}
    />
  );
}

function Meter({
  value,
  barClass,
}: {
  value: number;
  barClass?: string;
}) {
  const pct = Math.min(Math.max(value, 0), 100);
  return (
    <div className="flex min-w-28 items-center gap-2">
      <span className="w-10 tabular-nums">{Math.round(pct)}%</span>
      <div className="h-1.5 flex-1 overflow-hidden rounded-full bg-zinc-100 dark:bg-zinc-800">
        <div
          className={`h-full rounded-full ${barClass ?? "bg-emerald-500 dark:bg-emerald-400"}`}
          style={{ width: `${pct}%` }}
        />
      </div>
    </div>
  );
}

function EmptyMetric() {
  return <span className="text-zinc-400">—</span>;
}

function RamBackedBadge() {
  return (
    <span className="shrink-0 rounded bg-violet-100 px-1 py-0.5 text-[10px] font-medium whitespace-nowrap text-violet-700 dark:bg-violet-900/40 dark:text-violet-400">
      RAM-backed
    </span>
  );
}

/** Marks MIG hosts, whose utilization is slice engine activity from DCGM. */
function MigBadge({ slices }: { slices: number }) {
  return (
    <span
      title={`${slices} MIG slices. Utilization is the average graphics-engine activity of each GPU's slices, read from DCGM.`}
      className="ml-1.5 rounded bg-sky-100 px-1 py-0.5 text-[10px] font-medium whitespace-nowrap text-sky-700 dark:bg-sky-900/40 dark:text-sky-400"
    >
      MIG
    </span>
  );
}

/** Marks Shared GPU Nodes managed by HAMi (allocatable virtual shares > physical GPUs). */
function HamiBadge({ shares }: { shares: number }) {
  return (
    <span
      title={`Shared GPU Node managed by HAMi (${shares} virtual GPU shares).`}
      className="ml-1.5 rounded bg-violet-100 px-1 py-0.5 text-[10px] font-medium whitespace-nowrap text-violet-700 dark:bg-violet-900/40 dark:text-violet-300"
    >
      HAMi
    </span>
  );
}

function mountLabel(disk: NormalizedDiskMetric): string {
  return disk.mount_point ?? disk.device ?? "unknown";
}

function DiskCell({ host }: { host: HostLatest | undefined }) {
  const worst = worstAlertableDisk(host?.disks ?? null);
  if (!worst) return <EmptyMetric />;
  const { disk, usedPct } = worst;
  return (
    <div className="flex items-center gap-2">
      <Meter
        value={usedPct}
        barClass={
          usedPct > 90
            ? "bg-red-500 dark:bg-red-400"
            : "bg-blue-500 dark:bg-blue-400"
        }
      />
      <span className="font-mono text-xs whitespace-nowrap text-zinc-400">
        {mountLabel(disk)}
        {isRamBackedMount(disk) && <RamBackedBadge />}
      </span>
    </div>
  );
}

function NodeConditionChips({
  conditions,
}: {
  conditions: NormalizedNodeConditions;
}) {
  return (
    <>
      {conditions.ready === null ? (
        <span className="rounded-full bg-zinc-100 px-2 py-0.5 font-medium text-zinc-500 dark:bg-zinc-800 dark:text-zinc-400">
          Ready: unknown
        </span>
      ) : conditions.ready ? (
        <span className="rounded-full bg-emerald-100 px-2 py-0.5 font-medium text-emerald-700 dark:bg-emerald-900/40 dark:text-emerald-400">
          Ready
        </span>
      ) : (
        <span className="rounded-full bg-red-100 px-2 py-0.5 font-medium text-red-700 dark:bg-red-900/40 dark:text-red-400">
          NotReady
        </span>
      )}
      {conditions.disk_pressure && (
        <span className="rounded-full bg-amber-100 px-2 py-0.5 font-medium text-amber-700 dark:bg-amber-900/40 dark:text-amber-400">
          DiskPressure
        </span>
      )}
      {conditions.memory_pressure && (
        <span className="rounded-full bg-amber-100 px-2 py-0.5 font-medium text-amber-700 dark:bg-amber-900/40 dark:text-amber-400">
          MemoryPressure
        </span>
      )}
      {conditions.pid_pressure && (
        <span className="rounded-full bg-amber-100 px-2 py-0.5 font-medium text-amber-700 dark:bg-amber-900/40 dark:text-amber-400">
          PIDPressure
        </span>
      )}
      {conditions.unschedulable && (
        <span className="rounded-full bg-amber-100 px-2 py-0.5 font-medium text-amber-700 dark:bg-amber-900/40 dark:text-amber-400">
          Cordoned
        </span>
      )}
    </>
  );
}

function DiskDetail({ disks }: { disks: NormalizedDiskMetric[] | null }) {
  const visible = disks?.filter((disk) => !isContainerPlumbingMount(disk)) ?? [];
  const hiddenCount = (disks?.length ?? 0) - visible.length;
  if (visible.length === 0) {
    return (
      <p className="mt-1 text-xs text-zinc-400">No disk metrics reported.</p>
    );
  }
  return (
    <div className="mt-1 space-y-1.5">
      {visible.map((disk, index) => {
        const usedPct =
          disk.used_bytes != null &&
          disk.total_bytes != null &&
          disk.total_bytes > 0
            ? (disk.used_bytes / disk.total_bytes) * 100
            : null;
        const detail = [disk.device, disk.fstype, disk.role]
          .filter(Boolean)
          .join(" · ");
        return (
          <div key={`${mountLabel(disk)}-${index}`}>
            <div className="flex items-center gap-2">
              <div className="flex w-44 shrink-0 items-center gap-1 text-xs text-zinc-500 dark:text-zinc-400">
                <span className="truncate font-mono" title={mountLabel(disk)}>
                  {mountLabel(disk)}
                </span>
                {isRamBackedMount(disk) && <RamBackedBadge />}
              </div>
              {usedPct == null ? (
                <span className="text-xs text-red-600 dark:text-red-400">
                  {disk.error ?? "no usage reported"}
                </span>
              ) : (
                <>
                  <div className="h-1.5 flex-1 overflow-hidden rounded-full bg-zinc-100 dark:bg-zinc-800">
                    <div
                      className={`h-full rounded-full ${
                        usedPct > 90
                          ? "bg-red-500 dark:bg-red-400"
                          : "bg-blue-500 dark:bg-blue-400"
                      }`}
                      style={{ width: `${Math.min(usedPct, 100)}%` }}
                    />
                  </div>
                  <span className="w-28 shrink-0 whitespace-nowrap tabular-nums text-xs text-zinc-500 dark:text-zinc-400">
                    {Math.round(usedPct)}% of {formatBytes(disk.total_bytes!)}
                  </span>
                </>
              )}
            </div>
            <div className="mt-0.5 break-all text-[11px] text-zinc-400">{detail}</div>
          </div>
        );
      })}
      {hiddenCount > 0 && (
        <p className="text-xs text-zinc-400">
          {hiddenCount} container/pod {hiddenCount === 1 ? "mount" : "mounts"} hidden
        </p>
      )}
    </div>
  );
}

function AllocationPopover({
  hostname,
  gpu,
  meta,
  activeKey,
  anchorRect,
  onEnter,
  onLeave,
  onHoverJob,
}: {
  hostname: string;
  gpu: HostGpuRow;
  meta: HostAllocationSummary;
  activeKey: string | null;
  anchorRect: PopoverAnchorRect;
  onEnter: () => void;
  onLeave: () => void;
  onHoverJob: (job: HoveredJob | null) => void;
}) {
  if (typeof document === "undefined") return null;

  const allocs = gpu.allocations ?? [];
  const totalQuotaMb = allocs.reduce((sum, a) => sum + a.mem_quota_mb, 0);
  const livePct =
    gpu.memTotalMb > 0 ? Math.round((gpu.memUsedMb / gpu.memTotalMb) * 100) : 0;
  const unattributedMb = unattributedGpuMemoryMb(gpu, meta.hasAllocations);
  const pos = computePopoverPosition(anchorRect, {
    width: window.innerWidth,
    height: window.innerHeight,
  });

  return createPortal(
    <div
      role="dialog"
      data-allocation-popover
      aria-label={`GPU ${gpu.index} allocations on ${hostname}`}
      onMouseEnter={onEnter}
      onMouseLeave={onLeave}
      onClick={(event) => event.stopPropagation()}
      style={{
        position: "fixed",
        left: pos.left,
        ...(pos.top != null ? { top: pos.top } : {}),
        ...(pos.bottom != null ? { bottom: pos.bottom } : {}),
        maxHeight: pos.maxHeight,
        zIndex: 50,
      }}
      className="w-80 overflow-y-auto rounded-lg border border-zinc-200 bg-white p-3 text-left text-xs shadow-xl dark:border-zinc-700 dark:bg-zinc-900"
    >
      <div className="flex items-baseline justify-between gap-2 border-b border-zinc-100 pb-1.5 dark:border-zinc-800">
        <span className="font-semibold text-zinc-900 dark:text-zinc-100">
          {hostname} · GPU {gpu.index}
        </span>
        <span className="font-mono text-[11px] tabular-nums text-zinc-500 dark:text-zinc-400">
          {formatMemory(gpu.memUsedMb)} / {formatMemory(gpu.memTotalMb)} ({livePct}%)
        </span>
      </div>
      <div className="mt-1 flex flex-wrap gap-x-2.5 gap-y-0.5 text-[11px] tabular-nums text-zinc-500 dark:text-zinc-400">
        <span>
          Quota:{" "}
          <strong className="font-medium text-zinc-700 dark:text-zinc-200">
            {formatMemory(totalQuotaMb)}
          </strong>{" "}
          / {formatMemory(gpu.memTotalMb)}
        </span>
        <span>
          Util: {gpu.gpuUtil == null ? "—" : `${Math.round(gpu.gpuUtil)}%`}
        </span>
        <span>Temp: {formatTemperature(gpu.temperatureC)}</span>
        <span>Power: {formatPower(gpu.powerDrawW, gpu.powerLimitW)}</span>
      </div>
      <div className="mt-2 space-y-1.5">
        {allocs.length === 0 && unattributedMb === 0 && (
          <div className="text-zinc-400">No active GPU allocations — card is idle.</div>
        )}
        {allocs.map((alloc) => {
          const colors = allocationColors(alloc, meta);
          const nearCap = isAllocationNearCap(alloc, gpu.memTotalMb);
          const gpuCount = meta.gpuCountByKey.get(alloc.allocation_key) ?? 1;
          const fillRatio =
            alloc.mem_used_mb != null && alloc.mem_quota_mb > 0
              ? Math.min(100, (alloc.mem_used_mb / alloc.mem_quota_mb) * 100)
              : 0;
          const isHighlighted = activeKey === alloc.allocation_key;
          const label = allocationDisplayName(alloc);
          const cardClass = `block rounded-md border px-2 py-1.5 transition-colors ${
            isHighlighted
              ? "border-zinc-400 bg-zinc-50 dark:border-zinc-500 dark:bg-zinc-800/80"
              : "border-transparent bg-zinc-50 dark:bg-zinc-800/50"
          } ${alloc.kind === "public" && alloc.job_url ? "hover:border-blue-500" : ""}`;

          const inner = (
            <>
              <div className="flex items-center justify-between gap-2">
                <span className="flex min-w-0 items-center gap-1.5 font-medium text-zinc-900 dark:text-zinc-100">
                  <span
                    className="inline-block h-2.5 w-2.5 shrink-0 rounded-xs"
                    style={{ backgroundColor: colors.solid }}
                  />
                  <span className="truncate">{label}</span>
                </span>
                {alloc.kind === "public" && alloc.job_url ? (
                  <span className="shrink-0 text-[11px] font-medium text-blue-600 dark:text-blue-400">
                    Buildkite ↗
                  </span>
                ) : (
                  <span className="shrink-0 text-[10px] text-zinc-400">unlinked</span>
                )}
              </div>
              <div className="mt-0.5 flex items-center justify-between gap-2 pl-4 text-[11px] text-zinc-500 dark:text-zinc-400">
                <span className="truncate">
                  {alloc.kind === "public"
                    ? `${alloc.pipeline ?? "ci"}${alloc.build_number != null ? ` #${alloc.build_number}` : ""}`
                    : "Non-public / system"}
                  {gpuCount > 1 ? ` · ${gpuCount} GPUs` : ""}
                  {alloc.kind === "public" && !alloc.job_label ? " · pending label" : ""}
                </span>
                <span
                  className={`shrink-0 font-mono tabular-nums ${
                    nearCap ? "font-semibold text-red-600 dark:text-red-400" : ""
                  }`}
                >
                  {alloc.mem_used_mb == null ? "—" : formatMemory(alloc.mem_used_mb)} /{" "}
                  {formatMemory(alloc.mem_quota_mb)}
                </span>
              </div>
              <div className="mt-1 ml-4 h-1 overflow-hidden rounded-full bg-zinc-200 dark:bg-zinc-700">
                <div
                  className="h-full rounded-full"
                  style={{
                    width: `${fillRatio.toFixed(1)}%`,
                    backgroundColor: nearCap ? "#ef4444" : colors.solid,
                  }}
                />
              </div>
            </>
          );

          if (alloc.kind === "public" && alloc.job_url) {
            return (
              <a
                key={alloc.allocation_key}
                href={alloc.job_url}
                target="_blank"
                rel="noreferrer"
                className={cardClass}
                onMouseEnter={() =>
                  onHoverJob({ hostname, key: alloc.allocation_key })
                }
                onClick={(event) => event.stopPropagation()}
              >
                {inner}
              </a>
            );
          }

          return (
            <div
              key={alloc.allocation_key}
              className={cardClass}
              onMouseEnter={() =>
                onHoverJob({ hostname, key: alloc.allocation_key })
              }
            >
              {inner}
            </div>
          );
        })}
        {unattributedMb > 0 && (
          <div className="rounded-md bg-zinc-50 px-2 py-1.5 dark:bg-zinc-800/50">
            <div className="flex items-center justify-between gap-2">
              <span className="flex items-center gap-1.5 font-medium text-zinc-700 dark:text-zinc-200">
                <span
                  className="inline-block h-2.5 w-2.5 shrink-0 rounded-xs border border-red-500"
                  style={{ backgroundImage: UNATTRIBUTED_PATTERN }}
                />
                Unattributed GPU memory
              </span>
              <span className="font-mono font-semibold tabular-nums text-red-600 dark:text-red-400">
                {formatMemory(unattributedMb)}
              </span>
            </div>
            <div className="pl-4 text-[11px] text-zinc-500 dark:text-zinc-400">
              Live VRAM with no matching pod
            </div>
          </div>
        )}
      </div>
    </div>,
    document.body,
  );
}

function HostDrillDown({
  row,
  host,
  meta,
  hoveredJob,
  onHoverJob,
}: {
  row: HostRow;
  host: HostLatest | undefined;
  meta: HostAllocationSummary;
  hoveredJob: HoveredJob | null;
  onHoverJob: (job: HoveredJob | null) => void;
}) {
  const isHami = isHamiSharedHost(row, host);
  const showAllocationView = isHami && meta.hasAllocations;
  const hostHoverActive = hoveredJob?.hostname === row.hostname;

  return (
    <tr className="border-b border-zinc-100 dark:border-zinc-800/50">
      <td
        colSpan={COLUMN_COUNT}
        className="bg-zinc-50 px-5 py-4 dark:bg-zinc-900/40 sm:px-6"
      >
        <div className="mb-3 flex flex-wrap items-center gap-2 text-xs">
          {host ? (
            <>
              <span className="whitespace-nowrap font-medium tabular-nums text-zinc-700 dark:text-zinc-200">
                {host.cpu_count != null && `${host.cpu_count} CPUs`}
                {host.cpu_count != null &&
                  host.ram_total_bytes != null &&
                  " · "}
                {host.ram_used_bytes != null &&
                  host.ram_total_bytes != null &&
                  `RAM ${formatBytes(host.ram_used_bytes)} / ${formatBytes(host.ram_total_bytes)}`}
              </span>
              <span
                className={`rounded-full px-2 py-0.5 font-medium ${
                  host.reporter_status === "ok"
                    ? "bg-emerald-100 text-emerald-700 dark:bg-emerald-900/40 dark:text-emerald-400"
                    : "bg-amber-100 text-amber-700 dark:bg-amber-900/40 dark:text-amber-400"
                }`}
              >
                reporter: {host.reporter_status}
              </span>
              {host.last_error && (
                <span className="font-mono text-red-600 dark:text-red-400">
                  last error: {host.last_error}
                </span>
              )}
              {host.node_conditions && (
                <NodeConditionChips conditions={host.node_conditions} />
              )}
              {isHami && (
                <span className="rounded-full bg-violet-100 px-2 py-0.5 font-medium text-violet-700 dark:bg-violet-900/40 dark:text-violet-300">
                  HAMi{meta.primaryQueue ? ` · ${meta.primaryQueue}` : ""}
                </span>
              )}
              {isHami && !meta.hasAllocations && (
                <span className="text-zinc-500 dark:text-zinc-400">
                  Allocation breakdown unavailable or no active jobs
                </span>
              )}
            </>
          ) : (
            <span className="text-zinc-500 dark:text-zinc-400">
              No host-level metrics reported yet — the host reporter may not
              have rolled out to this machine.
            </span>
          )}
        </div>
        <div className="grid gap-4 xl:grid-cols-[minmax(0,1fr)_minmax(0,2fr)]">
          <div>
            <div className="text-xs font-medium tracking-wide text-zinc-500 uppercase dark:text-zinc-400">
              Disks
            </div>
            <DiskDetail disks={host?.disks ?? null} />
          </div>
          <div className="overflow-x-auto">
            {showAllocationView ? (
              <table className="w-full min-w-[560px] text-sm">
                <thead>
                  <tr className="border-b border-zinc-200 text-left text-xs text-zinc-500 dark:border-zinc-700 dark:text-zinc-400">
                    <th className="py-1.5 pr-3 font-medium">GPU</th>
                    <th className="py-1.5 pr-3 font-medium">
                      GPU Allocations (solid = live VRAM · tinted = quota)
                    </th>
                    <th className="py-1.5 pr-3 font-medium">Card Memory</th>
                    <th className="py-1.5 pr-3 font-medium">Util</th>
                    <th className="py-1.5 font-medium">Temp</th>
                  </tr>
                </thead>
                <tbody>
                  {row.gpus.map((gpu) => {
                    const allocs = gpu.allocations ?? [];
                    const totalQuotaMb = allocs.reduce(
                      (sum, a) => sum + a.mem_quota_mb,
                      0,
                    );
                    const unattributedMb = unattributedGpuMemoryMb(
                      gpu,
                      meta.hasAllocations,
                    );
                    return (
                      <tr
                        key={gpu.index}
                        className="border-b border-zinc-100 align-top last:border-0 dark:border-zinc-800/50"
                      >
                        <td className="py-2 pr-3 font-medium whitespace-nowrap">
                          GPU {gpu.index}
                        </td>
                        <td className="py-2 pr-3">
                          <div className="min-w-[300px] space-y-1.5">
                            <div className="flex h-4.5 w-full overflow-hidden rounded border border-zinc-200 bg-zinc-100 dark:border-zinc-700 dark:bg-zinc-800">
                              {allocs.map((alloc) => {
                                const colors = allocationColors(alloc, meta);
                                const widthPct =
                                  gpu.memTotalMb > 0
                                    ? Math.min(
                                        100,
                                        (alloc.mem_quota_mb / gpu.memTotalMb) *
                                          100,
                                      )
                                    : 0;
                                const liveRatio =
                                  alloc.mem_used_mb != null &&
                                  alloc.mem_quota_mb > 0
                                    ? Math.min(
                                        100,
                                        (alloc.mem_used_mb /
                                          alloc.mem_quota_mb) *
                                          100,
                                      )
                                    : 0;
                                const highlighted =
                                  hostHoverActive &&
                                  hoveredJob?.key === alloc.allocation_key;
                                const dimmed = hostHoverActive && !highlighted;
                                const shortTag = allocationDisplayName(
                                  alloc,
                                ).replace(/^\([^)]+\)\s*/, "");
                                const segClass = `relative flex h-full items-center overflow-hidden border-r border-white transition-opacity dark:border-zinc-900 ${
                                  dimmed ? "opacity-30" : "opacity-100"
                                }`;
                                const segContent = (
                                  <>
                                    <div
                                      className="pointer-events-none absolute inset-y-0 left-0"
                                      style={{
                                        width: `${liveRatio.toFixed(1)}%`,
                                        backgroundColor: colors.solid,
                                      }}
                                    />
                                    {widthPct >= 18 && (
                                      <span
                                        className={`relative z-10 truncate px-1.5 text-[10px] font-semibold ${
                                          liveRatio < 55
                                            ? "text-zinc-900 dark:text-white"
                                            : "text-white"
                                        }`}
                                      >
                                        {shortTag}
                                      </span>
                                    )}
                                  </>
                                );
                                if (alloc.kind === "public" && alloc.job_url) {
                                  return (
                                    <a
                                      key={alloc.allocation_key}
                                      href={alloc.job_url}
                                      target="_blank"
                                      rel="noreferrer"
                                      className={segClass}
                                      style={{
                                        width: `${widthPct.toFixed(2)}%`,
                                        backgroundColor: colors.tint,
                                      }}
                                      onMouseEnter={() =>
                                        onHoverJob({
                                          hostname: row.hostname,
                                          key: alloc.allocation_key,
                                        })
                                      }
                                      onMouseLeave={() => onHoverJob(null)}
                                    >
                                      {segContent}
                                    </a>
                                  );
                                }
                                return (
                                  <div
                                    key={alloc.allocation_key}
                                    className={segClass}
                                    style={{
                                      width: `${widthPct.toFixed(2)}%`,
                                      backgroundColor: colors.tint,
                                    }}
                                    onMouseEnter={() =>
                                      onHoverJob({
                                        hostname: row.hostname,
                                        key: alloc.allocation_key,
                                      })
                                    }
                                    onMouseLeave={() => onHoverJob(null)}
                                  >
                                    {segContent}
                                  </div>
                                );
                              })}
                              {unattributedMb > 0 && gpu.memTotalMb > 0 && (
                                <div
                                  className="h-full border-r border-white dark:border-zinc-900"
                                  title={`Unattributed GPU memory: ${formatMemory(unattributedMb)}`}
                                  style={{
                                    width: `${Math.max(
                                      (unattributedMb / gpu.memTotalMb) * 100,
                                      4,
                                    ).toFixed(2)}%`,
                                    backgroundImage: UNATTRIBUTED_PATTERN,
                                  }}
                                />
                              )}
                            </div>
                            <div className="space-y-0.5 text-xs">
                              {allocs.length === 0 && unattributedMb === 0 && (
                                <div className="text-zinc-400">
                                  Idle — 0 / {formatMemory(gpu.memTotalMb)}{" "}
                                  allocated
                                </div>
                              )}
                              {allocs.map((alloc) => {
                                const colors = allocationColors(alloc, meta);
                                const nearCap = isAllocationNearCap(
                                  alloc,
                                  gpu.memTotalMb,
                                );
                                const gpuCount =
                                  meta.gpuCountByKey.get(alloc.allocation_key) ??
                                  1;
                                const highlighted =
                                  hostHoverActive &&
                                  hoveredJob?.key === alloc.allocation_key;
                                const label = allocationDisplayName(alloc);
                                return (
                                  <div
                                    key={alloc.allocation_key}
                                    onMouseEnter={() =>
                                      onHoverJob({
                                        hostname: row.hostname,
                                        key: alloc.allocation_key,
                                      })
                                    }
                                    onMouseLeave={() => onHoverJob(null)}
                                    className={`-mx-1 flex items-center justify-between gap-2 rounded px-1 py-0.5 ${
                                      highlighted
                                        ? "bg-blue-500/10"
                                        : ""
                                    }`}
                                  >
                                    <div className="flex min-w-0 items-center gap-1.5">
                                      <span
                                        className="inline-block h-2.5 w-2.5 shrink-0 rounded-xs"
                                        style={{
                                          backgroundColor: colors.solid,
                                        }}
                                      />
                                      {alloc.kind === "public" &&
                                        alloc.pipeline && (
                                          <span
                                            className={`shrink-0 rounded px-1 py-0.5 text-[10px] font-medium ${
                                              alloc.pipeline === "vllm-omni" ||
                                              alloc.pipeline ===
                                                "vllm-omni-rebase"
                                                ? "bg-emerald-100 text-emerald-700 dark:bg-emerald-900/40 dark:text-emerald-300"
                                                : "bg-blue-100 text-blue-700 dark:bg-blue-900/40 dark:text-blue-300"
                                            }`}
                                          >
                                            {alloc.pipeline}
                                          </span>
                                        )}
                                      {gpuCount > 1 && (
                                        <span className="shrink-0 rounded border border-zinc-200 px-1 text-[10px] text-zinc-500 dark:border-zinc-700 dark:text-zinc-400">
                                          {gpuCount}×GPU
                                        </span>
                                      )}
                                      {alloc.kind === "public" &&
                                      alloc.job_url ? (
                                        <a
                                          href={alloc.job_url}
                                          target="_blank"
                                          rel="noreferrer"
                                          className="truncate font-medium text-zinc-900 hover:text-blue-600 hover:underline dark:text-zinc-100 dark:hover:text-blue-400"
                                        >
                                          {label} ↗
                                        </a>
                                      ) : (
                                        <span className="truncate italic text-zinc-500 dark:text-zinc-400">
                                          {label}
                                        </span>
                                      )}
                                      {alloc.kind === "public" &&
                                        !alloc.job_label && (
                                          <span
                                            title="Step name populates on the next Buildkite agent poll"
                                            className="shrink-0 rounded bg-amber-100 px-1 text-[10px] text-amber-800 dark:bg-amber-900/40 dark:text-amber-300"
                                          >
                                            pending label
                                          </span>
                                        )}
                                    </div>
                                    <span className="shrink-0 font-mono text-[11px] whitespace-nowrap tabular-nums text-zinc-500 dark:text-zinc-400">
                                      <span
                                        className={
                                          nearCap
                                            ? "font-semibold text-red-600 dark:text-red-400"
                                            : ""
                                        }
                                      >
                                        {alloc.mem_used_mb == null
                                          ? "—"
                                          : formatMemory(alloc.mem_used_mb)}
                                      </span>{" "}
                                      / {formatMemory(alloc.mem_quota_mb)} quota
                                    </span>
                                  </div>
                                );
                              })}
                              {unattributedMb > 0 && (
                                <div className="flex items-center justify-between gap-2 py-0.5 text-zinc-500 dark:text-zinc-400">
                                  <span className="flex items-center gap-1.5 italic">
                                    <span
                                      className="inline-block h-2.5 w-2.5 shrink-0 rounded-xs border border-red-500"
                                      style={{
                                        backgroundImage: UNATTRIBUTED_PATTERN,
                                      }}
                                    />
                                    Unattributed GPU memory (no matching pod)
                                  </span>
                                  <span className="font-mono text-[11px] font-semibold tabular-nums text-red-600 dark:text-red-400">
                                    {formatMemory(unattributedMb)}
                                  </span>
                                </div>
                              )}
                            </div>
                          </div>
                        </td>
                        <td className="py-2 pr-3 whitespace-nowrap tabular-nums">
                          <div>
                            {formatMemory(gpu.memUsedMb)} /{" "}
                            {formatMemory(gpu.memTotalMb)}
                          </div>
                          <div className="text-[11px] text-zinc-400">
                            {formatMemory(totalQuotaMb)} quota
                          </div>
                        </td>
                        <td className="py-2 pr-3 whitespace-nowrap tabular-nums">
                          {gpu.gpuUtil == null ? (
                            <EmptyMetric />
                          ) : (
                            `${Math.round(gpu.gpuUtil)}%`
                          )}
                        </td>
                        <td
                          className={`py-2 whitespace-nowrap tabular-nums ${
                            gpu.temperatureC != null && gpu.temperatureC >= 85
                              ? "font-medium text-red-600 dark:text-red-400"
                              : ""
                          }`}
                        >
                          {formatTemperature(gpu.temperatureC)}
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            ) : (
              <table className="w-full min-w-[480px] text-sm">
                <thead>
                  <tr className="border-b border-zinc-200 text-left text-xs text-zinc-500 dark:border-zinc-700 dark:text-zinc-400">
                    <th className="py-1.5 pr-4 font-medium">GPU</th>
                    <th className="py-1.5 pr-4 font-medium">Utilization</th>
                    <th className="py-1.5 pr-4 font-medium">Memory</th>
                    <th className="py-1.5 font-medium">Temp</th>
                  </tr>
                </thead>
                <tbody>
                  {row.gpus.map((gpu) => {
                    const pct =
                      gpu.memTotalMb > 0
                        ? Math.round((gpu.memUsedMb / gpu.memTotalMb) * 100)
                        : 0;
                    return (
                      <tr
                        key={gpu.index}
                        className="border-b border-zinc-100 last:border-0 dark:border-zinc-800/50"
                      >
                        <td className="py-1.5 pr-4 font-medium">
                          GPU {gpu.index}
                        </td>
                        <td className="py-1.5 pr-4 tabular-nums">
                          {gpu.gpuUtil == null ? (
                            <EmptyMetric />
                          ) : (
                            `${Math.round(gpu.gpuUtil)}%`
                          )}
                        </td>
                        <td className="py-1.5 pr-4 tabular-nums">
                          {formatMemory(gpu.memUsedMb)} /{" "}
                          {formatMemory(gpu.memTotalMb)} ({pct}%)
                        </td>
                        <td
                          className={`py-1.5 tabular-nums ${
                            gpu.temperatureC != null && gpu.temperatureC >= 85
                              ? "font-medium text-red-600 dark:text-red-400"
                              : ""
                          }`}
                        >
                          {formatTemperature(gpu.temperatureC)}
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            )}
          </div>
        </div>
      </td>
    </tr>
  );
}

interface GpuHostTableProps {
  hostRows: HostRow[];
  hosts: HostLatest[];
  now: number;
  /** Buildkite agent (queue + running job) per GPU hostname, when matched. */
  agents?: Map<string, GpuHostAgent>;
  /** Test hook: render with this hostname's drill-down already expanded. */
  defaultExpanded?: string | null;
}

export function GpuHostTable({
  hostRows,
  hosts,
  now,
  agents,
  defaultExpanded = null,
}: GpuHostTableProps) {
  const [expanded, setExpanded] = useState<string | null>(defaultExpanded);
  const [sort, setSort] = useState<{ key: HostSortKey; direction: SortDirection }>({
    key: "host",
    direction: "asc",
  });
  const [hoveredJob, setHoveredJob] = useState<HoveredJob | null>(null);
  const [popover, setPopover] = useState<PopoverState | null>(null);
  const closeTimerRef = useRef<number | null>(null);

  useEffect(() => {
    return () => {
      if (closeTimerRef.current !== null) {
        window.clearTimeout(closeTimerRef.current);
      }
    };
  }, []);

  const hostsByName = useMemo(() => indexHostsByName(hosts), [hosts]);
  const sortedRows = useMemo(
    () => sortHostRows(hostRows, hostsByName, sort.key, sort.direction),
    [hostRows, hostsByName, sort],
  );
  const allocationMetaByHost = useMemo(() => {
    const map = new Map<string, HostAllocationSummary>();
    for (const row of hostRows) {
      map.set(row.hostname, analyzeHostAllocations(row));
    }
    return map;
  }, [hostRows]);

  function cancelPopoverClose() {
    if (closeTimerRef.current !== null) {
      window.clearTimeout(closeTimerRef.current);
      closeTimerRef.current = null;
    }
  }

  useEffect(() => {
    if (!popover) return;
    const dismiss = () => {
      cancelPopoverClose();
      setPopover(null);
      setHoveredJob(null);
    };
    const onScroll = (event: Event) => {
      if (
        event.target instanceof Element &&
        event.target.closest("[data-allocation-popover]")
      ) {
        return;
      }
      dismiss();
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") dismiss();
    };
    window.addEventListener("scroll", onScroll, true);
    window.addEventListener("resize", dismiss);
    window.addEventListener("keydown", onKeyDown);
    return () => {
      window.removeEventListener("scroll", onScroll, true);
      window.removeEventListener("resize", dismiss);
      window.removeEventListener("keydown", onKeyDown);
    };
  }, [popover]);

  function openPopover(
    hostname: string,
    gpuIndex: number,
    activeKey: string | null,
    anchorElement: Element | null,
  ) {
    if (!anchorElement) return;
    cancelPopoverClose();
    const rect = anchorElement.getBoundingClientRect();
    setPopover({
      hostname,
      gpuIndex,
      activeKey,
      anchorRect: {
        left: rect.left,
        top: rect.top,
        bottom: rect.bottom,
        width: rect.width,
      },
    });
    if (activeKey) setHoveredJob({ hostname, key: activeKey });
  }

  function schedulePopoverClose() {
    cancelPopoverClose();
    closeTimerRef.current = window.setTimeout(() => {
      setPopover(null);
      setHoveredJob(null);
      closeTimerRef.current = null;
    }, 180);
  }

  function toggleSort(key: HostSortKey) {
    setSort((current) =>
      current.key === key
        ? { key, direction: current.direction === "asc" ? "desc" : "asc" }
        : { key, direction: DESCENDING_FIRST_SORT_KEYS.has(key) ? "desc" : "asc" },
    );
  }

  return (
    <div className="min-w-0 overflow-hidden rounded-lg border border-zinc-200 bg-white shadow-sm dark:border-zinc-800 dark:bg-zinc-950 dark:shadow-none">
      <div className="flex min-h-14 items-center justify-between gap-4 border-b border-zinc-200 px-5 py-3 dark:border-zinc-800 sm:px-6">
        <h2 className="text-lg font-semibold tracking-[-0.02em]">Host Summary</h2>
        <span className="text-sm tabular-nums text-zinc-500 dark:text-zinc-400">
          {hostRows.length} hosts · click a row for details
        </span>
      </div>
      <div className="overflow-x-auto">
        <table className="w-full min-w-[1200px] text-sm">
          <thead>
            <tr className="border-b border-zinc-200 text-left text-zinc-500 dark:border-zinc-800 dark:text-zinc-400">
              {SORTABLE_COLUMNS.map((column) => {
                const active = sort.key === column.key;
                return (
                  <th
                    key={column.key}
                    aria-sort={
                      active
                        ? sort.direction === "asc"
                          ? "ascending"
                          : "descending"
                        : "none"
                    }
                    className="px-5 py-3 font-medium sm:px-6"
                  >
                    <button
                      type="button"
                      onClick={() => toggleSort(column.key)}
                      className="dashboard-control -mx-2 -my-1 inline-flex cursor-pointer items-center gap-1 rounded-md px-2 py-1 hover:bg-zinc-100 hover:text-zinc-900 dark:hover:bg-zinc-800 dark:hover:text-zinc-100"
                      title={`Sort by ${column.label}`}
                    >
                      {column.label}
                      <span
                        aria-hidden="true"
                        className={`text-xs ${active ? "text-zinc-900 dark:text-zinc-100" : "text-zinc-400 dark:text-zinc-500"}`}
                      >
                        {active ? (sort.direction === "asc" ? "▲" : "▼") : "⇅"}
                      </span>
                    </button>
                  </th>
                );
              })}
            </tr>
          </thead>
          <tbody>
            {sortedRows.map((h) => {
              const host = hostsByName.get(h.hostname);
              const agent = agents?.get(h.hostname);
              const meta = allocationMetaByHost.get(h.hostname)!;
              const isHami = isHamiSharedHost(h, host);
              const useSegmentedBars = isHami && meta.hasAllocations;
              const hostHoverActive = hoveredJob?.hostname === h.hostname;
              const ago =
                now > 0
                  ? Math.round((now - new Date(h.lastSeen).getTime()) / 60_000)
                  : 0;
              const status = now > 0 ? hostReportStatus(ago) : "fresh";
              const dotStatus = hostHealthDotStatus(
                status,
                host?.node_conditions?.unschedulable === true,
              );
              const unreporting = status === "unreporting";
              const stale = status !== "fresh";
              const isOpen = expanded === h.hostname;
              const ramPct =
                host?.ram_used_bytes != null &&
                host.ram_total_bytes != null &&
                host.ram_total_bytes > 0
                  ? (host.ram_used_bytes / host.ram_total_bytes) * 100
                  : null;
              return (
                <Fragment key={h.hostname}>
                  <tr
                    onClick={() => setExpanded(isOpen ? null : h.hostname)}
                    onKeyDown={(event) => {
                      if (shouldToggleRowOnKeyDown(event)) {
                        event.preventDefault();
                        setExpanded(isOpen ? null : h.hostname);
                      }
                    }}
                    tabIndex={0}
                    aria-expanded={isOpen}
                    className={`cursor-pointer border-b border-zinc-100 hover:bg-zinc-50 dark:border-zinc-800/50 dark:hover:bg-zinc-900/50 ${stale ? "opacity-50" : ""} ${isOpen ? "bg-zinc-50 dark:bg-zinc-900/50" : ""}`}
                  >
                    <td className="whitespace-nowrap px-5 py-3.5 font-medium sm:px-6">
                      <span className="mr-2 inline-flex">
                        <HealthDot status={dotStatus} />
                      </span>
                      {h.hostname}
                      {unreporting ? (
                        <span className="ml-2 rounded-full bg-red-100 px-2 py-0.5 text-xs font-medium text-red-700 dark:bg-red-900/40 dark:text-red-400">
                          Unreporting
                        </span>
                      ) : status === "stale" ? (
                        <span className="ml-2 rounded-full bg-yellow-100 px-2 py-0.5 text-xs font-medium text-yellow-700 dark:bg-yellow-900/40 dark:text-yellow-400">
                          Stale
                        </span>
                      ) : null}
                      <span className="ml-2 inline-block w-4 text-center text-base leading-none text-zinc-500 dark:text-zinc-400">
                        {isOpen ? "▾" : "▸"}
                      </span>
                      {agent?.queues[0] || agent?.currentJob ? (
                        <div className="mt-0.5 whitespace-normal text-xs font-normal text-zinc-500 dark:text-zinc-400">
                          {agent.queues[0] ?? ""}
                          {agent.queues[0] && agent.currentJob ? " · " : ""}
                          {agent.currentJob &&
                            (agent.currentJob.url ? (
                              <a
                                href={agent.currentJob.url}
                                target="_blank"
                                rel="noreferrer"
                                className="hover:underline"
                                onClick={(event) => event.stopPropagation()}
                              >
                                {agent.currentJob.label ??
                                  (agent.currentJob.buildNumber != null
                                    ? `#${agent.currentJob.buildNumber}`
                                    : "running job")}
                              </a>
                            ) : (
                              (agent.currentJob.label ?? "running job")
                            ))}
                        </div>
                      ) : isHami && meta.distinctJobs > 0 ? (
                        <div className="mt-0.5 whitespace-normal text-xs font-normal text-zinc-500 dark:text-zinc-400">
                          {meta.primaryQueue ? `${meta.primaryQueue} · ` : ""}
                          {meta.distinctJobs} active{" "}
                          {meta.distinctJobs === 1 ? "job" : "jobs"}
                        </div>
                      ) : null}
                    </td>
                    <td className="whitespace-nowrap px-5 py-3.5 sm:px-6">
                      {h.gpuType}
                      {host?.mig_slices ? <MigBadge slices={host.mig_slices} /> : null}
                      {isHami && host?.allocatable_gpus ? (
                        <HamiBadge shares={host.allocatable_gpus} />
                      ) : null}
                    </td>
                    <td className="px-5 py-3.5 sm:px-6">
                      {h.gpuUtil == null ? <EmptyMetric /> : <Meter value={h.gpuUtil} />}
                    </td>
                    <td className="whitespace-nowrap px-5 py-3.5 tabular-nums sm:px-6">
                      <span
                        className={
                          h.maxTemperatureC != null && h.maxTemperatureC >= 85
                            ? "font-medium text-red-600 dark:text-red-400"
                            : h.maxTemperatureC != null && h.maxTemperatureC >= 75
                              ? "font-medium text-yellow-600 dark:text-yellow-400"
                              : ""
                        }
                      >
                        {formatTemperature(h.maxTemperatureC)}
                      </span>
                      {h.maxTemperatureC != null && (
                        <span className="ml-1 text-xs text-zinc-400">max</span>
                      )}
                    </td>
                    <td className="px-5 py-3.5 sm:px-6">
                      <div className="flex items-end gap-1.5" style={{ height: 42 }}>
                        {h.gpus.map((gpu) => {
                          if (!useSegmentedBars) {
                            const pct =
                              gpu.memTotalMb > 0
                                ? Math.round((gpu.memUsedMb / gpu.memTotalMb) * 100)
                                : 0;
                            const barColor =
                              pct > 90
                                ? "bg-red-500 dark:bg-red-400"
                                : pct > 60
                                  ? "bg-blue-500 dark:bg-blue-400"
                                  : "bg-blue-400 dark:bg-blue-500";
                            return (
                              <div
                                key={gpu.index}
                                className="group relative flex flex-col items-center"
                              >
                                <div
                                  className="relative w-3 rounded-sm bg-zinc-100 dark:bg-zinc-800"
                                  style={{ height: 40 }}
                                >
                                  <div
                                    className={`absolute bottom-0 w-full rounded-sm ${barColor}`}
                                    style={{ height: `${Math.max(pct, 2)}%` }}
                                  />
                                </div>
                                <div className="pointer-events-none absolute -top-14 left-1/2 z-50 hidden -translate-x-1/2 whitespace-nowrap rounded border border-zinc-200 bg-white px-2 py-1 text-xs shadow-lg group-hover:block dark:border-zinc-700 dark:bg-zinc-900">
                                  <span className="font-medium">GPU {gpu.index}</span>
                                  <span className="ml-1 text-zinc-400">
                                    {formatMemory(gpu.memUsedMb)} / {formatMemory(gpu.memTotalMb)} ({pct}%)
                                  </span>
                                  <span className="block text-zinc-400">
                                    GPU utilization:{" "}
                                    {gpu.gpuUtil == null ? "not reported" : `${Math.round(gpu.gpuUtil)}%`}
                                  </span>
                                  <span className="block text-zinc-400">
                                    Temp: {formatTemperature(gpu.temperatureC)}
                                    {" · "}
                                    Power: {formatPower(gpu.powerDrawW, gpu.powerLimitW)}
                                  </span>
                                </div>
                              </div>
                            );
                          }

                          const allocs = gpu.allocations ?? [];
                          const unattributedMb = unattributedGpuMemoryMb(
                            gpu,
                            meta.hasAllocations,
                          );
                          const rawShares = [
                            ...allocs.map((alloc) =>
                              gpu.memTotalMb > 0
                                ? Math.max(
                                    (alloc.mem_quota_mb / gpu.memTotalMb) * 100,
                                    0.1,
                                  )
                                : 6,
                            ),
                            ...(unattributedMb > 0 && gpu.memTotalMb > 0
                              ? [(unattributedMb / gpu.memTotalMb) * 100]
                              : []),
                          ];
                          const fittedHeights = computeCompactSegmentHeights(rawShares);
                          const unattributedHeightPct =
                            unattributedMb > 0 && gpu.memTotalMb > 0
                              ? fittedHeights[allocs.length] ?? 0
                              : 0;

                          return (
                            <div
                              key={gpu.index}
                              data-gpu-bar
                              className="relative flex flex-col items-center"
                              onMouseEnter={(event) =>
                                openPopover(
                                  h.hostname,
                                  gpu.index,
                                  null,
                                  event.currentTarget,
                                )
                              }
                              onMouseLeave={schedulePopoverClose}
                            >
                              <div
                                className="flex w-3.5 flex-col-reverse overflow-hidden rounded-sm border border-zinc-200 bg-zinc-100 dark:border-zinc-700 dark:bg-zinc-800"
                                style={{ height: 42 }}
                              >
                                {allocs.map((alloc, allocIdx) => {
                                  const colors = allocationColors(alloc, meta);
                                  const heightPct = fittedHeights[allocIdx] ?? 0;
                                  const nearCap = isAllocationNearCap(
                                    alloc,
                                    gpu.memTotalMb,
                                  );
                                  const highlighted =
                                    hostHoverActive &&
                                    hoveredJob?.key === alloc.allocation_key;
                                  const dimmed = hostHoverActive && !highlighted;
                                  const segClass = `relative block w-full shrink-0 border-t border-white transition-opacity dark:border-zinc-950 ${
                                    dimmed ? "opacity-30" : "opacity-100"
                                  } ${highlighted ? "ring-1 ring-inset ring-white" : ""}`;
                                  const style = {
                                    height: `${Math.min(100, heightPct).toFixed(2)}%`,
                                    backgroundColor: colors.solid,
                                  };
                                  const label = allocationDisplayName(alloc);
                                  const warnPip = nearCap ? (
                                    <span
                                      aria-hidden="true"
                                      className="pointer-events-none absolute inset-x-0 top-0 h-0.5 bg-red-500"
                                    />
                                  ) : null;

                                  if (alloc.kind === "public" && alloc.job_url) {
                                    return (
                                      <a
                                        key={alloc.allocation_key}
                                        href={alloc.job_url}
                                        target="_blank"
                                        rel="noreferrer"
                                        aria-label={`${label} on GPU ${gpu.index}`}
                                        className={segClass}
                                        style={style}
                                        onMouseEnter={(event) =>
                                          openPopover(
                                            h.hostname,
                                            gpu.index,
                                            alloc.allocation_key,
                                            event.currentTarget.closest("[data-gpu-bar]"),
                                          )
                                        }
                                        onClick={(event) => event.stopPropagation()}
                                      >
                                        {warnPip}
                                      </a>
                                    );
                                  }
                                  return (
                                    <div
                                      key={alloc.allocation_key}
                                      aria-label={`${label} on GPU ${gpu.index}`}
                                      className={segClass}
                                      style={style}
                                      onMouseEnter={(event) =>
                                        openPopover(
                                          h.hostname,
                                          gpu.index,
                                          alloc.allocation_key,
                                          event.currentTarget.closest("[data-gpu-bar]"),
                                        )
                                      }
                                    >
                                      {warnPip}
                                    </div>
                                  );
                                })}
                                {unattributedMb > 0 && gpu.memTotalMb > 0 && (
                                  <div
                                    aria-label={`Unattributed GPU memory on GPU ${gpu.index}`}
                                    className="w-full shrink-0 border-t border-white dark:border-zinc-950"
                                    style={{
                                      height: `${unattributedHeightPct.toFixed(2)}%`,
                                      backgroundImage: UNATTRIBUTED_PATTERN,
                                    }}
                                  />
                                )}
                              </div>
                            </div>
                          );
                        })}
                      </div>
                    </td>
                    <td className="px-5 py-3.5 sm:px-6">
                      {host?.cpu_util == null ? (
                        <EmptyMetric />
                      ) : (
                        <Meter
                          value={host.cpu_util}
                          barClass={
                            host.cpu_util > 85
                              ? "bg-red-500 dark:bg-red-400"
                              : "bg-sky-500 dark:bg-sky-400"
                          }
                        />
                      )}
                    </td>
                    <td className="px-5 py-3.5 sm:px-6">
                      {ramPct == null ? (
                        <EmptyMetric />
                      ) : (
                        <Meter
                          value={ramPct}
                          barClass={
                            ramPct > 90
                              ? "bg-red-500 dark:bg-red-400"
                              : "bg-violet-500 dark:bg-violet-400"
                          }
                        />
                      )}
                    </td>
                    <td className="px-5 py-3.5 sm:px-6">
                      <DiskCell host={host} />
                    </td>
                    <td
                      className={`whitespace-nowrap px-5 py-3.5 sm:px-6 ${
                        unreporting
                          ? "text-red-600 dark:text-red-400"
                          : stale
                            ? "text-yellow-600 dark:text-yellow-400"
                            : "text-zinc-500 dark:text-zinc-400"
                      }`}
                    >
                      {stale ? formatAgo(ago) : "just now"}
                    </td>
                  </tr>
                  {isOpen && (
                    <HostDrillDown
                      row={h}
                      host={host}
                      meta={meta}
                      hoveredJob={hoveredJob}
                      onHoverJob={setHoveredJob}
                    />
                  )}
                </Fragment>
              );
            })}
            {hostRows.length === 0 && (
              <tr>
                <td
                  colSpan={COLUMN_COUNT}
                  className="px-5 py-12 text-center text-zinc-400"
                >
                  No GPU data found. Deploy the reporting script to start collecting metrics.
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>
      {popover && (() => {
        const hostRow = sortedRows.find((r) => r.hostname === popover.hostname);
        const gpu = hostRow?.gpus.find((g) => g.index === popover.gpuIndex);
        const meta = hostRow ? allocationMetaByHost.get(hostRow.hostname) : undefined;
        if (!hostRow || !gpu || !meta) return null;
        return (
          <AllocationPopover
            hostname={hostRow.hostname}
            gpu={gpu}
            meta={meta}
            activeKey={popover.activeKey}
            anchorRect={popover.anchorRect}
            onEnter={cancelPopoverClose}
            onLeave={schedulePopoverClose}
            onHoverJob={setHoveredJob}
          />
        );
      })()}
    </div>
  );
}
