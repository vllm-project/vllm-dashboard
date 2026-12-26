import assert from "node:assert/strict";
import test from "node:test";
import { openFailuresTitle, toOpenFailure } from "./open-failures";

test("a database row becomes a JSON-safe failure", () => {
  assert.deepEqual(
    toOpenFailure({
      alert_id: 12,
      job_name: "GPU test",
      failure_count: "3",
      opened_at: new Date("2026-12-20T00:00:00Z"),
      last_failed_at: new Date("2026-12-26T00:00:00Z"),
      last_failure_job_url: "https://buildkite.com/vllm/ci/builds/1#a",
    }),
    {
      alertId: "12",
      jobName: "GPU test",
      failureCount: 3,
      openedAt: "2026-12-20T00:00:00.000Z",
      lastFailedAt: "2026-12-26T00:00:00.000Z",
      jobUrl: "https://buildkite.com/vllm/ci/builds/1#a",
    },
  );
});

test("the title agrees with the count", () => {
  assert.equal(openFailuresTitle(0), "No jobs are failing on main");
  assert.equal(openFailuresTitle(1), "1 job is failing on main");
  assert.equal(openFailuresTitle(10), "10 jobs are failing on main");
});
