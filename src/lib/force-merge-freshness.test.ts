import assert from "node:assert/strict";
import test from "node:test";
import { forceMergeFreshness } from "./force-merge-freshness";

const now = Date.parse("2026-12-26T12:00:00Z");

test("a recent refresh covers every window and bucket", () => {
  const fresh = forceMergeFreshness("2026-12-26T11:17:00Z", now);
  assert.equal(fresh.stale, false);
  assert.equal(fresh.covers(7), true);
  assert.equal(fresh.hasBucket("2026-12-26"), true);
});

test("a stalled ingest hides windows and buckets it did not reach", () => {
  const stalled = forceMergeFreshness("2026-12-20T15:17:25Z", now);
  assert.equal(stalled.stale, true);
  assert.equal(stalled.covers(7), false);
  assert.equal(stalled.covers(30), false);
  assert.equal(stalled.covers(90), true);
  assert.equal(stalled.hasBucket("2026-12-20"), true);
  assert.equal(stalled.hasBucket("2026-12-21"), false);
});

test("an unknown refresh time is not reported as stale", () => {
  assert.equal(forceMergeFreshness(null, now).stale, false);
});
