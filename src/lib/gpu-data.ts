import { unstable_cache } from "next/cache";
import { getDb } from "@/lib/db";
import { joinGpuHostsToAgents } from "@/lib/buildkite-agent-query";
import {
  attachAllocationsToLatest,
  queryLatestEnrichedGpuAllocations,
} from "@/lib/gpu-allocations";
import { queryHostLatest, queryRetiredHosts } from "@/lib/gpu-host-data";
import { withoutRetiredHosts } from "@/lib/gpu-host-view";
import type {
  GpuHistoryResponse,
  GpuHostAgent,
  GpuLatest,
  GpuLatestResponse,
  GpuOverviewPoint,
  GpuSnapshot,
} from "@/lib/gpu-types";

const LATEST_LOOKBACK_HOURS = 720;

type DbValue = string | number | Date | null;
type DbRow = Record<string, DbValue>;

function isoString(value: DbValue): string {
  if (value instanceof Date) return value.toISOString();
  return String(value);
}

export function parseGpuHours(value: string | null): number {
  return Math.min(Math.max(parseInt(value ?? "24", 10) || 24, 1), 720);
}

export function gpuBucketMinutes(hours: number): number {
  if (hours <= 1) return 1;
  if (hours <= 6) return 2;
  if (hours <= 24) return 5;
  if (hours <= 168) return 30;
  if (hours <= 336) return 60;
  return 120;
}

function normalizeSnapshots(rows: DbRow[]): GpuSnapshot[] {
  return rows.map((row) => ({
    time_bucket: isoString(row.time_bucket),
    hostname: String(row.hostname),
    gpu_name: row.gpu_name == null ? null : String(row.gpu_name),
    mem_pct_sum: Number(row.mem_pct_sum),
    gpu_util_sum: Number(row.gpu_util_sum),
    gpu_util_count: Number(row.gpu_util_count),
    sample_count: Number(row.sample_count),
  }));
}

function nullableNumber(value: DbValue): number | null {
  if (value == null) return null;
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : null;
}

function normalizeLatest(rows: DbRow[]): GpuLatest[] {
  return rows.map((row) => ({
    hostname: String(row.hostname),
    gpu_index: Number(row.gpu_index),
    gpu_name: row.gpu_name == null ? null : String(row.gpu_name),
    gpu_util: nullableNumber(row.gpu_util),
    mem_used_mb: Number(row.mem_used_mb),
    mem_total_mb: Number(row.mem_total_mb),
    temperature_c: nullableNumber(row.temperature_c),
    power_draw_w: nullableNumber(row.power_draw_w),
    power_limit_w: nullableNumber(row.power_limit_w),
    reported_at: isoString(row.reported_at),
  }));
}

function percentile(values: number[], quantile: number): number {
  if (values.length === 0) return 0;
  const sorted = [...values].sort((a, b) => a - b);
  const position = (sorted.length - 1) * quantile;
  const lower = Math.floor(position);
  const upper = Math.ceil(position);
  if (lower === upper) return sorted[lower];
  return sorted[lower] + (sorted[upper] - sorted[lower]) * (position - lower);
}

export function summarizeGpuHistory(
  history: GpuHistoryResponse,
): GpuOverviewPoint[] {
  const buckets = new Map<
    number,
    Map<
      string,
      { memPctSum: number; gpuUtilSum: number; gpuUtilCount: number; sampleCount: number }
    >
  >();

  for (const snapshot of history.snapshots) {
    const time = new Date(snapshot.time_bucket).getTime();
    const hosts = buckets.get(time) ?? new Map();
    const host = hosts.get(snapshot.hostname) ?? {
      memPctSum: 0,
      gpuUtilSum: 0,
      gpuUtilCount: 0,
      sampleCount: 0,
    };
    host.memPctSum += snapshot.mem_pct_sum;
    host.gpuUtilSum += snapshot.gpu_util_sum;
    host.gpuUtilCount += snapshot.gpu_util_count;
    host.sampleCount += snapshot.sample_count;
    hosts.set(snapshot.hostname, host);
    buckets.set(time, hosts);
  }

  return [...buckets.entries()]
    .map(([time, hosts]) => {
      const activeHosts = [...hosts.values()].filter(
        (host) => host.sampleCount > 0,
      );
      const memoryValues = activeHosts.map(
        (host) => host.memPctSum / host.sampleCount,
      );
      const gpuValues = activeHosts
        .filter((host) => host.gpuUtilCount > 0)
        .map((host) => host.gpuUtilSum / host.gpuUtilCount);
      return {
        time,
        memoryP50: Math.round(percentile(memoryValues, 0.5)),
        memoryP90: Math.round(percentile(memoryValues, 0.9)),
        memoryPeak: Math.round(Math.max(...memoryValues, 0)),
        ...(gpuValues.length > 0
          ? {
              gpuP50: Math.round(percentile(gpuValues, 0.5)),
              gpuP90: Math.round(percentile(gpuValues, 0.9)),
              gpuPeak: Math.round(Math.max(...gpuValues)),
            }
          : { gpuP50: null, gpuP90: null, gpuPeak: null }),
      };
    })
    .sort((a, b) => a.time - b.time);
}

