import assert from "node:assert/strict";
import test from "node:test";

import {
  aggregateJobsByGroup,
  foldRuntimeShards,
  getTestGroup,
  groupParametrizedTests,
  matchesTestQuery,
  stripParametrizedSuffix,
  summarizeGroupJobs,
  type ParametrizedTestRecord,
} from "./test-groups";
import {
  buildOptionalJobMatcher,
  buildSoftFailJobMatcher,
  buildTestAreaMapping,
  discoverGroupYamlPaths,
  ensureTestAreaMapping,
  isOptionalJob,
  isSoftFailJob,
  parseBuildkiteYaml,
  parseTestStep,
} from "./test-areas";

const mapping = buildTestAreaMapping([
  {
    group: "Models - Language",
    steps: [
      {
        label:
          ":nvidia: (H200) Language Models (Extended Pooling) Shard %N",
      },
    ],
  },
  {
    group: "Model Runner V2",
    steps: [
      {
        label: ":nvidia: (H200 MIG 35GB) Model Runner V2 Spec Decode %N",
      },
    ],
  },
]);

test("groups device-first labels without a device count", () => {
  assert.equal(
    getTestGroup(
      ":nvidia: (H200) Language Models (Extended Pooling) Shard 3",
      mapping,
    ),
    "Models - Language",
  );
});

test("keeps historical seed labels after a remote mapping refresh", () => {
  assert.equal(
    getTestGroup("Language Models Test (Extended Pooling)", mapping),
    "Models - Language",
  );
});

test("groups explicit and legacy AMD mirror labels", () => {
  assert.equal(
    getTestGroup(
      ":amd: (MI300) Language Models (Extended Pooling) Shard 3",
      mapping,
    ),
    "Hardware-AMD Tests",
  );
  assert.equal(
    getTestGroup(
      "AMD: Language Models Test (Extended Pooling) 3",
      mapping,
    ),
    "Hardware-AMD Tests",
  );
});

test("groups a test area that exists only in a branch commit", () => {
  assert.equal(
    getTestGroup(
      ":nvidia: (H200 MIG 35GB) Model Runner V2 Spec Decode 4",
      mapping,
    ),
    "Model Runner V2",
  );
});

test("optional matcher flags optional steps, their shards, and AMD mirrors", () => {
  const matcher = buildOptionalJobMatcher([
    {
      group: "Models - Multimodal",
      steps: [
        {
          label:
            ":nvidia: (H200 MIG 35GB) Multimodal Models (Extended Generation 1)",
          optional: true,
          amdMirrorLabel:
            ":amd: (MI300) Multimodal Models (Extended Generation 1)",
        },
        {
          label: ":nvidia: (H200 MIG 35GB) Multimodal Models (Extended Generation 2) Shard %N",
          optional: true,
        },
        {
          label: ":nvidia: (H200 MIG 18GB) Multimodal Models (Standard) 1: qwen2",
        },
      ],
    },
  ]);

  // Exact optional label.
  assert.equal(
    isOptionalJob(
      ":nvidia: (H200 MIG 35GB) Multimodal Models (Extended Generation 1)",
      matcher,
    ),
    true,
  );
  // AMD mirror of an optional step.
  assert.equal(
    isOptionalJob(
      ":amd: (MI300) Multimodal Models (Extended Generation 1)",
      matcher,
    ),
    true,
  );
  // Rendered shard of an optional %N label.
  assert.equal(
    isOptionalJob(
      ":nvidia: (H200 MIG 35GB) Multimodal Models (Extended Generation 2) Shard 2",
      matcher,
    ),
    true,
  );
  // Non-optional step in the same area.
  assert.equal(
    isOptionalJob(
      ":nvidia: (H200 MIG 18GB) Multimodal Models (Standard) 1: qwen2",
      matcher,
    ),
    false,
  );
  // A %N pattern must not match a different trailing number shape.
  assert.equal(
    isOptionalJob(
      ":nvidia: (H200 MIG 35GB) Multimodal Models (Extended Generation 2) Shard 2 extra",
      matcher,
    ),
    false,
  );
});

