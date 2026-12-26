import assert from "node:assert/strict";
import test from "node:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import {
  findRecurringMainCiJobs,
  groupMainCiAlertsByFixPr,
  MainCIAlerts,
  MainCiAlertRow,
  nextSort,
  RECURRING_MIN_EPISODES,
  sortMainCiAlerts,
} from "./main-ci-alerts";
import type { MainCiJobAlert, MainCiJobAnalysis } from "../lib/alerts-main-ci";

function analysis(
  overrides: Partial<MainCiJobAnalysis> = {},
): MainCiJobAnalysis {
  return {
    analyzedFailureJobId: "job-2",
    classification: "infra",
    confidence: "high",
    summary: "The runner lost its GPU agent before tests started.",
    evidenceUrls: ["https://buildkite.com/vllm/ci/builds/101#job-2"],
    recommendedAction: "Re-run the job on a fresh agent.",
    suspectedFixPrs: [
      {
        number: 123,
        url: "https://github.com/vllm-project/vllm/pull/123",
        title: "Guard against agent loss",
      },
    ],
    modelVersion: "moonshotai/Kimi-K3",
    analyzedAt: "2026-08-29T09:05:00.000Z",
    stale: false,
    ...overrides,
  };
}

function alert(overrides: Partial<MainCiJobAlert> = {}): MainCiJobAlert {
  return {
    alertId: "1",
    jobKey: "step:gpu|name:GPU test",
    jobName: "GPU test",
    isOptional: false,
    status: "open",
    openedAt: "2026-08-29T08:00:00.000Z",
    firstFailure: {
      buildkiteJobId: "job-1",
      state: "failed",
      finishedAt: "2026-08-29T08:00:00.000Z",
      buildkiteBuildId: "build-100",
      buildNumber: 100,
      buildUrl: "https://buildkite.com/vllm/ci/builds/100",
      jobUrl: "https://example.test/job-1",
      commitSha: "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    },
    lastFailure: {
      buildkiteJobId: "job-2",
      state: "failed",
      finishedAt: "2026-08-29T09:00:00.000Z",
      buildkiteBuildId: "build-101",
      buildNumber: 101,
      buildUrl: "https://buildkite.com/vllm/ci/builds/101",
      jobUrl: "https://example.test/job-2",
      commitSha: "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
    },
    failureCount: 2,
    resolvedAt: null,
    resolution: null,
    resolutionKind: null,
    analysis: null,
    updates: [],
    ...overrides,
  };
}

test("empty lifecycle history renders an explicit empty state", () => {
  const markup = renderToStaticMarkup(
    createElement(MainCIAlerts, { alerts: [] }),
  );
  assert.match(markup, /No Main CI job alerts/);
});

test("status filter chips carry per-status counts and default to open", () => {
  const markup = renderToStaticMarkup(
    createElement(MainCIAlerts, {
      alerts: [
        alert(),
        alert({
          alertId: "2",
          status: "resolved",
          resolvedAt: "2026-08-29T09:30:00.000Z",
        }),
      ],
    }),
  );

  assert.match(markup, /Open<span[^>]*>1<\/span>/);
  assert.match(markup, /Resolved<span[^>]*>1<\/span>/);
  assert.match(markup, /All<span[^>]*>2<\/span>/);
  // The default Open filter hides the resolved row.
  assert.equal(markup.match(/GPU test/g)?.length, 1);
});

test("open alert renders first and latest exact failure evidence", () => {
  const markup = renderToStaticMarkup(
    createElement(MainCIAlerts, { alerts: [alert()] }),
  );

  // Open is the default state, so the row carries no status mark of its own.
  assert.doesNotMatch(markup, />Resolved<\/span>/);
  assert.match(markup, /2 failed runs/);
  assert.match(markup, /First failure/);
  assert.match(markup, /Latest failure/);
  assert.match(markup, /opened/);
  assert.match(markup, /https:\/\/buildkite\.com\/vllm\/ci\/builds\/101/);
});

test("analyzed alert renders classification and the analysis panel", () => {
  const markup = renderToStaticMarkup(
    createElement(MainCIAlerts, { alerts: [alert({ analysis: analysis() })] }),
  );

  assert.match(markup, /infra/);
  assert.doesNotMatch(markup, /high confidence|· high/);
  assert.match(markup, /The runner lost its GPU agent/);
  assert.match(markup, /Re-run the job on a fresh agent/);
  assert.match(markup, /PR #123 — Guard against agent loss/);
  assert.match(markup, /moonshotai\/Kimi-K3/);
  // The reason dropdown appears once analysis data exists.
  assert.match(markup, /<option value="unanalyzed"/);
});

test("stale analysis carries a visible warning", () => {
  const markup = renderToStaticMarkup(
    createElement(MainCIAlerts, {
      alerts: [
        alert({
          analysis: analysis({
            analyzedFailureJobId: "job-1",
            stale: true,
          }),
        }),
      ],
    }),
  );

  assert.match(markup, /Analysis stale — a newer failure was observed/);
  assert.match(markup, />stale</);
});

test("responder updates surface fix PRs and older failure revisions", () => {
  const markup = renderToStaticMarkup(
    createElement(MainCIAlerts, {
      alerts: [
        alert({
          updates: [
            {
              updateId: "7",
              failureJobId: "job-1",
              kind: "fix_opened",
              message: "Opened a narrow fix and started the exact rerun.",
              fixPrs: [
                {
                  number: 456,
                  url: "https://github.com/vllm-project/vllm/pull/456",
                  title: "Fix collective RPC teardown",
                },
              ],
              author: "Sherlock",
              createdAt: "2026-08-29T09:10:00.000Z",
              stale: true,
            },
          ],
        }),
      ],
    }),
  );

  // The row's Solution cell flags that the message is about an older
  // failure, credits its author, and keeps the PR link because the row is
  // not grouped under that PR.
  assert.match(markup, />Older<\/span>/);
  assert.match(markup, /Sherlock, <time/);
  assert.doesNotMatch(markup, /1 fix PR/);
  assert.match(markup, /Responder updates/);
  assert.match(markup, /Sherlock/);
  assert.match(markup, /Fix opened/);
  assert.match(markup, /Opened a narrow fix/);
  assert.match(markup, /Older failure/);
  assert.match(markup, /PR #456 — Fix collective RPC teardown/);
  assert.match(markup, /<span>Solution<\/span>/);
  assert.match(markup, /PR #456<\/a>/);
  assert.doesNotMatch(markup, /medium confidence|· medium/);
  assert.match(markup, /https:\/\/github\.com\/vllm-project\/vllm\/pull\/456/);
});

test("alerts sharing a current fix PR render in one labeled section", () => {
  const fixPr = {
    number: 456,
    url: "https://github.com/vllm-project/vllm/pull/456",
    title: "Fix collective RPC teardown",
  };
  const sharedUpdate = {
    updateId: "7",
    failureJobId: "job-2",
    kind: "fix_opened" as const,
    message: "Opened a narrow fix and started the exact rerun.",
    fixPrs: [fixPr],
    author: "Sherlock",
    createdAt: "2026-08-29T09:10:00.000Z",
    stale: false,
  };
  const alerts = [
    alert({ alertId: "1", jobName: "GPU shard 1", updates: [sharedUpdate] }),
    alert({ alertId: "2", jobName: "GPU shard 2", updates: [sharedUpdate] }),
    alert({ alertId: "3", jobName: "CPU tests" }),
  ];

  const groups = groupMainCiAlertsByFixPr(alerts);
  assert.deepEqual(
    groups.map((group) => ({
      key: group.key,
      alerts: group.alerts.map((item) => item.alertId),
    })),
    [
      { key: fixPr.url, alerts: ["1", "2"] },
      { key: "unlinked", alerts: ["3"] },
    ],
  );

  const markup = renderToStaticMarkup(createElement(MainCIAlerts, { alerts }));
  assert.match(markup, /Fix PR #456/);
  assert.match(markup, /Fix collective RPC teardown/);
  assert.match(markup, />Fix opened<\/span>/);
  assert.match(markup, />2 jobs</);
  assert.match(markup, /No fix PR linked yet/);
  assert.match(markup, />1 job</);
  // One column header serves every group.
  assert.equal(markup.match(/aria-label="Sort by job"/g)?.length, 1);
  // A grouped row does not repeat its own group's PR in the Solution cell.
  assert.equal(
    markup.match(/>PR #456<\/a>/g)?.length,
    undefined,
    "row cells should not repeat the group PR",
  );
});

test("stale fix links do not group a current failure under an older repair", () => {
  const stale = alert({
    updates: [
      {
        updateId: "8",
        failureJobId: "job-1",
        kind: "fix_opened",
        message: "This repair belongs to the previous failure revision.",
        fixPrs: [
          {
            number: 789,
            url: "https://github.com/vllm-project/vllm/pull/789",
            title: "Older repair",
          },
        ],
        author: "Sherlock",
        createdAt: "2026-08-29T08:30:00.000Z",
        stale: true,
      },
    ],
  });

  const groups = groupMainCiAlertsByFixPr([stale]);
  assert.equal(groups.length, 1);
  assert.equal(groups[0].key, "unlinked");
  assert.deepEqual(
    groups[0].alerts.map((item) => item.alertId),
    ["1"],
  );
});

test("unanalyzed alert renders a subtle placeholder and no reason dropdown", () => {
  const markup = renderToStaticMarkup(
    createElement(MainCIAlerts, { alerts: [alert()] }),
  );

  assert.match(markup, /No analysis yet\./);
  assert.doesNotMatch(markup, /<option value="unanalyzed"/);
});

test("resolved alert renders the exact pass that closed it", () => {
  const passed = {
    ...alert().lastFailure,
    buildkiteJobId: "job-3",
    state: "passed",
    finishedAt: "2026-08-29T09:30:00.000Z",
    buildkiteBuildId: "build-102",
    buildNumber: 102,
    buildUrl: "https://buildkite.com/vllm/ci/builds/102",
    jobUrl: "https://example.test/job-3",
    commitSha: "cccccccccccccccccccccccccccccccccccccccc",
  };
  // The list defaults to the Open filter, so render the row directly.
  const markup = renderToStaticMarkup(
    createElement(MainCiAlertRow, {
      alert: alert({
        status: "resolved",
        resolvedAt: passed.finishedAt,
        resolution: passed,
      }),
    }),
  );

  assert.match(markup, /Resolved<\/span>/);
  assert.match(markup, /Passed again/);
  assert.match(markup, /https:\/\/buildkite\.com\/vllm\/ci\/builds\/102/);
});

test("open rows offer a resolve button when a handler is provided", () => {
  const markup = renderToStaticMarkup(
    createElement(MainCIAlerts, {
      alerts: [alert()],
      onResolve: async () => {},
    }),
  );

  assert.match(markup, />Resolve</);
});

test("no resolve button without a handler or on resolved rows", () => {
  const withoutHandler = renderToStaticMarkup(
    createElement(MainCIAlerts, { alerts: [alert()] }),
  );
  assert.doesNotMatch(withoutHandler, />Resolve</);

  const resolved = renderToStaticMarkup(
    createElement(MainCiAlertRow, {
      alert: alert({
        status: "resolved",
        resolvedAt: "2026-08-29T09:30:00.000Z",
      }),
      onResolve: async () => {},
    }),
  );
  assert.doesNotMatch(resolved, />Resolve</);
});

test("manual resolution is labeled and does not claim a passing run", () => {
  const markup = renderToStaticMarkup(
    createElement(MainCiAlertRow, {
      alert: alert({
        status: "resolved",
        resolvedAt: "2026-08-29T09:30:00.000Z",
        resolution: alert().lastFailure,
        resolutionKind: "manual",
      }),
    }),
  );

  assert.match(markup, /Resolved manually/);
  assert.match(markup, /no passing run was observed/);
  assert.doesNotMatch(markup, /Passed again/);
});

test("hide options filter matching job names out of the list", () => {
  const alerts = [
    alert({ alertId: "1", jobName: "GPU test" }),
    alert({ alertId: "2", jobName: "AMD: MI300X Test" }),
    alert({ alertId: "3", jobName: "Lint (soft-fail)" }),
    // Optional is flagged server-side from the pipeline YAML; the job name
    // itself carries no "optional" marker.
    alert({
      alertId: "4",
      jobName: "(H200 MIG 35GB) Multimodal Models (Extended Generation 1)",
      isOptional: true,
    }),
  ];

  const visible = renderToStaticMarkup(createElement(MainCIAlerts, { alerts }));
  assert.match(visible, /AMD: MI300X Test/);
  assert.match(visible, /Lint \(soft-fail\)/);
  assert.match(visible, /Multimodal Models \(Extended Generation 1\)/);

  const hidden = renderToStaticMarkup(
    createElement(MainCIAlerts, {
      alerts,
      hideAmd: true,
      hideSoftFail: true,
      hideOptional: true,
    }),
  );
  assert.match(hidden, /GPU test/);
  assert.doesNotMatch(hidden, /AMD: MI300X Test/);
  assert.doesNotMatch(hidden, /Lint \(soft-fail\)/);
  assert.doesNotMatch(hidden, /Multimodal Models \(Extended Generation 1\)/);
});

test("column sort orders by job, failures, opened, and last failed in either direction", () => {
  const alerts = [
    alert({
      alertId: "1",
      jobName: "b test",
      failureCount: 3,
      openedAt: "2026-08-29T08:00:00.000Z",
      lastFailure: {
        ...alert().lastFailure,
        finishedAt: "2026-08-29T10:00:00.000Z",
      },
    }),
    alert({
      alertId: "2",
      jobName: "A test",
      failureCount: 9,
      openedAt: "2026-08-28T08:00:00.000Z",
      lastFailure: {
        ...alert().lastFailure,
        finishedAt: "2026-08-29T12:00:00.000Z",
      },
    }),
    alert({
      alertId: "3",
      jobName: "c test",
      failureCount: 1,
      openedAt: "2026-08-30T08:00:00.000Z",
      lastFailure: {
        ...alert().lastFailure,
        finishedAt: "2026-08-29T09:00:00.000Z",
      },
    }),
  ];
  const ids = (sorted: typeof alerts) => sorted.map((item) => item.alertId);

  // No sort keeps the incoming lifecycle order.
  assert.deepEqual(ids(sortMainCiAlerts(alerts, null)), ["1", "2", "3"]);
  // Names sort case-insensitively.
  assert.deepEqual(
    ids(sortMainCiAlerts(alerts, { key: "job", direction: "asc" })),
    ["2", "1", "3"],
  );
  assert.deepEqual(
    ids(sortMainCiAlerts(alerts, { key: "failures", direction: "desc" })),
    ["2", "1", "3"],
  );
  assert.deepEqual(
    ids(sortMainCiAlerts(alerts, { key: "opened", direction: "asc" })),
    ["2", "1", "3"],
  );
  assert.deepEqual(
    ids(sortMainCiAlerts(alerts, { key: "lastFailed", direction: "desc" })),
    ["2", "1", "3"],
  );
  assert.deepEqual(
    ids(sortMainCiAlerts(alerts, { key: "lastFailed", direction: "asc" })),
    ["3", "1", "2"],
  );
});

test("job sort ignores vendor shortcodes and orders shard numbers naturally", () => {
  const alerts = [
    alert({ alertId: "amd", jobName: ":amd: (MI300) Entrypoints 10" }),
    alert({ alertId: "nv2", jobName: ":nvidia: (B200) LM Eval 2" }),
    alert({ alertId: "nv10", jobName: ":nvidia: (B200) LM Eval 10" }),
    alert({ alertId: "cpu", jobName: "CPU Test" }),
  ];
  assert.deepEqual(
    sortMainCiAlerts(alerts, { key: "job", direction: "asc" }).map(
      (item) => item.alertId,
    ),
    ["nv2", "nv10", "amd", "cpu"],
  );
});

test("clicking a column opens it in its default direction, then flips it", () => {
  assert.deepEqual(nextSort(null, "job"), { key: "job", direction: "asc" });
  assert.deepEqual(nextSort(null, "failures"), {
    key: "failures",
    direction: "desc",
  });
  assert.deepEqual(
    nextSort({ key: "failures", direction: "desc" }, "failures"),
    { key: "failures", direction: "asc" },
  );
  // Switching columns resets to that column's default rather than carrying the direction over.
  assert.deepEqual(nextSort({ key: "failures", direction: "asc" }, "opened"), {
    key: "opened",
    direction: "desc",
  });
});

test("header cells are sort buttons", () => {
  const markup = renderToStaticMarkup(
    createElement(MainCIAlerts, { alerts: [alert()] }),
  );
  assert.match(markup, /aria-label="Sort by job"/);
  assert.match(markup, /aria-label="Sort by failures"/);
  assert.match(markup, /aria-label="Sort by opened"/);
  assert.match(markup, /aria-label="Sort by last failed"/);
});

const QUANT_KEY = "step:quant|name:(H200 MIG 35GB) Quantization";

/** A resolved episode of one job, failing from `from` to `to`. */
function episode(
  alertId: string,
  jobKey: string,
  from: string,
  to: string,
  failureCount: number,
  overrides: Partial<MainCiJobAlert> = {},
): MainCiJobAlert {
  const base = alert();
  return alert({
    alertId,
    jobKey,
    jobName: jobKey.split("|name:")[1],
    status: "resolved",
    openedAt: from,
    firstFailure: { ...base.firstFailure, finishedAt: from },
    lastFailure: { ...base.lastFailure, finishedAt: to },
    failureCount,
    resolvedAt: to,
    ...overrides,
  });
}

// Oct 15: the Quantization step crashed in three auto-resolved episodes.
const quantEpisodes = [
  episode(
    "q1",
    QUANT_KEY,
    "2026-10-15T04:39:00.000Z",
    "2026-10-15T06:33:00.000Z",
    3,
  ),
  episode(
    "q2",
    QUANT_KEY,
    "2026-10-15T07:45:00.000Z",
    "2026-10-15T19:39:00.000Z",
    6,
  ),
  episode(
    "q3",
    QUANT_KEY,
    "2026-10-15T21:43:00.000Z",
    "2026-10-15T22:47:00.000Z",
    3,
  ),
];

test("recurring jobs fold every episode of a job key into totals", () => {
  const once = episode(
    "o1",
    "step:once|name:One-off",
    "2026-10-15T10:00:00.000Z",
    "2026-10-15T10:00:00.000Z",
    1,
  );
  const twiceKey = "step:twice|name:Twice";
  const twice = [
    episode(
      "t1",
      twiceKey,
      "2026-10-15T01:00:00.000Z",
      "2026-10-15T01:00:00.000Z",
      1,
    ),
    episode(
      "t2",
      twiceKey,
      "2026-10-15T23:00:00.000Z",
      "2026-10-15T23:30:00.000Z",
      2,
      { status: "open", resolvedAt: null },
    ),
  ];

  assert.equal(RECURRING_MIN_EPISODES, 2);
  const jobs = findRecurringMainCiJobs([once, ...twice, ...quantEpisodes]);

  // A single episode is not recurring; more episodes rank first.
  assert.deepEqual(
    jobs.map((job) => job.jobKey),
    [QUANT_KEY, twiceKey],
  );
  const [quant, recent] = jobs;
  assert.deepEqual(
    quant.episodes.map((item) => item.alertId),
    ["q3", "q2", "q1"],
  );
  assert.equal(quant.totalFailures, 12);
  assert.equal(quant.firstFailedAt, "2026-10-15T04:39:00.000Z");
  assert.equal(quant.lastFailedAt, "2026-10-15T22:47:00.000Z");
  assert.equal(quant.hasOpenEpisode, false);
  assert.equal(recent.totalFailures, 3);
  assert.equal(recent.hasOpenEpisode, true);

  assert.equal(findRecurringMainCiJobs(quantEpisodes, 4).length, 0);
});

test("recurring view surfaces jobs whose every episode auto-resolved", () => {
  const alerts = [
    ...quantEpisodes,
    alert({ alertId: "open-1", jobName: "GPU test" }),
  ];

  // Under the default Open filter the resolved episodes stay hidden, but the
  // Recurring option advertises one recurring job.
  const open = renderToStaticMarkup(createElement(MainCIAlerts, { alerts }));
  assert.match(open, /Recurring<span[^>]*>1<\/span>/);
  assert.doesNotMatch(open, /Quantization/);

  const recurring = renderToStaticMarkup(
    createElement(MainCIAlerts, { alerts, initialStatus: "recurring" }),
  );
  assert.match(recurring, /Quantization/);
  assert.match(recurring, />3 episodes</);
  assert.match(recurring, /12 failed runs across 3 episodes/);
  assert.match(recurring, /Latest episode resolved/);
  assert.doesNotMatch(recurring, /GPU test/);
});

test("recurring view still applies the job-category hides", () => {
  const amdKey = "step:amd|name:AMD: MI300X Quantization";
  const alerts = [
    ...quantEpisodes,
    episode(
      "a1",
      amdKey,
      "2026-10-15T01:00:00.000Z",
      "2026-10-15T02:00:00.000Z",
      1,
    ),
    episode(
      "a2",
      amdKey,
      "2026-10-15T03:00:00.000Z",
      "2026-10-15T04:00:00.000Z",
      1,
    ),
  ];
  const markup = renderToStaticMarkup(
    createElement(MainCIAlerts, {
      alerts,
      hideAmd: true,
      initialStatus: "recurring",
    }),
  );
  assert.match(markup, /\(H200 MIG 35GB\) Quantization/);
  assert.doesNotMatch(markup, /MI300X/);
});

test("episode rows of a recurring job carry an episodes badge", () => {
  const markup = renderToStaticMarkup(
    createElement(MainCIAlerts, {
      alerts: [
        alert({ alertId: "1", jobKey: QUANT_KEY }),
        episode(
          "2",
          QUANT_KEY,
          "2026-08-28T08:00:00.000Z",
          "2026-08-28T09:00:00.000Z",
          4,
        ),
        alert({ alertId: "3", jobKey: "step:other|name:Other" }),
      ],
    }),
  );
  assert.equal(markup.match(/>2 episodes</g)?.length, 1);
});
