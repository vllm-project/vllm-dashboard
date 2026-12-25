import { getDb } from "@/lib/db";
import { hasPostgresErrorCode } from "@/lib/postgres-errors";
import { PUBLIC_BUILDKITE_PIPELINES } from "@/lib/gpu-report";
import type { GpuAllocation, GpuLatest } from "@/lib/gpu-types";

/** Drop allocation rows older than this many minutes behind the GPU's newest reading. */
export const ALLOCATION_STALE_GAP_MS = 2 * 60_000;

type DbRow = Record<string, unknown>;

export interface StoredGpuAllocationRow {
  hostname: string;
  gpu_index: number;
  allocation_key: string;
  kind: "public" | "other";
  pod_name: string | null;
  pipeline: string | null;
  build_number: number | null;
  job_uuid: string | null;
  job_url: string | null;
  queue: string | null;
  mem_quota_mb: number;
  mem_used_mb: number | null;
  reported_at: string;
}

export interface AgentPodLabel {
  jobLabel: string | null;
  buildNumber: number | null;
}

function isoString(value: unknown): string {
  if (value instanceof Date) return value.toISOString();
  return String(value);
}

function nullableNumber(value: unknown): number | null {
  if (value == null) return null;
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : null;
}

function nullableString(value: unknown): string | null {
  if (value == null) return null;
  const trimmed = String(value).trim();
  return trimmed.length > 0 ? trimmed : null;
}

export function normalizeStoredAllocationRow(row: DbRow): StoredGpuAllocationRow {
  return {
    hostname: String(row.hostname),
    gpu_index: Number(row.gpu_index),
    allocation_key: String(row.allocation_key),
    kind: row.kind === "public" ? "public" : "other",
    pod_name: nullableString(row.pod_name),
    pipeline: nullableString(row.pipeline),
    build_number: nullableNumber(row.build_number),
    job_uuid: nullableString(row.job_uuid),
    job_url: nullableString(row.job_url),
    queue: nullableString(row.queue),
    mem_quota_mb: Number(row.mem_quota_mb),
    mem_used_mb: nullableNumber(row.mem_used_mb),
    reported_at: isoString(row.reported_at),
  };
}

/**
 * Reads current per-GPU allocations reported within the last hour. Returns an
 * empty list when the database does not yet have the gpu_allocations table
 * (42P01), matching queryRetiredHosts.
 */
export async function queryGpuAllocations(
  db: ReturnType<typeof getDb> = getDb(),
): Promise<StoredGpuAllocationRow[]> {
  let rows;
  try {
    rows = await db`
      SELECT hostname, gpu_index, allocation_key, kind, pod_name,
             pipeline, build_number, job_uuid, job_url, queue,
             mem_quota_mb, mem_used_mb, reported_at
      FROM gpu_allocations
      WHERE reported_at > NOW() - INTERVAL '1 hour'
      ORDER BY hostname, gpu_index, mem_quota_mb DESC, allocation_key ASC
    `;
  } catch (error) {
    if (hasPostgresErrorCode(error, "42P01")) return [];
    throw error;
  }
  return (rows as unknown as DbRow[]).map(normalizeStoredAllocationRow);
}

/**
 * Enriches active Kubernetes pod names with Buildkite step labels via targeted
 * index lookups on idx_buildkite_agent_snapshots_host (hostname, polled_at DESC)
 * instead of scanning the full 1-hour agent snapshot window.
 */
export async function queryAgentLabelsByPodNames(
  podNames: readonly string[],
  db: ReturnType<typeof getDb> = getDb(),
): Promise<Map<string, AgentPodLabel>> {
  const uniquePods = [...new Set(podNames.filter((name) => name.length > 0))];
  if (uniquePods.length === 0) return new Map();

  const rows = await db`
    SELECT p.pod_name, a.job_label, a.build_number
    FROM unnest(${uniquePods}::text[]) AS p(pod_name)
    CROSS JOIN LATERAL (
      SELECT job_label, build_number
      FROM buildkite_agent_snapshots s
      WHERE s.hostname = p.pod_name
        AND s.polled_at > NOW() - INTERVAL '1 hour'
      ORDER BY s.polled_at DESC
      LIMIT 1
    ) a
  `;

  const labels = new Map<string, AgentPodLabel>();
  for (const row of rows as unknown as DbRow[]) {
    labels.set(String(row.pod_name), {
      jobLabel: nullableString(row.job_label),
      buildNumber: nullableNumber(row.build_number),
    });
  }
  return labels;
}

