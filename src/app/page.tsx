"use client";

import { Suspense, useEffect, useState, useMemo } from "react";
import useSWR from "swr";
import { useUrlFilters } from "@/components/use-url-filters";
import { OpenFailures } from "@/components/open-failures";
import { StatCard } from "@/components/stat-card";
import { BuildChart, BuildDuration } from "@/components/build-chart";
import { BuildsTable, Build } from "@/components/builds-table";
import { SearchableSelect } from "@/components/searchable-select";
import { MultiSelect } from "@/components/multi-select";
import { DateRangePicker } from "@/components/date-range-picker";
import {
  buildsInRange,
  durationStats,
  formatMinutes,
  rangeEndMs,
  redTime,
} from "@/lib/build-stats";
import { urlDate, urlPage } from "@/lib/url-filters";

const fetcher = async (url: string) => {
  const response = await fetch(url);
  if (!response.ok) throw new Error(`Request failed: ${response.status}`);
  return response.json();
};

function daysAgo(n: number): string {
  const d = new Date();
  d.setDate(d.getDate() - n);
  return d.toISOString().split("T")[0];
}

function today(): string {
  return new Date().toISOString().split("T")[0];
}

interface BuildsResponse {
  builds: Build[];
  buildDurations: BuildDuration[];
  summary: { total: number; passed: number; failed: number; passRate: number };
  pagination: { page: number; pageSize: number; totalPages: number };
  error?: string;
}

interface FiltersResponse {
  pipelines: string[];
  branches: string[];
  error?: string;
}

interface BuildGroupsResponse {
  groupsByBuild: Record<
    string,
    Array<{
      group: string;
      state: "passed" | "failed" | "running" | "blocked";
      passed: number;
      failed: number;
      running: number;
      blocked: number;
      total: number;
      failedJobs?: Array<{ name: string; web_url: string }>;
    }>
  >;
  jobNames: string[];
  jobsByBuild: Record<
    string,
    Record<string, Array<[nameIndex: number, state: string, shardStates?: string[]]>>
  >;
  startedJobCountsByBuild: Record<string, number>;
  /** Indexes into jobNames of jobs from `optional` / `soft_fail` YAML steps. */
  optionalJobs?: number[];
  softFailJobs?: number[];
  jobOptions: Array<{ name: string; group: string }>;
  error?: string;
}

