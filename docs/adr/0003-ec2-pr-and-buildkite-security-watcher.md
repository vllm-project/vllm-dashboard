---
status: accepted
---

# Run PR and Buildkite security enforcement on the alerting worker

Pull request and Buildkite security watching runs inside `vllm-dashboard/alerting/` on the EC2 alerting worker using a dedicated Anthropic API key (Opus 5.5, medium effort), Postgres state, S3 delivery modes, and the transactional Slack outbox, rather than on a developer laptop with CLI OAuth or inside GitHub Actions. Team-facing enforcement and `#ci-alert` reporting must run continuously across multiple repositories and Buildkite pipelines without depending on a personal session; each watched repository carries an explicit enforcement capability (`enforce` vs. `alert_only`) so read-only repositories still alert immediately until an organization GitHub App is installed.
