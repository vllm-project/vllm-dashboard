import assert from "node:assert/strict";
import test from "node:test";
import { urlChoice, urlDate, urlPage, withUrlFilters } from "./url-filters";

test("changes keep the other parameters and null removes one", () => {
  assert.equal(
    withUrlFilters("a=1&b=2&keep=x", { a: "3", b: null }),
    "keep=x&a=3",
  );
});

test("a list repeats the parameter, so values may contain commas", () => {
  const search = withUrlFilters("job=old", { job: ["GPU, 2 cards", "Lint"] });
  assert.deepEqual(new URLSearchParams(search).getAll("job"), [
    "GPU, 2 cards",
    "Lint",
  ]);
  assert.equal(withUrlFilters("job=old", { job: [] }), "");
});

test("an empty string is kept: it means All on the Builds page", () => {
  assert.equal(withUrlFilters("", { branch: "" }), "branch=");
});

test("unknown values fall back to the default", () => {
  assert.equal(urlChoice("b", ["a", "b"], "a"), "b");
  assert.equal(urlChoice("zzz", ["a", "b"], "a"), "a");
  assert.equal(urlPage("4", 1), 4);
  for (const bad of [null, "", "-1", "1.5", "x"]) {
    assert.equal(urlPage(bad, 1), 1, String(bad));
  }
  assert.equal(urlDate("nonsense", "2026-12-01"), "2026-12-01");
  assert.equal(urlDate("2026-12-05", "2026-12-01"), "2026-12-05");
  assert.equal(urlDate("", "2026-12-01"), "");
});
