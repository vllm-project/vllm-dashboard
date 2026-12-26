import { NextResponse } from "next/server";
import { getOrLoadCached } from "@/lib/api-cache";
import { cachedJson } from "@/lib/api-response";
import { getDb } from "@/lib/db";
import { toOpenFailure, type OpenFailureRow } from "@/lib/open-failures";

export const dynamic = "force-dynamic";

const TTL = 60_000;
const CDN_CACHE = { maxAge: 60, staleWhileRevalidate: 60 };

/** Open Main CI failures, newest first, without the analysis the Alerts page needs. */
export async function GET() {
  try {
    const { data } = await getOrLoadCached("main-ci:open-failures", TTL, async () => {
      const db = getDb();
      const rows = await db<OpenFailureRow[]>`
        SELECT alert_id, job_name, failure_count, opened_at, last_failed_at,
               last_failure_job_url
        FROM alerting_main_ci_job_alerts
        WHERE status = 'open'
        ORDER BY opened_at DESC, alert_id DESC
      `;
      return { failures: rows.map(toOpenFailure) };
    });
    return cachedJson(data, CDN_CACHE);
  } catch (error) {
    console.error("Failed to load open Main CI failures:", error);
    return NextResponse.json(
      { error: "Open Main CI failures could not be loaded." },
      { status: 500, headers: { "Cache-Control": "no-store" } },
    );
  }
}