export async function queryGpuHistory(
  requestedHours: number,
  hostname = "",
): Promise<GpuHistoryResponse> {
  const hours = Math.min(Math.max(requestedHours || 24, 1), 720);
  const bucketMinutes = gpuBucketMinutes(hours);
  const db = getDb();
  const hostFilter = hostname ? db`AND hostname = ${hostname}` : db``;

  // Preserve the fine 1m/2m resolution for short interactive windows. All
  // longer ranges use the incremental 5-minute rollup populated at ingestion.
  const rows = hours <= 6
    ? await db`
        SELECT
          date_bin(
            INTERVAL '1 minute' * ${bucketMinutes},
            reported_at,
            TIMESTAMPTZ 'epoch'
          ) AS time_bucket,
          hostname,
          gpu_name,
          ROUND(SUM(CASE
            WHEN mem_total_mb > 0 THEN mem_used_mb / mem_total_mb * 100
            ELSE 0
          END)::numeric, 2) AS mem_pct_sum,
          ROUND(COALESCE(SUM(gpu_util), 0)::numeric, 2) AS gpu_util_sum,
          COUNT(gpu_util)::bigint AS gpu_util_count,
          COUNT(*)::bigint AS sample_count
        FROM gpu_snapshots
        WHERE reported_at > NOW() - INTERVAL '1 hour' * ${hours}
          ${hostFilter}
        GROUP BY time_bucket, hostname, gpu_name
        ORDER BY time_bucket ASC, hostname ASC, gpu_name ASC
      `
    : await db`
        SELECT
          date_bin(
            INTERVAL '1 minute' * ${bucketMinutes},
            time_bucket,
            TIMESTAMPTZ 'epoch'
          ) AS time_bucket,
          hostname,
          NULLIF(gpu_name, 'Unknown') AS gpu_name,
          ROUND(SUM(mem_pct_sum)::numeric, 2) AS mem_pct_sum,
          ROUND(SUM(gpu_util_sum)::numeric, 2) AS gpu_util_sum,
          SUM(COALESCE(gpu_util_count, sample_count))::bigint AS gpu_util_count,
          SUM(sample_count)::bigint AS sample_count
        FROM gpu_history_5m
        WHERE time_bucket > NOW() - INTERVAL '1 hour' * ${hours}
          ${hostFilter}
        GROUP BY 1, hostname, NULLIF(gpu_name, 'Unknown')
        ORDER BY 1 ASC, hostname ASC, gpu_name ASC
      `;

  return {
    hours,
    snapshots: normalizeSnapshots(rows as unknown as DbRow[]),
  };
}

export async function queryGpuLatest(): Promise<GpuLatest[]> {
  const db = getDb();
  const rows = await db`
    WITH RECURSIVE gpu_keys(hostname, gpu_index) AS (
      (
        SELECT hostname, gpu_index
        FROM gpu_snapshots
        WHERE reported_at > NOW() - INTERVAL '1 hour' * ${LATEST_LOOKBACK_HOURS}
        ORDER BY hostname, gpu_index
        LIMIT 1
      )
      UNION ALL
      SELECT next_key.hostname, next_key.gpu_index
      FROM gpu_keys current_key
      CROSS JOIN LATERAL (
        SELECT hostname, gpu_index
        FROM gpu_snapshots
        WHERE (hostname, gpu_index) > (current_key.hostname, current_key.gpu_index)
          AND reported_at > NOW() - INTERVAL '1 hour' * ${LATEST_LOOKBACK_HOURS}
        ORDER BY hostname, gpu_index
        LIMIT 1
      ) next_key
    )
    SELECT l.hostname, l.gpu_index, l.gpu_name, l.gpu_util,
           l.mem_used_mb, l.mem_total_mb,
           l.temperature_c, l.power_draw_w, l.power_limit_w,
           l.reported_at
    FROM gpu_keys k
    CROSS JOIN LATERAL (
      SELECT hostname, gpu_index, gpu_name, gpu_util, mem_used_mb, mem_total_mb,
             temperature_c, power_draw_w, power_limit_w, reported_at
      FROM gpu_snapshots s
      WHERE s.hostname = k.hostname AND s.gpu_index = k.gpu_index
      ORDER BY s.reported_at DESC
      LIMIT 1
    ) l
    ORDER BY l.hostname, l.gpu_index
  `;

  return normalizeLatest(rows as unknown as DbRow[]);
}