test("parses soft_fail as true or a non-empty exit status list", () => {
  assert.equal(parseTestStep({ label: "a", soft_fail: true })?.softFail, true);
  assert.equal(
    parseTestStep({ label: "a", soft_fail: [{ exit_status: 1 }] })?.softFail,
    true,
  );
  assert.equal(parseTestStep({ label: "a", soft_fail: false })?.softFail, undefined);
  assert.equal(parseTestStep({ label: "a", soft_fail: [] })?.softFail, undefined);
  assert.deepEqual(
    parseTestStep({
      label: "a",
      mirror: { amd: { label: ":amd: a", soft_fail: true } },
    }),
    { label: "a", amdMirrorLabel: ":amd: a", amdMirrorSoftFail: true },
  );
});

test("soft-fail matcher flags soft_fail steps and shards, not plain AMD mirrors", () => {
  const matcher = buildSoftFailJobMatcher([
    {
      group: "Dependencies",
      steps: [
        {
          label: "Ray Dependency Compatibility Check",
          softFail: true,
          amdMirrorLabel: ":amd: Ray Dependency Compatibility Check",
        },
        { label: "Plugin Tests Shard %N", softFail: true },
        {
          label: "Kernels",
          amdMirrorLabel: ":amd: Kernels",
          amdMirrorSoftFail: true,
        },
        { label: "Optional Only", optional: true },
      ],
    },
  ]);

  assert.equal(isSoftFailJob("Ray Dependency Compatibility Check", matcher), true);
  assert.equal(isSoftFailJob("Plugin Tests Shard 3", matcher), true);
  // The mirror only counts when it sets soft_fail itself.
  assert.equal(isSoftFailJob(":amd: Ray Dependency Compatibility Check", matcher), false);
  assert.equal(isSoftFailJob(":amd: Kernels", matcher), true);
  assert.equal(isSoftFailJob("Kernels", matcher), false);
  assert.equal(isSoftFailJob("Optional Only", matcher), false);
});

test("discovers group YAML recursively from every configured job directory", () => {
  assert.deepEqual(
    discoverGroupYamlPaths(
      [
        { path: ".buildkite/test_areas/engine.yaml", type: "blob" },
        {
          path: ".buildkite/hardware_tests/intel_xpu_ci/test-intel.yaml",
          type: "blob",
        },
        { path: ".buildkite/image_build/image_build.yaml", type: "blob" },
        { path: ".buildkite/lm-eval-harness/model.yaml", type: "blob" },
        { path: ".buildkite/test_areas/archive", type: "tree" },
      ],
      [
        {
          job_dirs: [
            ".buildkite/image_build",
            ".buildkite/test_areas",
            ".buildkite/hardware_tests",
          ],
        },
      ],
    ),
    [
      ".buildkite/hardware_tests/intel_xpu_ci/test-intel.yaml",
      ".buildkite/image_build/image_build.yaml",
      ".buildkite/test_areas/engine.yaml",
    ],
  );
});

function makeTest(overrides: Partial<ParametrizedTestRecord>): ParametrizedTestRecord {
  return {
    id: Math.random().toString(36).slice(2),
    name: "test_example",
    scope: null,
    file_name: "tests/test_example.py",
    location: "tests/test_example.py:1",
    labels: [],
    reliability: 1,
    duration_sum: 10,
    executions_count: 10,
    executions_count_by_result: { passed: 10, failed: 0 },
    ...overrides,
  };
}

test("strips the parametrized suffix from pytest names", () => {
  assert.equal(
    stripParametrizedSuffix("test_oai_triton_moe[256-8-1-float8]"),
    "test_oai_triton_moe",
  );
  assert.equal(stripParametrizedSuffix("test_plain"), "test_plain");
  assert.equal(stripParametrizedSuffix("test_bracket[unclosed"), "test_bracket[unclosed");
  assert.equal(stripParametrizedSuffix("test_trailing[param] "), "test_trailing");
});

