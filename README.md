# interlock-aws-example

Production-grade telecom ETL pipeline demonstrating [Interlock](https://github.com/dwsmith1983/interlock) pipeline orchestration on AWS. Generates synthetic CDR and SEQ data, processes it through a bronze/silver medallion architecture, and orchestrates the full pipeline with SLA monitoring.

**Interlock framework:** [github.com/dwsmith1983/interlock](https://github.com/dwsmith1983/interlock) | [Documentation](https://dwsmith1983.github.io/interlock)

## Architecture

```
EventBridge (rate 15m)
  |- CDR rule --> telecom-generator Lambda --> S3 raw cdr/
  |- SEQ rule --> telecom-generator Lambda --> S3 raw seq/
                                                  |
                                          EventBridge S3 PutObject
                                                  |
                                            Kinesis Stream
                                                  |
                                        bronze-consumer Lambda
                                          |- Write Delta Lake (bronze/)
                                          |- Update hourly-status sensor
                                          |- Update daily-status sensor
                                                  |
                                    Interlock Control Table (DynamoDB)
                                          |
                        DynamoDB Streams --> stream-router Lambda
                                          |
                    +---------------------+---------------------+
                    |                                           |
          hourly-status sensor                       daily-status sensor
          (complete = true)                     (all_hours_complete = true)
                    |                                           |
          Step Functions (per hour)                 Step Functions (per day)
          |- orchestrator: Glue agg-hour            |- orchestrator: Glue agg-day
          |- sla-monitor: deadline :30              |- sla-monitor: deadline 02:00
          |- Write silver/{stream}_agg_hour/        |- Write silver/{stream}_agg_day/
```

Two data streams flow through three layers:

| Layer | Description | Trigger |
|-------|-------------|---------|
| **Raw** | Gzipped JSONL from generator Lambda | EventBridge rate(15 min) |
| **Bronze** | Delta Lake with hashed phone numbers | Kinesis (S3 PutObject events) |
| **Silver** | Spark aggregations (hourly + daily) | Interlock sensor-driven |

### Interlock Orchestration

Three templates run once per feed (`tyo`, `sin`, `lon`, `nyc`, `lax`, each in its own zone), 15 pipelines.
`make render` writes them and the mapping file into `build/rendered/` from `pipelines/render.py`, with
every time from `pipelines/timing.py`; `make tf-check` loads them with interlock's own config checks.
Templates: `silver-cdr-hour-<feed>` and `silver-cdr-day-<feed>` (level high), `banking-close-<feed>` (critical).
`pipelines/scenario.py` decides which scenario each feed plays per run key and when its data lands. It does not
cover DST changes: for London, New York and Los Angeles it refuses the day of a clock change (23 or 25 hours) and
the day before it, whose plans reach into the change day. The next change is in March 2027.

Silver pipelines are fully event-driven — no cron schedules. The bronze consumer writes per-period sensor records to DynamoDB (one row per hour, one per day). When a sensor satisfies the trigger condition, the stream-router starts a Step Functions execution for that period.

### Per-Hour Execution Model

Each hour gets its own sensor record and SFN execution:

- Sensor key: `SENSOR#hourly-status#2026-03-04T10`
- Execution name encodes the hour: `silver-cdr-hour-2026-03-04T10-...`
- Glue receives `--par_day` and `--par_hour` arguments
- SLA deadline `:30` resolves to `T10:30:00Z` for hour 10

Daily pipelines accumulate completed hours in a StringSet. When all 24 arrive, `all_hours_complete=true` fires the daily SFN.

## Data Streams

- **CDR (Call Detail Records)** — probe-level pings from phone calls (~100M records/day default)
- **SEQ (Sequence/Probe)** — probe-level pings from internet browsing (~500M records/day default)

### Schemas

**CDR** — one row per ~10s probe ping during a phone call:
```json
{"phone_out": "2125551234", "phone_in": "3109876543", "cell_tower": "3f7a2b1c", "time": "2026-03-01T14:03:27Z"}
```

**SEQ** — one row per ~10s probe ping during internet browsing:
```json
{"phone_number": "4695551234", "cell_tower": "a8c2e4f1", "host_name": "www.youtube.com", "site_name": "YouTube", "time": "2026-03-01T14:07:12Z"}
```

### Session Model

Records are generated from temporally correlated **sessions**, not independent random samples:

- **CDR**: Each phone call is a session (exponential duration, mean ~2 min). A 2-minute call produces ~12 consecutive records with the same phone pair. 90% stationary (same tower), 10% mobile (tower handoffs via adjacency graph).
- **SEQ**: Each browsing session is 10-60 minutes with 3-15 site visits. Within a site visit, host_name is constant. Streaming sites (YouTube, Netflix) produce more pings.

Traffic follows a bimodal time-of-day distribution (peaks at 10 AM and 8 PM, trough at 3 AM). Generation is **deterministic and idempotent** — seeded by `sha256(stream + window_start)`.

## S3 Layout

```
s3://{bucket}/
  {stream}/par_day=YYYYMMDD/par_hour=HH/{stream}_{YYYYMMDD}_{HHMM}_{part}.jsonl.gz  (raw)
  bronze/{stream}/par_day=YYYYMMDD/par_hour=HH/*.parquet                              (Delta)
  silver/{stream}_agg_hour/par_day=YYYYMMDD/par_hour=HH/*.parquet                     (Delta)
  silver/{stream}_agg_day/par_day=YYYYMMDD/*.parquet                                  (Delta)
```

Each raw file contains up to 100K records (~1.5-3 MB gzipped). Bronze and silver layers use Delta Lake format.

## Reference Data

- **2000 cell towers** across 50 US metro areas (~40 per metro) with adjacency graph for mobility
- **500K phone numbers** (seeded, deterministic)
- **~500 websites** with Zipf popularity weights

## Deployment

### Prerequisites

- AWS CLI configured
- Terraform >= 1.5
- Python 3.12
- Docker (`make build-interlock` builds the Interlock Lambdas at `INTERLOCK_REF`; `make test`, `make lint` and `make tf-check` run in containers)

### Build and Deploy

```bash
# Initialize and deploy infrastructure (tf-apply runs build-all and
# check-configs first)
make tf-init
make tf-apply

# Restart EventBridge schedules (required after first deploy)
make restart-schedules
```

Or in one step after initial `tf-init`:

```bash
make deploy   # runs tf-apply + restart-schedules
```

`make deploy` and `make restart-schedules` use `AWS_REGION` (default `ap-southeast-1`, also read from the environment), which must match `aws_region` in `terraform.tfvars`, e.g. `make deploy AWS_REGION=us-east-1`.

### Manual Invocation

```bash
# Test CDR generation for a specific window
aws lambda invoke --function-name dev-telecom-generator \
  --payload '{"stream":"cdr","daily_target":1000000}' /dev/stdout

# Check output
aws s3 ls s3://{bucket}/cdr/ --recursive
```

### Verify

`make verify` reads the Interlock events table and compares each run key with the scenario plan in `pipelines/scenario.py`. It only reads, and runs in a container with the AWS CLI's current credentials, passed by variable name. The data bucket and the control table come from the `S3_BUCKET` and `INTERLOCK_CONTROL_TABLE` variables of the `{env}-cdr-rollup-hour` function; no other variable is kept or printed. The calls it makes are DynamoDB `Query`, S3 `GetObject` and `ListObjectsV2`, and Lambda `GetFunctionConfiguration`.

```bash
make verify                                # judge every key since the earliest event
make verify SINCE=2026-12-09T03:00:00Z     # after an upgrade: judge only keys from this time on
make verify ENVIRONMENT=dev AWS_REGION=ap-southeast-1
```

A run key is judged once its period (hour `H:00`, or local midnight for daily pipelines) began at or after `SINCE` and its cutoff, watch window and 15 more minutes have passed; until then it is pending. Each tracked event type must appear as often as the scenario expects, in any order. Defect events (`RETRY_EXHAUSTED`, `SFN_TIMEOUT` and the like) fail a key; `EVALUATION_RELEASED` is listed but does not. The first output line shows the `SINCE` in use, then a table of judged keys per pipeline type and scenario.

After the keys come five assertions, each printed as `ok <name>` or `FAILED <name>: expected ...; saw ...`:

- `no_config_invalid`: no `CONFIG_INVALID` event
- `problems_cleared`: no open problem on a judged key, except a never key's `SENSOR_DEADLINE_EXPIRED`, which must have its reminders stopped by 15 minutes after its stop time
- `reminders_bounded`: a never key past its stop time got 1 to 3 reminders for its deadline
- `reminders_stopped_once`: one `REMINDERS_STOPPED` per never key past its stop time

The two reminder lines also show how many never keys they judged.
- `no_unexpected_alarm`: every alarm change is to `OK`, except inside a check window that names the alarm, and the first heartbeat `ALARM` within 30 minutes of the earliest event read, which a first deploy raises before the watchdog's first run

Check windows are the time a changing check held the stack in an odd state. Each is an object in the data bucket: `harness/open.json` while the check runs, then `harness/windows/<start ms>-<check>.json`. A key whose active time (10 minutes before its first delivery, or for a daily CDR key its local midnight, up to its settle time, or for a never key 30 minutes past its reminders' stop time) overlaps a window naming its pipeline, plus 15 minutes after the window, is listed as `EXCLUDED` and not judged. A window that names no pipeline excludes no key.

`SINCE` defaults to the earliest event in the table, which is right for a fresh deploy. After upgrading a stack that already has events, pass the upgrade time, so dates judged by the older release are left out. If the first hour after a deploy mismatches on `SLA_WARNING`, run again with `SINCE` set to the next full hour.

The last line of the output is the result, with the exit code of `python -m harness.verify`:

- `RESULT: OK` (0): every judged key matched, and each of the hourly, daily and banking types has at least one judged key
- `RESULT: MISMATCH` (1): a key has missing, extra or defect events, or an assertion failed (this wins over `2`)
- `RESULT: NOT JUDGED` (2): a pipeline type has no judged key yet, or a check window is open (`a check window is open: <check> since <time>`)

A usage error (a bad or future `SINCE`, no `AWS_REGION`), a rollup function without the two variables, a window object that does not parse, or an AWS error also exits 2, with a one line message and no `RESULT` line. `make` shows the code as `Error 1` or `Error 2` but itself returns 2 for both, so read the `RESULT` line rather than the exit status of `make verify`.

An hourly key is judged about 3 hours after its hour begins. A daily key is judged only after the feed's next local midnight plus up to 32 hours, so plan on two days after a deploy before every type has a judged key.

### Read-only checks

`make check-<name>` runs one live check against the deployed stack, in a container with the same credentials, `ENVIRONMENT` and `SINCE` as `make verify`. Each prints what it did, what it expected and what it saw, then `OK <name>`, `FAILED <name>` or `NOT JUDGED <name>`. They make read calls only: CloudWatch `ListMetrics`, `DescribeAlarms`, `DescribeAlarmHistory` and `GetMetricStatistics`, EventBridge `ListRules`, IAM `ListRolePolicies`, `GetRolePolicy`, `ListAttachedRolePolicies`, `GetPolicy` and `GetPolicyVersion`, Lambda `GetFunctionConfiguration`, S3 `GetObject` and `ListObjectsV2`, and DynamoDB `Query`.

```bash
make check-readonly            # every read-only check in order, stopping at the first failure
make check-rule-dimensions
make check-config-index
make check-watchdog-policy
make check-alarm-history SINCE=2026-12-09T03:00:00Z
make check-read-capacity
make check-sns-topics
```

- `check-rule-dimensions`: each alert rule (`{env}-interlock-alert-events`, `-cw-alarm-alert` and `-sns-<level>`) has its alarm on `AWS/Events` `FailedInvocations`, with the dimensions CloudWatch lists for the rule's `TriggeredRules` metric (`EventBusName` and `RuleName` on Interlock's bus, `RuleName` alone on the default bus). CloudWatch lists a metric only once the rule has matched an event in the last two weeks. A rule with no metric yet is listed and not checked, and the output says how many rules matched; when none was, the check is `NOT JUDGED`.
- `check-config-index`: the `live` index of the control table (named by the rollup function, as for `make verify`) holds exactly the 15 rendered pipelines. `make verify` covers `CONFIG_INVALID` events.
- `check-watchdog-policy`: no `Allow` statement in the inline or attached policies of the `{env}-interlock-watchdog` role matches `dynamodb:Scan`, counting `dynamodb:*`, `*` and `NotAction`. It names the policy and statement that matched and never prints a whole policy.
- `check-alarm-history`: each state change since `SINCE` in the CloudWatch alarm history of the alarms named `{env}-interlock-` has exactly one `INFRA_ALARM` row, with the same alarm and state within a second of the change's time (the row carries the EventBridge time, which can be a second off). It lists changes with no row and changes with more than one. Changes from the last 15 minutes, which can still be on their way, and changes inside a check window that names the alarm are counted and not checked. On a quiet stack with a given `SINCE` and no alarm change since, it is `NOT JUDGED`, as expected.
- `check-read-capacity`: the last hour's `ConsumedReadCapacityUnits` of the control table and of its `live` index, shown for information. It always passes.
- `check-sns-topics`: each level of the mapping (`critical`, `high`) has its `{env}-interlock-sns-<level>` rule, the rule's `Invocations` since `SINCE` are at least the events table's rows at that level of the 16 types that page (Interlock's `alerting.md`, Paging by Criticality), and its `FailedInvocations` are 0. Each level has one topic, so one invocation is one publish. CloudWatch metrics trail the table by minutes, so rows from the last 15 minutes are not required, and more invocations than rows pass. A rule with no `Invocations` data fails when its level has rows older than 15 minutes, and is not judged when it has none.

`check-alarm-history` and `check-sns-topics` take `SINCE` as `make verify` does, defaulting to the earliest event; on an empty events table they are `NOT JUDGED`. Run `make check-readonly` before any check that changes the stack.

`python -m harness.check` exits 1 at the first check that failed, which stops the rest, or when a changing check could not put the stack back. Otherwise it exits 2 when a check was not judged (the later checks still run), for an unknown check, a check that changes the stack run without `CONFIRM=1` or while a check window is open, a usage error or an AWS error (shown as the call and the error code only), and 0 when every check passed.

### Checks that change the stack

Checks that change the stack put it in an odd state for a while to see Interlock handle it, then put it back. Each refuses to run without `CONFIRM=1`, which only their targets pass to the container. Run `make check-readonly` first.

```bash
make check-throttled-alerts CONFIRM=1
make check-watchdog-heartbeat CONFIRM=1
make check-event-sink-dlq CONFIRM=1
make check-restore CONFIRM=1   # only after a check was killed, see below
```

Before its first change, a check writes `harness/open.json` to the data bucket with a put that fails when the object exists. The object is the lock (a second check is refused, exit 2, with "a check window is open"). Only once it holds the lock does the check read the state it will change and write it into the object. If that read refuses (for example, the state already looks changed), the check deletes the object and stops, exit 2, with nothing changed; if that delete fails, it says the lock is still held, exit 1. However the check ends (it passes, fails, or is stopped with Ctrl-C or `docker stop`), it puts that state back, with Ctrl-C and SIGTERM ignored until that is done, writes `harness/windows/<start ms>-<check>.json` with its start and end, and then deletes `harness/open.json`. `make verify` and `check-alarm-history` read both as check windows. Ctrl-C exits 130 with "stopped; if a check window is still open, run make check-restore CONFIRM=1"; a check stopped inside its window first prints "stopped; <check> is put back and its window closed" once it has put the state back. If putting the state back fails, or the window cannot be closed after it, `harness/open.json` stays, the error is printed with "run make check-restore CONFIRM=1", and the exit code is 1.

Some stops skip the restore: a check killed outright (SIGKILL), a closed terminal (SIGHUP), a `docker stop` that runs past its 10 seconds and kills the container, or a laptop that sleeps and loses it. Each leaves `harness/open.json` behind with the stack still changed. `make check-restore CONFIRM=1` reads only that object, puts back what it recorded and closes the window. If the object holds no recorded state yet, the check stopped before any change, and it only deletes the object. With no `harness/open.json` it changes nothing.

- `check-throttled-alerts`: Interlock's `alerting.md`, Delivery retries, says an alert the dispatcher did not start for comes back on the alert queue after its 180 second visibility timeout, so throttling the dispatcher delays alerts and loses none. The check records the reserved concurrency of `{env}-interlock-alert-dispatcher` (a number, or none) and sets it to 0. Every 30 seconds, for up to 6 minutes, it reads the depth of `{env}-interlock-alerts` (visible and not visible). Once an alert is queued it keeps the dispatcher at 0 for 4 more minutes, long enough for a throttled receive to hand the alert back. It then puts the reserved concurrency back as it was (a delete when there was none). If the last two reads of the hold found the queue empty and the depth of `{env}-interlock-alert-dlq` has not grown, it fails with "the alert left the queue while the dispatcher was at 0". Otherwise it reads the queue every minute, for up to 15 minutes, until it reads empty twice in a row (the counts lag about a minute). It passes when the queue drains and the DLQ depth is the same as before the check. Otherwise it fails, saying the queue was not empty on two reads in a row within 15 minutes with the count at the last read, or giving the DLQ depth before and after. The output says whether the dispatcher's queue mapping took an alert while throttled (seen as not visible) or the alerts waited visible. When no alert arrives in 6 minutes it puts the concurrency back and is `NOT JUDGED`, with "no alert arrived in the window". The dispatcher stays at 0 for at most 10 minutes, about 4 throttled receives per alert, well under the queue's 10 receives before the DLQ. Its window names no pipeline, and names the `{env}-interlock-dlq-alert-depth` alarm. Run it on a quiet stack with working Slack: any alert that arrives is the test alert, and a Slack refusal or a DLQ that grows for any reason fails it. Alerts that arrive while it runs reach Slack late. It refuses before any change, exit 2, when the dispatcher's reserved concurrency is already 0 ("the alert dispatcher is already throttled; set its reserved concurrency back first") or when the alert queue is not empty ("<env>-interlock-alerts holds N alerts already; run the check on a quiet queue"), since alerts already retrying would muddle the result. It reads queue depths only: never a message, a message body or the dispatcher's variables.

- `check-watchdog-heartbeat`: Interlock's `terraform.md`, CloudWatch Alarms, says that with the `{env}-interlock-watchdog` rule disabled the `{env}-interlock-watchdog-heartbeat` alarm goes to `ALARM` after about `watchdog_heartbeat_minutes`, and up to about 10 minutes more; its `alerting.md`, CloudWatch Alarms, says each state change is written as an `INFRA_ALARM` row. The check records that the rule is enabled and disables it. Every minute it reads the alarm's state, for up to the alarm's evaluation periods times its period plus 20 minutes (35 minutes at the default 15). It then enables the rule again and waits up to 15 minutes for `OK`. Once the alarm is `OK`, it reads the alarm's history since the disable and the alarm's `INFRA_ALARM` rows, for up to 5 more minutes until they agree, which makes about 55 minutes at most with the defaults. It passes with one `ALARM` and one `OK` in the history and exactly one row for each change, within a second of it. It fails with "no ALARM within ..." when the alarm stays `OK` (the rule is enabled again first); with "no OK within 0:15:00 of the enable" and the hint that a `rate()` rule can stall after it is enabled (disable and enable it again); or listing the changes not recorded or recorded more than once, and the states when the history or the rows are not one `ALARM` and one `OK`. Slack delivery is not recorded, so once the alarm went to `ALARM` the output ends with "look for the INFRA_ALARM message in Slack". Its window names every pipeline, since no watchdog pass runs while the rule is off and its missed schedule, SLA, cutoff, stale run and post-run events land late, and names the heartbeat alarm. It refuses before any change, exit 2, when the rule is already disabled ("the <env>-interlock-watchdog rule is DISABLED, not ENABLED; enable it first") or the alarm is not `OK`. A check killed in its window leaves the rule disabled until `make check-restore CONFIRM=1` enables it. It needs an AWS session that lasts about an hour: the credentials are exported once when the container starts and do not refresh, so a session that expires during the check leaves the rule disabled until `make check-restore CONFIRM=1` runs with fresh credentials.

- `check-event-sink-dlq`: Interlock's `terraform.md`, Unwritten Events, says an event `{env}-interlock-event-sink` fails to write on every try lands on `{env}-interlock-event-sink-dlq`, the `{env}-interlock-dlq-event_sink-depth` alarm fires, and invoking the event-sink with the message's `requestPayload` writes it. The check records the event-sink's `EVENTS_TABLE`, and no other variable, then sets it to `<table>-harness-missing`, a table that does not exist, keeping the other variables as they are, and waits for the update to finish. Every minute, for up to 70 minutes, it reads the DLQ depth; once a message is there, it waits up to 15 minutes for the alarm to go to `ALARM`. It then puts `EVENTS_TABLE` back, receives every DLQ message and invokes the event-sink synchronously with the `requestPayload` of each message Lambda wrote for the event-sink with the condition `RetriesExhausted`, deleting a message only when its invoke returns no `FunctionError`. It passes when the alarm went to `ALARM`, every message was replayed and deleted, the DLQ reads empty twice a minute apart within 15 minutes, and the alarm is back to `OK` within 15 minutes, about two hours at most. It fails when the alarm never went to `ALARM` (after the restore and the replay), when an invoke returns a `FunctionError` or an error (the message stays, visible again after 300 seconds), when a message is from another function or condition (left on the queue and counted), or when the DLQ does not empty or the alarm does not clear. With no message in 70 minutes it puts the variable back and is `NOT JUDGED`, with "no event arrived in the window". Its window names every pipeline, the event-sink DLQ alarm and the `{env}-interlock-event_sink-errors` alarm, which fires too, since each failed write is a Lambda error. Both alarms reach Slack, and page the `critical` SNS topics when those are set. Every event in the window is written late, by the replay or by Lambda's own retries after the restore. It refuses before any change, exit 2, when the DLQ is not empty, the event-sink's `LastUpdateStatus` is not `Successful`, or its `EVENTS_TABLE` names no existing table. It reads a message body only to find the payload, and prints counts only: never a body, a payload or another variable. An AWS error raised after the change still puts `EVENTS_TABLE` back and closes the window, then exits 2. When the check is stopped or killed, or an AWS error ends the replay, the messages not yet replayed stay on the DLQ: replay them with the commands in Interlock's `terraform.md`, Unwritten Events. A check killed in its window also leaves `EVENTS_TABLE` broken until `make check-restore CONFIRM=1` puts it back: it writes the recorded table only over the check's own missing name, changes nothing when the recorded table is already there, and refuses any other value. It needs an AWS session that lasts about 2.5 hours: the credentials are exported once when the container starts and do not refresh, so a session that expires during the check leaves `EVENTS_TABLE` broken until `make check-restore CONFIRM=1` runs with fresh credentials.

Besides the reads of the read-only checks, these checks call Lambda `GetFunctionConcurrency`, plus `PutFunctionConcurrency` and `DeleteFunctionConcurrency` on the alert dispatcher only and `UpdateFunctionConfiguration` and `Invoke` on the event-sink only, EventBridge `DescribeRule`, plus `DisableRule` and `EnableRule` on the watchdog rule only, CloudWatch `DescribeAlarms` and `DescribeAlarmHistory`, DynamoDB `DescribeTable` and `Query` on the events table, SQS `GetQueueUrl` and `GetQueueAttributes`, plus `ReceiveMessage` and `DeleteMessage` on the event-sink DLQ only, and S3 `PutObject` and `DeleteObject` under `harness/`. `make check-restore` makes the writes of the restore for the check named in `harness/open.json`.

### Teardown

```bash
# Empty S3 bucket first (required for destroy)
aws s3 rm s3://{bucket} --recursive

make tf-destroy
```

## Cost Estimate

Costs depend heavily on data volume. Glue is the primary cost driver.

| Resource | What Drives Cost | Est. Monthly |
|----------|-----------------|-------------|
| **Glue** (4 jobs) | 50 runs/day × 2-5 G.1X workers | $50-300 |
| **Lambda** (7 functions) | Generator 3 GB × 60s, bronze 2 GB × 10s | $8-15 |
| **S3** | 7-day lifecycle, ~15 GB/day at full scale | $3-5 |
| **CloudWatch** | 7-day log retention, ~5 GB/month ingested | $2-3 |
| **DynamoDB** (4 tables) | On-demand, low volume | $1-2 |
| **Step Functions** | ~50 executions/day × 12 transitions | < $1 |
| **Kinesis** | On-demand, ~2K events/day | < $1 |
| **EventBridge** | ~3K events/day | < $1 |
| **Total** | | **$65-330** |

**Reducing costs:**
- Reduce `glue_hourly_workers` from 2 to 1
- Stop EventBridge schedules when not testing (`make restart-schedules` to resume)
- At minimum scale (~1M records/day), expect ~$30-50/month

## Project Structure

```
generator/
    handler.py              # Lambda entry point
bronze_consumer/
    handler.py              # Kinesis Lambda entry point
    sensor.py               # Hourly/daily sensor updates to Interlock control table
pipelines/
    timing.py               # SLA, cutoff, watch window and scenario times per pipeline type
    render.py               # Templates; renders the pipeline and mapping files (make render)
deploy/
    terraform/              # All infrastructure (108 resources)
```
