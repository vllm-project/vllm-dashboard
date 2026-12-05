# Disaster recovery

The alerting worker is disposable. All durable state lives in Postgres (runs,
comparisons, analyses, scan cursors, outbox, execution records) and the S3
checkpoint bucket (analyzer memory, delivery modes), both outside the instance.

Before deploying or rebuilding the worker, its secret must contain the dedicated
Full CI settings `KIMI_FULL_CI_API_KEY`, `KIMI_FULL_CI_BASE_URL`, and
`KIMI_FULL_CI_MODEL`. Add these before merging or deploying code that requires
them; keep the shared `KIMI_API_KEY` for Main CI and rollback.

## In-place code updates (SSM)

The worker role includes `AmazonSSMManagedInstanceCore`, so the instance is
SSM-managed (the security group's 443 egress is all the agent needs; there is
still no SSH ingress). A merged code change deploys without replacing the
instance — pull the repo on the box and re-run `install.sh` via Run Command:

```bash
aws ssm send-command \
  --instance-ids <instance-id> \
  --document-name AWS-RunShellScript \
  --timeout-seconds 600 \
  --parameters '{"commands":[
    "cd /opt/alerting/source && git fetch origin main && git reset --hard origin/main",
    "/opt/alerting/source/deploy/aws/install.sh <checkpoint-bucket> <worker-secret-arn> <github-secret-arn> <kimi-effort> <kimi-main-ci-effort>"
  ]}'
```

Take the `install.sh` arguments from the live stack
(`aws cloudformation describe-stacks --stack-name <stack-name>` — the secret
ARNs and Kimi efforts are parameters, the bucket name is an output).
`install.sh` is idempotent for this purpose: it rebuilds the venv package,
reinstalls the same units and env file, and re-enables the timers. The workers
are timer-triggered oneshots, so the next tick picks up the new code; verify
with `systemctl list-timers 'alerting-*' --no-pager`.

Because SSM access is in the template, instance replacement and stack
recreation both keep this channel — it is not an out-of-band role edit that a
redeploy would silently drop.

## Instance replacement (crash, termination, rebuild)

Redeploy the stack with the same parameters; CloudFormation recreates the
instance and UserData reprovisions it from scratch:

```bash
aws cloudformation deploy \
  --stack-name <stack-name> \
  --template-file deploy/aws/alerting-worker.yaml \
  --parameter-overrides VpcId=... SubnetId=... WorkerSecretArn=... GitHubReadOnlySecretArn=... \
  --capabilities CAPABILITY_IAM
```

Note: a stack update whose only effect is a UserData change (including
parameter changes such as `KimiMainCIReasoningEffort`) merely stop/starts the
instance. cloud-init runs UserData once per instance, so provisioning does
**not** re-run and `/etc/alerting/worker.env` keeps its old values. To apply a
parameter or environment change you must replace the instance — e.g. redeploy
with an AMI/`InstanceType` change, or terminate the instance and redeploy so
CloudFormation recreates it.

The bucket, role, and secrets are reused (`DeletionPolicy: Retain`). After
boot:

- control service re-syncs delivery modes from S3 within one minute;
- timers are `Persistent=true`, so missed runs fire immediately;
- scans resume from their Postgres cursors; pending Slack notifications
  dispatch from the outbox; a command that was in flight replays
  idempotently once its 30-minute lease expires.

Nothing else to do. Expected recovery time: ~10 minutes.

## Stack recreation (delete + create)

A new stack creates a **new** checkpoint bucket (auto-generated name). The old
bucket is retained but the new instance role cannot read it. Effects:

- **Delivery modes** reset to `shadow` — deliberate, so a fresh deployment
  never posts to Slack unprompted. Re-apply after verifying:

  ```bash
  printf 'live\n' | aws s3 cp - "s3://<new-bucket>/control/fast_ci.mode" --only-show-errors
  printf 'live\n' | aws s3 cp - "s3://<new-bucket>/control/full_ci.mode" --only-show-errors
  ```

- **Analyzer memory** heals itself: stored checkpoint URIs point at the old
  bucket, the analyzer detects the unreadable reference, starts from empty
  memory once, and its first completed analysis uploads the new bucket's
  initial checkpoint. No database edits needed. The first report may classify
  ongoing failures as new for one comparison.

- **Heartbeat alarms** come back with the stack, but the SNS topic is new:
  pass `HeartbeatAlertEmail` again and click the confirmation link again, or
  the alarms have no subscriber.

## Verifying health after recovery

```bash
systemctl list-timers 'alerting-*' --no-pager
```

All timers (control, fast-ci, full-ci, retention, main-ci) should be active
with future trigger times. `install.sh` never enables
`alerting-h200-pauser.timer`; if the H200 quarantine path is in use, enable
it by hand (`systemctl enable --now alerting-h200-pauser.timer`), or its
heartbeat alarm stays in ALARM. Execution status is in Postgres:

```sql
SELECT command_type, status, last_error, updated_at
FROM alerting_automation_executions
ORDER BY updated_at DESC LIMIT 10;
```

The heartbeat alarms (`<stack-name>-heartbeat-*`) should read OK within about
25 minutes of the timers resuming (fast-ci is the slowest: 15-minute cadence
plus up to 10 minutes of run time). If the old stack's worker is still up
while the new one boots, its heartbeats hold the new stack's alarms at OK:
stop the old worker's timers before trusting them.