// Joins each GPU host to the connected Buildkite agent running on it, matched
// by normalized hostname (see normalizeHostname). Hosts with no matching
// agent — reporters without an agent, or agents whose Buildkite hostname does
// not line up with the reported GPU hostname — come back with null agent
// fields so the mismatch is visible instead of silently dropped.
export interface AgentHostCandidateRow {
  gpu_hostname: string;
  agent_name: string | null;
  hostname: string | null;
  queues: unknown;
  job_id: string | null;
  job_label: string | null;
  build_number: number | null;
  job_url: string | null;
  polled_at: DbValue;
}

/**
 * Deduplicate candidate agent-host rows by keeping each agent's newest polled_at
 * snapshot so an agent that moved between hosts cannot be restored to an older host.
 */
export function selectLatestAgentSnapshots(rows: AgentHostCandidateRow[]): {
  hostnames: string[];
  agents: Array<{
    agentName: string;
    hostname: string | null;
    queues: string[];
    job: {
      id: string;
      label: string | null;
      buildNumber: number | null;
      url: string | null;
    } | null;
  }>;
  polledAtByAgent: Map<string, string>;
} {
  const hostnamesSet = new Set<string>();
  const latestByAgent = new Map<
    string,
    {
      polledMs: number;
      polledIso: string;
      agent: {
        agentName: string;
        hostname: string | null;
        queues: string[];
        job: {
          id: string;
          label: string | null;
          buildNumber: number | null;
          url: string | null;
        } | null;
      };
    }
  >();

  for (const row of rows) {
    hostnamesSet.add(String(row.gpu_hostname));
    if (row.agent_name == null) continue;
    const agentName = String(row.agent_name);
    const polledIso = isoString(row.polled_at);
    const polledMs = Date.parse(polledIso);
    const existing = latestByAgent.get(agentName);
    if (
      existing &&
      Number.isFinite(existing.polledMs) &&
      (!Number.isFinite(polledMs) || polledMs <= existing.polledMs)
    ) {
      continue;
    }
    latestByAgent.set(agentName, {
      polledMs,
      polledIso,
      agent: {
        agentName,
        hostname: row.hostname == null ? null : String(row.hostname),
        queues: Array.isArray(row.queues) ? (row.queues as unknown[]).map(String) : [],
        job:
          row.job_id == null
            ? null
            : {
                id: String(row.job_id),
                label: row.job_label == null ? null : String(row.job_label),
                buildNumber: row.build_number == null ? null : Number(row.build_number),
                url: row.job_url == null ? null : String(row.job_url),
              },
      },
    });
  }

  const agents = [];
  const polledAtByAgent = new Map<string, string>();
  for (const [agentName, entry] of latestByAgent) {
    agents.push(entry.agent);
    polledAtByAgent.set(agentName, entry.polledIso);
  }
  return { hostnames: [...hostnamesSet], agents, polledAtByAgent };
}