test("groups variants of one parametrized test", () => {
  const variants = [
    makeTest({
      name: "test_oai_triton_moe[256-8]",
      reliability: 0.9,
      duration_sum: 100,
      executions_count: 20,
      executions_count_by_result: { passed: 18, failed: 2 },
      labels: ["flaky"],
    }),
    makeTest({
      name: "test_oai_triton_moe[128-4]",
      reliability: 0.5,
      duration_sum: 50,
      executions_count: 10,
      executions_count_by_result: { passed: 5, failed: 5 },
    }),
    makeTest({ name: "test_unrelated" }),
  ];

  const groups = groupParametrizedTests(variants);
  assert.equal(groups.length, 2);

  const group = groups[0];
  assert.equal(group.name, "test_oai_triton_moe");
  assert.equal(group.parametrized, true);
  assert.equal(group.tests.length, 2);
  assert.equal(group.reliability, 0.5); // worst variant wins
  assert.equal(group.executionsCount, 30);
  assert.equal(group.failedCount, 7);
  assert.equal(group.durationAvg, 150 / 30); // weighted by executions
  assert.deepEqual(group.labels, ["flaky"]);

  const single = groups[1];
  assert.equal(single.parametrized, false);
  assert.equal(single.tests.length, 1);
});

test("does not merge tests from different files or scopes", () => {
  const groups = groupParametrizedTests([
    makeTest({ name: "test_x[1]", file_name: "tests/a.py", location: "tests/a.py:1" }),
    makeTest({ name: "test_x[2]", file_name: "tests/b.py", location: "tests/b.py:1" }),
    makeTest({ name: "test_x[3]", file_name: "tests/a.py", location: "tests/a.py:1", scope: "TestOther" }),
  ]);
  assert.equal(groups.length, 3);
  assert.ok(groups.every((group) => !group.parametrized));
});

test("a single bracketed name is not treated as parametrized", () => {
  const groups = groupParametrizedTests([makeTest({ name: "test_lonely[1]" })]);
  assert.equal(groups.length, 1);
  assert.equal(groups[0].parametrized, false);
});

test("null reliabilities only win when every variant is null", () => {
  const groups = groupParametrizedTests([
    makeTest({ name: "test_x[1]", reliability: null }),
    makeTest({ name: "test_x[2]", reliability: 0.8 }),
  ]);
  assert.equal(groups[0].reliability, 0.8);

  const allNull = groupParametrizedTests([
    makeTest({ name: "test_y[1]", reliability: null }),
    makeTest({ name: "test_y[2]", reliability: null }),
  ]);
  assert.equal(allNull[0].reliability, null);
});

test("matchesTestQuery matches name, scope, file, location and labels", () => {
  const test_ = makeTest({
    name: "test_oai_triton_moe[256-8]",
    scope: "tests/kernels",
    labels: ["flaky"],
  });
  assert.equal(matchesTestQuery(test_, "triton_moe"), true);
  assert.equal(matchesTestQuery(test_, "KERNELS"), true);
  assert.equal(matchesTestQuery(test_, "test_example.py"), true);
  assert.equal(matchesTestQuery(test_, "flaky"), true);
  assert.equal(matchesTestQuery(test_, ""), true);
  assert.equal(matchesTestQuery(test_, "unrelated"), false);
});

test("summarizeGroupJobs derives group state from the given jobs", () => {
  const failing = summarizeGroupJobs("Models", [
    { name: "a", state: "passed" },
    { name: "b", state: "failed" },
    { name: "c", state: "running" },
    { name: "d", state: "waiting" },
  ]);
  assert.equal(failing.state, "failed");
  assert.deepEqual(
    [failing.passed, failing.failed, failing.running, failing.blocked, failing.total],
    [1, 1, 1, 1, 4],
  );

  // Dropping the failed job (e.g. a hidden soft-fail job) changes the state.
  assert.equal(
    summarizeGroupJobs("Models", [
      { name: "a", state: "passed" },
      { name: "c", state: "running" },
    ]).state,
    "running",
  );
  assert.equal(
    summarizeGroupJobs("Models", [{ name: "a", state: "passed" }]).state,
    "passed",
  );
  assert.equal(
    summarizeGroupJobs("Models", [{ name: "d", state: "blocked" }]).state,
    "blocked",
  );
});

