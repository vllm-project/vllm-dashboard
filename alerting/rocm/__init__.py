"""ROCm CI alerts: one Slack thread per problem in the ROCm channel.

Pure modules (no I/O; `tests/test_rocm_engine.py` enforces it): `config`,
`model`, `pools`, `logscan`, `render`, `engine`, and the rules: `rules`
(`RocmRules`), `signatures`, `facts`, `findings`, `context`, `failures`,
`infra`, `queues`, `threads`, plus `simulator` for tests and replays. I/O
lives in `sources` (Buildkite, ClickHouse), `store` (Postgres) and `handler`
(one evaluation). See `docs/rocm.md` and `docs/rocm-rules.md`.
"""