export async function queryGpuHostAgents(): Promise<GpuHostAgent[]> {
  const db = getDb();
  // Pure skip-scan over distinct hostnames in idx_gpu_snapshots_host (one seek
  // per host, avoiding retired-host index scans), filter to hosts active within
  // LATEST_LOOKBACK_HOURS, probe idx_buildkite_agent_snapshots_short_host, and
  // verify no newer global snapshot exists for each candidate agent_name so a
  // moved agent can never be restored to its previous host.
  const rows = await db`
    WITH RECURSIVE all_hosts(hostname) AS (
      (
        SELECT hostname
        FROM gpu_snapshots
        ORDER BY hostname
        LIMIT 1
      )
      UNION ALL
      SELECT next_key.hostname
      FROM all_hosts current_key
      CROSS JOIN LATERAL (
        SELECT hostname
        FROM gpu_snapshots
        WHERE hostname > current_key.hostname
        ORDER BY hostname
        LIMIT 1
      ) next_key
    ),
    host_keys AS (
      SELECT h.hostname, split_part(lower(h.hostname), '.', 1) AS short_host
      FROM all_hosts h
      WHERE EXISTS (
        SELECT 1
        FROM gpu_snapshots g
        WHERE g.hostname = h.hostname
          AND g.reported_at > NOW() - INTERVAL '1 hour' * ${LATEST_LOOKBACK_HOURS}
      )
    ),
    candidates AS (
      SELECT DISTINCT ON (a.agent_name)
        a.agent_name, a.hostname, a.short_host, a.queues,
        a.job_id, a.job_label, a.build_number, a.job_url, a.polled_at
      FROM host_keys h
      JOIN LATERAL (
        SELECT DISTINCT ON (s.agent_name)
          s.agent_name, s.hostname, split_part(lower(s.hostname), '.', 1) AS short_host,
          s.queues, s.job_id, s.job_label, s.build_number, s.job_url, s.polled_at
        FROM buildkite_agent_snapshots s
        WHERE split_part(lower(s.hostname), '.', 1) = h.short_host
          AND s.polled_at > NOW() - INTERVAL '1 hour'
        ORDER BY s.agent_name, s.polled_at DESC
      ) a ON true
      ORDER BY a.agent_name, a.polled_at DESC
    )
    SELECT h.hostname AS gpu_hostname,
           c.agent_name, c.hostname, c.queues,
           c.job_id, c.job_label, c.build_number, c.job_url, c.polled_at
    FROM host_keys h
    LEFT JOIN candidates c
      ON c.short_host = h.short_host
      AND NOT EXISTS (
        SELECT 1
        FROM buildkite_agent_snapshots newer
        WHERE newer.polled_at > c.polled_at
          AND newer.polled_at > NOW() - INTERVAL '1 hour'
          AND newer.agent_name = c.agent_name
          AND newer.hostname IS NOT NULL
      )
    ORDER BY h.hostname
  `;

  const { hostnames, agents, polledAtByAgent } = selectLatestAgentSnapshots(
    rows as unknown as AgentHostCandidateRow[],
  );
  const joined = joinGpuHostsToAgents(hostnames, agents);

  return hostnames.map((hostname) => {
    const agent = joined.get(hostname) ?? null;
    return {
      hostname,
      agentName: agent?.agentName ?? null,
      queues: agent?.queues ?? [],
      currentJob: agent?.job ?? null,
      polledAt: agent ? (polledAtByAgent.get(agent.agentName) ?? null) : null,
    };
  });
}

const getCachedInitialHistory = unstable_cache(
  () => queryGpuHistory(24),
  ["gpu-initial-history-v2"],
  { revalidate: 60, tags: ["gpu-history"] },
);

/** Current GPU and host rows, without hosts the alert worker retired. */
export async function queryLatestGpuResponse(): Promise<GpuLatestResponse> {
  const [latest, hosts, retiredAt, allocationData] = await Promise.all([
    queryGpuLatest(),
    queryHostLatest(),
    queryRetiredHosts(),
    queryLatestEnrichedGpuAllocations(),
  ]);
  const withAllocations = attachAllocationsToLatest(
    latest,
    allocationData.rows,
    allocationData.labelsByPod,
  );
  return {
    ...withoutRetiredHosts(withAllocations, hosts, retiredAt),
    checked_at: new Date().toISOString(),
  };
}

const getCachedInitialLatest = unstable_cache(
  queryLatestGpuResponse,
  ["gpu-initial-latest-v6"],
  { revalidate: 30, tags: ["gpu-latest"] },
);

export async function getInitialGpuData() {
  const [history, latestResponse] = await Promise.all([
    getCachedInitialHistory(),
    getCachedInitialLatest(),
  ]);
  return {
    overview: summarizeGpuHistory(history),
    latest: latestResponse.latest,
    hosts: latestResponse.hosts,
    latestCheckedAt: latestResponse.checked_at,
    asOf: Date.now(),
  };
}
