---
status: accepted
---

# Risk-gated detection with strict enforcement and alert boundaries

Instead of judging every external pull request with a small model and sending every flag to `#ci-alert`, the watcher filters diffs through a deterministic Risk Gate (scanning first-time authors in full, scanning established contributors only on hard signatures or CI/execution-control paths, and leaving member branches to the Buildkite watcher) before enriching context and invoking Opus 5.5 (medium effort). Only `Confirmed Attack` verdicts trigger auto-closing, GitHub Actions cancellation, or `🚨` posts to `#ci-alert`, while `Needs Review` items and soft Buildkite anomalies route quietly with `⚠️` to a separate destination, and Buildkite builds are auto-cancelled only on hard evidence so honest contributor builds are not falsely killed.
