/** One open Main CI alert, trimmed to what the Builds page lists. */
export interface OpenFailure {
  alertId: string;
  jobName: string;
  failureCount: number;
  openedAt: string;
  lastFailedAt: string;
  jobUrl: string;
}

export interface OpenFailureRow {
  alert_id: string | number;
  job_name: string;
  failure_count: string | number;
  opened_at: Date;
  last_failed_at: Date;
  last_failure_job_url: string;
}

export function toOpenFailure(row: OpenFailureRow): OpenFailure {
  return {
    alertId: String(row.alert_id),
    jobName: row.job_name,
    failureCount: Number(row.failure_count),
    openedAt: row.opened_at.toISOString(),
    lastFailedAt: row.last_failed_at.toISOString(),
    jobUrl: row.last_failure_job_url,
  };
}

export function openFailuresTitle(count: number): string {
  if (count === 0) return "No jobs are failing on main";
  return count === 1 ? "1 job is failing on main" : `${count} jobs are failing on main`;
}
