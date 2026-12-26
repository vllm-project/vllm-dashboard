"use client";

import Link from "next/link";
import useSWR from "swr";
import { JobName } from "@/components/job-name";
import { formatRelativeTime } from "@/lib/alerts-shared";
import { fetchJson } from "@/lib/fetch-json";
import { openFailuresTitle, type OpenFailure } from "@/lib/open-failures";

const VISIBLE = 5;

/** What is broken on main right now, newest first. */
export function OpenFailures() {
  const { data, error } = useSWR<{ failures: OpenFailure[] }>(
    "/api/alerts/main-ci/open",
    fetchJson,
    { refreshInterval: 60_000 },
  );

  if (!data) {
    return (
      <p className="text-sm text-zinc-500 dark:text-zinc-400">
        {error
          ? "Current failures on main couldn't be loaded."
          : "Loading current failures on main..."}
      </p>
    );
  }

  const { failures } = data;
  return (
    <section aria-labelledby="open-failures">
      <div className="flex flex-wrap items-baseline justify-between gap-x-4 gap-y-1">
        <h2 id="open-failures" className="text-lg font-semibold">
          {openFailuresTitle(failures.length)}
        </h2>
        {failures.length > 0 && (
          <Link
            href="/alerts"
            className="text-sm text-blue-600 hover:underline dark:text-blue-400"
          >
            View all in Alerts
          </Link>
        )}
      </div>
      {failures.length > 0 && (
        <ul className="mt-2 divide-y divide-zinc-200 dark:divide-zinc-800">
          {failures.slice(0, VISIBLE).map((failure) => (
            <li
              key={failure.alertId}
              className="flex flex-col gap-x-4 gap-y-0.5 py-2 text-sm sm:flex-row sm:items-baseline sm:justify-between"
            >
              <a
                href={failure.jobUrl}
                target="_blank"
                rel="noopener"
                className="min-w-0 font-medium hover:underline sm:truncate"
              >
                <JobName name={failure.jobName} />
              </a>
              <span className="shrink-0 text-zinc-500 tabular-nums dark:text-zinc-400">
                {failure.failureCount === 1
                  ? `failed once, ${formatRelativeTime(failure.lastFailedAt)}`
                  : `failed ${failure.failureCount} times, last ${formatRelativeTime(failure.lastFailedAt)}`}
              </span>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