/**
 * Converts stored allocation rows into public-safe API objects enriched with
 * Buildkite step names. Non-allowlisted or 'other' workloads are stripped of
 * any job identity fields as defense in depth.
 */
export function toPublicGpuAllocation(
  row: StoredGpuAllocationRow,
  labelsByPod: ReadonlyMap<string, AgentPodLabel>,
): GpuAllocation {
  const isAllowlistedPublic =
    row.kind === "public" &&
    row.pipeline !== null &&
    PUBLIC_BUILDKITE_PIPELINES.has(row.pipeline);

  if (!isAllowlistedPublic) {
    return {
      allocation_key: row.allocation_key,
      kind: "other",
      pipeline: null,
      build_number: null,
      job_uuid: null,
      job_label: null,
      job_url: null,
      queue: null,
      mem_quota_mb: row.mem_quota_mb,
      mem_used_mb: row.mem_used_mb,
    };
  }

  const enriched = row.pod_name ? labelsByPod.get(row.pod_name) : undefined;
  return {
    allocation_key: row.allocation_key,
    kind: "public",
    pipeline: row.pipeline,
    build_number: row.build_number ?? enriched?.buildNumber ?? null,
    job_uuid: row.job_uuid,
    job_label: enriched?.jobLabel ?? null,
    job_url: row.job_url,
    queue: row.queue,
    mem_quota_mb: row.mem_quota_mb,
    mem_used_mb: row.mem_used_mb,
  };
}

/**
 * Attaches fresh per-GPU allocations onto latest GPU rows. Allocations older
 * than ALLOCATION_STALE_GAP_MS behind a GPU's newest snapshot are omitted so a
 * downgraded or failed pod-list read never pins stale jobs onto an active GPU.
 */
export function attachAllocationsToLatest(
  latest: readonly GpuLatest[],
  storedRows: readonly StoredGpuAllocationRow[],
  labelsByPod: ReadonlyMap<string, AgentPodLabel>,
): GpuLatest[] {
  if (storedRows.length === 0) return [...latest];

  const byGpu = new Map<string, StoredGpuAllocationRow[]>();
  for (const row of storedRows) {
    const key = `${row.hostname.toLowerCase()}:${row.gpu_index}`;
    const list = byGpu.get(key);
    if (list) list.push(row);
    else byGpu.set(key, [row]);
  }

  return latest.map((gpu) => {
    const key = `${gpu.hostname.toLowerCase()}:${gpu.gpu_index}`;
    const matching = byGpu.get(key);
    if (!matching || matching.length === 0) return gpu;

    const gpuMs = Date.parse(gpu.reported_at);
    const fresh = matching.filter((row) => {
      const allocMs = Date.parse(row.reported_at);
      if (!Number.isFinite(gpuMs) || !Number.isFinite(allocMs)) return false;
      return gpuMs - allocMs <= ALLOCATION_STALE_GAP_MS;
    });
    if (fresh.length === 0) return gpu;

    return {
      ...gpu,
      allocations: fresh.map((row) => toPublicGpuAllocation(row, labelsByPod)),
    };
  });
}

export async function queryLatestEnrichedGpuAllocations(
  db: ReturnType<typeof getDb> = getDb(),
): Promise<{
  rows: StoredGpuAllocationRow[];
  labelsByPod: Map<string, AgentPodLabel>;
}> {
  const rows = await queryGpuAllocations(db);
  const publicPodNames = rows.flatMap((row) =>
    row.kind === "public" && row.pod_name ? [row.pod_name] : [],
  );
  const labelsByPod = await queryAgentLabelsByPodNames(publicPodNames, db);
  return { rows, labelsByPod };
}