test("parseBuildkiteYaml keeps the last value of a duplicated key like PyYAML", () => {
  const parsed = parseBuildkiteYaml(
    "group: Attention\nsteps:\n- label: A\n  commands:\n  - first\n  commands:\n  - second\n",
  ) as { steps: { commands: string[] }[] };
  assert.deepEqual(parsed.steps[0].commands, ["second"]);
});

test("foldRuntimeShards rolls a step's shards into one job", () => {
  const folded = foldRuntimeShards([
    { name: "Basic Correctness", state: "passed" },
    { name: "Quantization Shard 2/3", state: "failed", web_url: "u2" },
    { name: "Quantization Shard 1/3", state: "passed", web_url: "u1" },
    { name: "Quantization Shard 3/3", state: "running", web_url: "u3" },
    { name: "Language Models Test 3", state: "passed" },
  ]);
  assert.deepEqual(folded, [
    { name: "Basic Correctness", state: "passed" },
    {
      name: "Quantization",
      state: "failed",
      web_url: "u2",
      shards: [
        { index: 1, total: 3, state: "passed", web_url: "u1" },
        { index: 2, total: 3, state: "failed", web_url: "u2" },
        { index: 3, total: 3, state: "running", web_url: "u3" },
      ],
    },
    { name: "Language Models Test 3", state: "passed" },
  ]);
});

test("foldRuntimeShards: running beats passed, all-passed passes", () => {
  const stepOf = (jobs: { name: string; state: string; web_url: string }[]) => {
    const [{ name, state, web_url }] = foldRuntimeShards(jobs);
    return { name, state, web_url };
  };
  assert.deepEqual(
    stepOf([
      { name: "Q shard 1/2", state: "passed", web_url: "u1" },
      { name: "Q shard 2/2", state: "scheduled", web_url: "u2" },
    ]),
    { name: "Q", state: "scheduled", web_url: "u1" },
  );
  assert.deepEqual(
    stepOf([
      { name: "Q Shard 2/2", state: "passed", web_url: "u2" },
      { name: "Q Shard 1/2", state: "passed", web_url: "u1" },
    ]),
    { name: "Q", state: "passed", web_url: "u1" },
  );
});

test("aggregateJobsByGroup keeps sharded steps in their group", () => {
  const mapping = buildTestAreaMapping([
    { group: "Quantization", steps: [{ label: "Quantization Test" }] },
  ]);
  const [group] = aggregateJobsByGroup(
    [
      { name: "Quantization Test Shard 1/2", state: "passed" },
      { name: "Quantization Test Shard 2/2", state: "failed" },
    ],
    mapping,
  );
  assert.equal(group.group, "Quantization");
  assert.equal(group.total, 1);
  assert.equal(group.state, "failed");
  assert.deepEqual(group.jobs.map((job) => job.name), ["Quantization Test"]);
});

test("keeps unknown failed shards visible while excluding infrastructure", () => {
  const groups = aggregateJobsByGroup([
    { name: "New test Shard 1/2", state: "passed" },
    { name: "New test Shard 2/2", state: "failed", web_url: "https://example.com/job" },
    { name: ":docker: images", state: "passed" },
    { name: "bootstrap", state: "passed" },
  ], mapping);
  assert.equal(groups.length, 1);
  assert.equal(groups[0].group, "Uncategorized");
  assert.equal(groups[0].failed, 1);
  assert.equal(groups[0].total, 1);
});

test("uses the bundled roster when GitHub is unavailable on cold start", async (t) => {
  t.mock.method(globalThis, "fetch", async () => new Response(null, { status: 503 }));
  t.mock.method(console, "error", () => {});
  const fallback = await ensureTestAreaMapping();
  const [group] = aggregateJobsByGroup([{
    name: ":nvidia: (B200) Distributed Preload with Mooncake Store Shard 1/2",
    state: "failed",
  }], fallback);
  assert.equal(group.group, "Distributed");
  assert.equal(group.failed, 1);
});
