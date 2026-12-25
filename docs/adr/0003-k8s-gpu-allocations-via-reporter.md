---
status: proposed
---

# Report Kubernetes GPU allocations from the cluster reporter and enrich step names on read

The Kubernetes GPU reporter (`gpu-reporter-k8s.py`) will collect per-GPU workload allocations (reserved quota and live VRAM per pod) using read-only pod list permissions in CI job namespaces and `hami-system`, and send them in the existing 30-second `/api/gpu/report` payload. The dashboard stores only the latest allocations per `(hostname, gpu_index)` in a dedicated current-state table rather than appending them to the 30-day `gpu_snapshots` history table, and enriches human Buildkite step names on read from `buildkite_agent_snapshots` (falling back to `pipeline #build` during the up-to-5-minute window before the next agent poll).

## Considered Options

- **Give cluster reporters a Buildkite API token or query Buildkite live on `/gpu` page loads**: Eliminates the 0–5 minute fallback for brand-new step names, but spreads Buildkite credentials onto cluster control planes or puts live Buildkite API latency and rate limits on public page traffic.
- **Embed per-job allocations on every `gpu_snapshots` row**: Gives 30-day history automatically, but inflates a high-frequency 30-second snapshot table across the entire fleet when v1 only needs current live placement.

## Consequences

- Control planes stay free of Buildkite credentials, and public `/gpu` views filter job metadata against an explicit allowlist of public pipelines so non-public or non-Buildkite workloads render as anonymized "Other workload" allocations without leaking pod names or URLs.
- Brand-new jobs show `pipeline #build` (already stamped in Kubernetes pod annotations) until the next `/api/cron/poll-metrics` tick fills in the step label; tightening that cron interval later requires no reporter change.