function BuildsContent() {
  const [filters, setFilters] = useUrlFilters();
  // Fixed when the page opens, so the range does not shift at midnight.
  const [defaultRange] = useState(() => ({ start: daysAgo(14), end: today() }));
  const pipeline = filters.get("pipeline") ?? "CI";
  const branch = filters.get("branch") ?? "main";
  const startDate = urlDate(filters.get("startDate"), defaultRange.start);
  const endDate = urlDate(filters.get("endDate"), defaultRange.end);
  const page = urlPage(filters.get("page"), 0);
  const hideSoftFail = filters.get("hideSoftFail") === "1";
  const hideOptional = filters.get("hideOptional") === "1";
  const hideOutliers = filters.get("hideOutliers") === "1";
  const selectedGroups = useMemo(() => new Set(filters.getAll("group")), [filters]);
  const selectedJobs = useMemo(() => new Set(filters.getAll("job")), [filters]);
  // Ranges to return to, newest last: each drag-zoom on the chart pushes the
  // range it replaced, and "Zoom out" pops one. Picking a range clears it.
  const [zoomHistory, setZoomHistory] = useState<
    Array<{ start: string; end: string }>
  >([]);

  function setRange(start: string, end: string) {
    setFilters({ startDate: start, endDate: end, page: null });
  }

  const params = new URLSearchParams();
  if (pipeline) params.set("pipeline", pipeline);
  if (branch) params.set("branch", branch);
  if (startDate) params.set("startDate", startDate);
  if (endDate) params.set("endDate", endDate);
  params.set("page", String(page));
  if (selectedJobs.size > 0) {
    params.set("jobNames", [...selectedJobs].join(","));
  } else if (selectedGroups.size > 0) {
    params.set("jobGroups", [...selectedGroups].join(","));
  }
  const queryString = params.toString();
  const apiUrl = `/api/builds?${queryString}`;

  const { data: filterOptions } = useSWR<FiltersResponse>(
    "/api/builds/filters",
    fetcher
  );

  const { data, error, isLoading } = useSWR<BuildsResponse>(apiUrl, fetcher, {
    refreshInterval: 5 * 60 * 1000,
    keepPreviousData: true,
  });

  const {
    builds: buildRows = [],
    buildDurations = [],
    summary = { total: 0, passed: 0, failed: 0, passRate: 0 },
    pagination = { page: 0, pageSize: 50, totalPages: 0 },
  } = data ?? {};

  const buildIds = useMemo(
    () => buildRows.map((build) => build.id),
    [buildRows],
  );
  const groupsUrl =
    buildIds.length > 0
      ? `/api/builds/groups?buildIds=${encodeURIComponent(buildIds.join(","))}`
      : null;
  const { data: groupData } = useSWR<BuildGroupsResponse>(groupsUrl, fetcher, {
    refreshInterval: 5 * 60 * 1000,
    keepPreviousData: true,
  });
  const groupsLoading = groupsUrl !== null && !groupData;

  const builds = useMemo(
    () =>
      buildRows.map((build) => ({
        ...build,
        testGroups: (groupData?.groupsByBuild?.[build.id] ?? []).map((group) => ({
          ...group,
          jobs: [],
        })),
      })),
    [buildRows, groupData?.groupsByBuild],
  );

  const allGroupNames = useMemo(() => {
    const groups = new Set<string>();
    for (const build of builds) {
      for (const g of build.testGroups ?? []) {
        groups.add(g.group);
      }
    }
    return [...groups].sort();
  }, [builds]);

  const jobToGroup = useMemo(() => {
    const map = new Map<string, string>();
    for (const option of groupData?.jobOptions ?? []) {
      map.set(option.name, option.group);
    }
    return map;
  }, [groupData?.jobOptions]);

  const availableJobNames = useMemo(() => {
    const groupFilter = selectedGroups.size > 0 ? selectedGroups : null;
    return (groupData?.jobOptions ?? [])
      .filter((option) => !groupFilter || groupFilter.has(option.group))
      .map((option) => option.name);
  }, [groupData?.jobOptions, selectedGroups]);

  // "Now" for the headline numbers, refreshed each minute so a red stretch
  // that is still open keeps growing.
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 60_000);
    return () => window.clearInterval(timer);
  }, []);
  // While a new range loads, SWR keeps the previous range's builds: show the
  // ones inside the new range right away, as Datadog does on a zoom. Once the
  // new range arrives this filter keeps every build.
  const chartBuilds = useMemo(
    () => buildsInRange(buildDurations, startDate, endDate, now),
    [buildDurations, startDate, endDate, now],
  );

  const headline = useMemo(() => {
    return {
      duration: durationStats(chartBuilds),
      red: branch ? redTime(chartBuilds, rangeEndMs(endDate, now)) : null,
    };
  }, [chartBuilds, branch, endDate, now]);

  if (isLoading && !data) {
    return (
      <div className="flex h-64 items-center justify-center text-zinc-400">
        Loading builds...
      </div>
    );
  }

  if (error || data?.error) {
    return (
      <div className="flex h-64 items-center justify-center text-red-400">
        Failed to load build data. Check Databricks connection.
      </div>
    );
  }

  const start = page * pagination.pageSize + 1;
  const end = Math.min((page + 1) * pagination.pageSize, summary.total);

  return (
    <div className="space-y-6">
      <div className="flex flex-col gap-4 sm:flex-row sm:items-center sm:justify-between">
        <h1 className="text-2xl font-semibold">Builds</h1>
        <div className="flex gap-3">
          <SearchableSelect
            label="Pipeline"
            value={pipeline}
            onChange={(v) => setFilters({ pipeline: v === "CI" ? null : v, page: null })}
            options={filterOptions?.pipelines ?? []}
            allLabel="All Pipelines"
          />
          <SearchableSelect
            label="Branch"
            value={branch}
            onChange={(v) => setFilters({ branch: v === "main" ? null : v, page: null })}
            options={filterOptions?.branches ?? []}
            allLabel="All Branches"
          />
          <DateRangePicker
            startDate={startDate}
            endDate={endDate}
            onChange={(s, e) => {
              setZoomHistory([]);
              setRange(s, e);
            }}
          />
        </div>
      </div>

      {pipeline === "CI" && branch === "main" && <OpenFailures />}

      <div className="grid grid-cols-2 gap-3 sm:grid-cols-3 sm:gap-4">
        <StatCard
          label="Pass rate"
          className="col-span-2 sm:col-span-1"
          value={`${summary.passRate}%`}
          color={summary.passRate >= 80 ? "green" : summary.passRate >= 50 ? "yellow" : "red"}
          detail={`${summary.passed.toLocaleString()} passed, ${summary.failed.toLocaleString()} failed`}
        />
        <StatCard
          label="Median build duration"
          value={headline.duration ? formatMinutes(headline.duration.p50) : "—"}
          detail={
            headline.duration
              ? `p90 ${formatMinutes(headline.duration.p90)}`
              : "No finished builds"
          }
        />
        <StatCard
          label="Time red"
          value={headline.red ? `${Math.round(headline.red.share * 100)}%` : "—"}
          color={
            !headline.red
              ? "default"
              : headline.red.share < 0.1
                ? "green"
                : headline.red.share < 0.3
                  ? "yellow"
                  : "red"
          }
          detail={
            !branch
              ? "Pick a branch to see how long it was red"
              : headline.red
                ? headline.red.longestMs > 0
                  ? `longest red stretch ${formatMinutes(headline.red.longestMs / 60_000)}`
                  : "never red in this range"
                : "No finished builds"
          }
        />
      </div>

      <BuildChart
        data={chartBuilds}
        hideOutliers={hideOutliers}
        onRangeSelect={(start, end) => {
          setZoomHistory((history) => [
            ...history,
            { start: startDate, end: endDate },
          ]);
          setRange(start, end);
        }}
        onZoomOut={
          zoomHistory.length > 0
            ? () => {
                const previous = zoomHistory[zoomHistory.length - 1];
                setZoomHistory(zoomHistory.slice(0, -1));
                setRange(previous.start, previous.end);
              }
            : undefined
        }
      />

      <div className="flex flex-col gap-3 sm:flex-row sm:items-end sm:justify-between sm:gap-4">
        <div className="flex min-w-0 gap-3">
          <MultiSelect
            label="Job Groups"
            selected={selectedGroups}
            onChange={(groups) => {
              const jobs =
                groups.size === 0
                  ? [...selectedJobs]
                  : [...selectedJobs].filter((name) =>
                      groups.has(jobToGroup.get(name) ?? ""),
                    );
              setFilters({ group: [...groups], job: jobs, page: null });
            }}
            options={allGroupNames}
            placeholder="All Groups"
          />
          <MultiSelect
            label="Jobs"
            selected={selectedJobs}
            onChange={(v) => {
              const groups = new Set(selectedGroups);
              for (const name of v) {
                const group = jobToGroup.get(name);
                if (group) groups.add(group);
              }
              setFilters({ group: [...groups], job: [...v], page: null });
            }}
            options={availableJobNames}
            placeholder="All Jobs"
          />
        </div>
        <div className="flex flex-wrap gap-x-4 gap-y-1">
          <label className="flex min-h-11 items-center gap-2 text-xs text-zinc-500 sm:min-h-10 dark:text-zinc-400">
            <input
              type="checkbox"
              checked={hideSoftFail}
              onChange={(e) => setFilters({ hideSoftFail: e.target.checked ? "1" : null })}
              className="rounded border-zinc-300"
            />
            Hide soft fail
          </label>
          <label className="flex min-h-11 items-center gap-2 text-xs text-zinc-500 sm:min-h-10 dark:text-zinc-400">
            <input
              type="checkbox"
              checked={hideOptional}
              onChange={(e) => setFilters({ hideOptional: e.target.checked ? "1" : null })}
              className="rounded border-zinc-300"
            />
            Hide optional
          </label>
          <label className="flex min-h-11 items-center gap-2 text-xs text-zinc-500 sm:min-h-10 dark:text-zinc-400">
            <input
              type="checkbox"
              checked={hideOutliers}
              onChange={(e) => setFilters({ hideOutliers: e.target.checked ? "1" : null })}
              className="rounded border-zinc-300"
            />
            Hide outliers (≥6h)
          </label>
        </div>
      </div>

      <BuildsTable
        builds={builds}
        jobNames={groupData?.jobNames ?? []}
        jobsByBuild={groupData?.jobsByBuild ?? {}}
        startedJobCountsByBuild={groupData?.startedJobCountsByBuild ?? {}}
        optionalJobs={groupData?.optionalJobs ?? []}
        softFailJobs={groupData?.softFailJobs ?? []}
        showBranch={!branch}
        hideSoftFail={hideSoftFail}
        hideOptional={hideOptional}
        selectedGroups={selectedGroups}
        selectedJobs={selectedJobs}
        groupsLoading={groupsLoading}
      />
      {pagination.totalPages > 1 && (
        <div className="flex items-center justify-between">
          <p className="text-sm text-zinc-500 dark:text-zinc-400">
            Showing {start}–{end} of {summary.total} builds
          </p>
          <div className="flex gap-2">
            <button
              onClick={() => setFilters({ page: page > 1 ? String(page - 1) : null })}
              disabled={page === 0}
              className="min-h-11 rounded-md border border-zinc-200 px-3 text-sm font-medium transition-colors hover:bg-zinc-100 active:scale-[0.98] disabled:opacity-40 disabled:hover:bg-transparent sm:min-h-10 dark:border-zinc-700 dark:hover:bg-zinc-800"
            >
              Previous
            </button>
            <button
              onClick={() => setFilters({ page: String(page + 1) })}
              disabled={page + 1 >= pagination.totalPages}
              className="min-h-11 rounded-md border border-zinc-200 px-3 text-sm font-medium transition-colors hover:bg-zinc-100 active:scale-[0.98] disabled:opacity-40 disabled:hover:bg-transparent sm:min-h-10 dark:border-zinc-700 dark:hover:bg-zinc-800"
            >
              Next
            </button>
          </div>
        </div>
      )}
    </div>
  );
}

export default function BuildsPage() {
  return (
    <Suspense
      fallback={
        <div className="flex h-64 items-center justify-center text-zinc-400">
          Loading builds...
        </div>
      }
    >
      <BuildsContent />
    </Suspense>
  );
}
