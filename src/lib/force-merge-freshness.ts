const HOUR_MS = 3_600_000;
const DAY_MS = 24 * HOUR_MS;
/** The ingest runs hourly, so three missed runs mean it is failing. */
const STALE_AFTER_MS = 3 * HOUR_MS;
/** A rate missing more than this share of its window is not worth showing. */
const MAX_MISSING_SHARE = 0.1;

export interface ForceMergeFreshness {
  /** True when the hourly ingest has stopped updating the records. */
  stale: boolean;
  /** Whether enough of the last `days` days was ingested to show a rate. */
  covers: (days: number) => boolean;
  /** Whether a chart bucket (YYYY-MM-DD, UTC) starts within ingested data. */
  hasBucket: (bucket: string) => boolean;
}

export function forceMergeFreshness(
  refreshedAt: string | null | undefined,
  now: number,
): ForceMergeFreshness {
  const refreshed = refreshedAt ? Date.parse(refreshedAt) : Number.NaN;
  const missing = now - refreshed;
  if (!Number.isFinite(missing) || missing <= STALE_AFTER_MS) {
    return { stale: false, covers: () => true, hasBucket: () => true };
  }
  return {
    stale: true,
    covers: (days) => missing <= days * DAY_MS * MAX_MISSING_SHARE,
    hasBucket: (bucket) => Date.parse(`${bucket}T00:00:00Z`) <= refreshed,
  };
}
