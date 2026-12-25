# Daily maintainer digests

The pilot roster is Robert Shaw, Matthew Bonanni, Nick Hill, Andreas Karatzas,
Michael Goin, Thien Tran, Juan Pérez de Algaba, Harry Mellor and Lucas Wilkinson.
Their maintainer files contain the verified Slack IDs and a 09:00 local schedule.
Kevin's existing digest remains configured. Empty queues do not send a message.

Each digest shows at most five issue/fix groups, ordered by priority and score,
with a link to My list. New items and reminders must be open, in scope, P0/P1,
primary assignments with high relevance for the current item and routing policy,
a current extraction prompt and scoring version. Closed items, declined items,
and issues with a merged fix are excluded. Only displayed assignments are marked
notified; overflow stays eligible for a later digest. Shadow previews do not mark
assignments notified. A live outbox row means queued for delivery, not delivered.

Immediate P0 DMs are disabled by default on the worker. Enabling them separately
requires `TRIAGE_IMMEDIATE_ENABLED=1`; ordinary daily delivery leaves that unset.

## Preparation and cutover

1. Apply migration `0051_triage_digest_owners.sql` through the migration runner
   before deploying the new worker or extractor. It lets the restricted extractor
   refresh existing owners without reading assignment/action tables.
2. Deploy the reviewed commit to both the worker and extractor. Verify successful
   ingestion (including the open/closed-state sweep), extraction, relevance and
   routing runs in `triage_runs`. Confirm the new incident policy has reassessed
   the intended recipients' candidates. An empty filtered preview can mean that
   relevance or incident assessment is still pending, not that the queue is empty.
3. Render and inspect previews using the canonical `maintainer_digest` formatter
   and the store's `require_current_relevance=True` queries. Keep the triage
   delivery mode in shadow throughout preparation. Do not promote old shadow rows:
   they contain historical state and may use the previous layout.
4. To enable future scheduled deliveries, set `TRIAGE_SLACK_ENABLED=1` in the worker
   environment and `control/triage.mode` to `live` in its checkpoint bucket.
   Verify the hourly digest timer. Do not enable a team-channel digest unless
   explicitly requested. A shadow preview already queued for a recipient's local
   day keeps the same-day idempotency key; normal live delivery starts the next day.
5. Verify delivered outbox rows have a Slack timestamp and that their payloads match
   the approved format. To stop delivery, set `control/triage.mode` back to `shadow`
   or remove `TRIAGE_SLACK_ENABLED=1`. Check for pending live rows before restarting.

## Delivery history

`alerting_notification_outbox` stores the full Slack payload, destination, stable
recipient/date delivery ID, delivery mode, status, attempt count, errors and Slack
message timestamp. `status='delivered'` plus `slack_ts` is delivery evidence;
`shadow`/`pending` is only a preview. No retention guarantee is implied by this table.

```sql
SELECT delivery_id, destination, delivery_mode, status, attempts,
       created_at, updated_at, slack_ts, last_error
FROM alerting_notification_outbox
WHERE alert_path = 'triage'
ORDER BY created_at DESC;
```

The manually sent November 23 pilot messages predate this scheduled flow. Their
exact payloads and Slack links are archived separately under Kevin's
`Documents/triage-digests/2026-11-23/` directory.

## Deployed worker

The `vllm-alerting-worker` stack is in `us-east-1`. The extractor runs separately
on `kevin-devbox`; renewing its Claude login does not renew the operator's AWS
session. Run AWS deployment commands from the authenticated operator machine.

The December 9 rollout installed only the triage package, preserving the other
alerting services. Its source is staged under
`/opt/alerting/triage-releases/<commit>/`; `current-commit` in that directory's
parent identifies the installed triage revision. The shared
`/opt/alerting/source` checkout can therefore have a different revision. Verify
the installed package from outside that checkout, so Python does not import the
checkout instead of the deployed package.

The Slack enable flag is stored in the worker's Secrets Manager JSON, so it
survives rerunning the installer. Immediate delivery stays explicitly disabled
with `TRIAGE_IMMEDIATE_ENABLED=0`. Read the S3 control and loaded worker settings
to determine the current mode; a successful rollout does not mean that a daily
message has already been delivered.
