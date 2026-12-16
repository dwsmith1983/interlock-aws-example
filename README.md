# interlock-aws-example

A demo stack for [Interlock](https://github.com/dwsmith1983/interlock) on AWS. A generator writes small JSON files for five feeds on a fixed scenario plan, a consumer turns each file into an Interlock sensor row, and Interlock runs Lambda rollups, watches their SLAs and sends alerts. `make verify` then compares what Interlock recorded with the plan.

**Interlock framework:** [github.com/dwsmith1983/interlock](https://github.com/dwsmith1983/interlock) | [Documentation](https://dwsmith1983.github.io/interlock)

## Architecture

```
EventBridge cron(0/5 * * * ? *)
  -> {env}-feed-generator Lambda -- conditional put --> S3 raw/cdr/, raw/partner/, raw/banking/
                                                              |
                                                   S3 event notification
                                                              |
                                          SQS {env}-landing (DLQ {env}-landing-dlq)
                                                              |
                                                {env}-bronze-consumer Lambda
                                                              |
                          sensor rows: hourly-status, partner-file, cob_status, consumer_lag
                                                              |
                                          Interlock control table (DynamoDB)
                                                              |
                                  DynamoDB stream -> stream-router -> Step Functions
                                                              |
                                   orchestrator invokes the run key's rollup Lambda
                                        |                                   |
                 {env}-cdr-rollup-hour, {env}-cdr-rollup-day        {env}-banking-rollup
                             -> S3 silver/                              -> S3 gold/

Interlock event bus: JOB_COMPLETED of silver-cdr-hour-<feed>
  -> {env}-daily-sensor Lambda -> daily-status row (all_hours_complete)

EventBridge rate(1 hour) and rate(5 minutes)
  -> {env}-run-calendar Lambda -> RUN# rows and STOP_REMINDERS rows

Interlock watchdog, sla-monitor, event-sink and alert-dispatcher
  -> events table, Slack, SNS topics {env}-interlock-alerts-critical and -high
```

| Layer | What it holds | Written by |
|-------|---------------|------------|
| **Raw** (`raw/`) | One small JSON file per planned delivery | `{env}-feed-generator`, every 5 minutes |
| **Silver** (`silver/`) | One JSON rollup per hourly or daily CDR run key | `{env}-cdr-rollup-hour` and `{env}-cdr-rollup-day`, run by Interlock |
| **Gold** (`gold/`) | One JSON rollup per banking close | `{env}-banking-rollup`, run by Interlock |

The bronze consumer keeps its name from an earlier version: it writes sensor rows only, no data layer.

### Interlock Orchestration

Three templates run once per feed (`tyo`, `sin`, `lon`, `nyc`, `lax`, each in its own zone), 15 pipelines.
`make render` writes them and the mapping file into `build/rendered/` from `pipelines/render.py`, with
every time from `pipelines/timing.py`; `make tf-check` loads them with interlock's own config checks.
Templates: `silver-cdr-hour-<feed>` and `silver-cdr-day-<feed>` (level high), `banking-close-<feed>` (critical).
`pipelines/scenario.py` decides which scenario each feed plays per run key and when its data lands. It does not
cover DST changes: for London, New York and Los Angeles it refuses the day of a clock change (23 or 25 hours) and
the day before it, whose plans reach into the change day. The next change is in March 2027.

A pipeline runs when its trigger sensor row passes; no pipeline has a cron schedule. The bronze consumer writes one row per period from the landing files, and the daily sensor writes `daily-status` from the hourly rollups. The run calendar writes the `RUN#` rows that give each run key its SLA alerts and its cutoff, and a `STOP_REMINDERS` row for each never key once two reminders have gone out.

Times are wall clock in the feed's zone, from the start of the run key's period (`H` is the run hour, `D+1` the day after the run date):

| Pipeline | Trigger | Other rule | Job | SLA warning, breach | Cutoff | Watch window |
|----------|---------|------------|-----|---------------------|--------|--------------|
| `silver-cdr-hour-<feed>` | `hourly-status` `complete` = true | none | `{env}-cdr-rollup-hour` | H+1:20, H+1:30 | H+1:50 | 1h |
| `silver-cdr-day-<feed>` | `daily-status` `all_hours_complete` = true | `partner-file` exists | `{env}-cdr-rollup-day` | D+1 01:30, 02:00 | D+1 03:00 | 4h |
| `banking-close-<feed>` | `cob_status` `complete` = true | `consumer_lag` `lag_seconds` <= 600 | `{env}-banking-rollup` | 17:45, 18:00 | 19:00 | 3h |

The daily CDR evaluates every 5 minutes for up to 3h15m, so one evaluation can wait from hour 23's rollup for the partner file until past the cutoff. Open problems remind every 30 minutes at level critical and every 2 hours at level high.

### Run Keys and Sensor Rows

- A run key is `YYYY-MM-DDThh` for the hourly CDR and `YYYY-MM-DD` for the daily types, local to the feed.
- A sensor row sits under `PK` `PIPELINE#<pipeline>` with `SK` `SENSOR#<sensor>#<run key>`, for example `SENSOR#hourly-status#2026-12-08T05`. Its `data` holds `date` (local), `hour` for an hourly row, `updatedAt` in epoch ms and the field the rule reads. Its `ttl` is 9 days after the run key's cutoff.
- Every sensor write is conditional, so a write that passes the trigger happens once per run key: Interlock reads a repeat of one as late data and reruns the date. The late scenario's straggler is the one intended repeat.
- A banking file also writes `consumer_lag#<date>`: how late the file landed in S3 against its plan, which the validation rule bounds at 600 seconds.
- The daily sensor adds each completed hour to a set on `daily-status#D` and sets `all_hours_complete` once every hour of D is in it. A rerun's `JOB_COMPLETED` adds nothing.
- Interlock invokes the rollup synchronously with its default run object (`pipelineId`, `date`, `par_day`, `par_hour`, `scheduleId`, `runId`). An error is `JOB_FAILED`, and Interlock retries the job once. The rollup fails on a run key the plan has no run for, on a fail-once key's first attempt and when a complete file the period needs is missing. The hourly rollup also checks its complete file's row count against the `hourly-status` row.

## Feeds and Scenarios

| Feed | Zone |
|------|------|
| `tyo` | Asia/Tokyo |
| `sin` | Asia/Singapore |
| `lon` | Europe/London |
| `nyc` | America/New_York |
| `lax` | America/Los_Angeles |

Each run key plays one of five scenarios. The generator writes what `pipelines/scenario.py` plans for it, and `make verify` expects the events listed here, counted per type in any order:

| Scenario | What lands | Expected events |
|----------|------------|-----------------|
| `on-time` | The complete file on time | `JOB_COMPLETED`, `SLA_MET` |
| `slow` | A partial file on time (the daily CDR has none), the complete file after the breach | `SLA_WARNING`, `SLA_BREACH`, `JOB_COMPLETED`, `SLA_BREACH` |
| `never` | A partial file at most, never the complete one | `SLA_WARNING`, `SLA_BREACH`, `SENSOR_DEADLINE_EXPIRED` |
| `late` | The complete file on time, then a straggler after the run | `JOB_COMPLETED`, `SLA_MET`, `LATE_DATA_ARRIVAL`, `RERUN_ACCEPTED`, `JOB_COMPLETED` |
| `fail-once` | The complete file on time; the rollup fails its first attempt | `JOB_FAILED`, `JOB_COMPLETED`, `SLA_MET` |

When the files land, in the feed's zone:

- Hourly CDR, hour H: on time at H+1:05, slow and late files at H+1:40.
- Daily CDR, day D: the partner file at D+1 00:30 (slow at 02:15), the late CDR straggler at D+1 03:30. Its trigger, `daily-status`, passes once every hour of D has completed, the last rollup at about D+1 00:05.
- Banking close, day D: the close marker at 17:05 (slow at 18:10), backdated transactions as the straggler at 18:40.

The scenarios rotate across the feeds. A daily key plays scenario (feed index + day number) mod 5, so each day every daily template plays all five, one per feed. On a feed's daily CDR never day its hours rotate over all five scenarios, so hourly never keys fall only on those days. On other days its hours rotate over the four that land, and hours 21 to 23 are on time unless that day's daily CDR is slow.

### Landing Files

Each delivery is one JSON file. `complete` is false for a partial file, and `rows` holds 6 rows for a partial file, 10 for a complete one and 2 for a straggler. A complete hourly file, with the first of its 10 rows shown:

```json
{"at": "2026-12-08T06:05:00+09:00", "complete": true, "date": "2026-12-08", "feed": "tyo", "hour": "05",
 "kind": "complete", "rows": [{"id": "tyo-2026-12-08T05-complete-0", "value": 1}],
 "sensor": "hourly-status#2026-12-08T05"}
```

`at` is the planned landing time with its zone, and `hour` appears only in hourly files. A rollup writes one JSON object with `pipeline`, `run_key`, `files` (the landing files it read), `rows` and `value_sum`, the same bytes for the same files.

The generator runs every 5 minutes and writes what falls due in its slot or the one before, so a slot that fails is made up by the next one, at most about 8 minutes late. Every write is a conditional put, which S3 refuses when the object exists, so a repeated run lands nothing twice.

## S3 Layout

```
s3://{env}-telecom-data-{suffix}/
  raw/cdr/feed={feed}/par_day=YYYYMMDD/par_hour=HH/{partial,complete,straggler}.json   hourly CDR files
  raw/cdr/feed={feed}/par_day=YYYYMMDD/straggler.json                                  daily CDR straggler
  raw/partner/feed={feed}/par_day=YYYYMMDD/complete.json                               partner file
  raw/banking/feed={feed}/date=YYYY-MM-DD/{partial,complete,straggler}.json            banking files
  silver/silver-cdr-hour/feed={feed}/YYYY-MM-DDThh.json                                hourly rollup
  silver/silver-cdr-day/feed={feed}/YYYY-MM-DD.json                                    daily rollup
  gold/banking-close/feed={feed}/YYYY-MM-DD.json                                       banking rollup
  markers/{pipeline}/fail-once/{run key}                                               fail-once markers (empty)
  harness/open.json, harness/windows/{start ms}-{check}.json                           check windows
```

S3 notifies the landing queue only of `.json` files under `raw/`. A lifecycle rule expires every object in the bucket after `data_retention_days` (default 7), the fail-once markers and the check windows included.

## Deployment

### Prerequisites

- AWS CLI configured
- Terraform >= 1.5
- `zip` and `zipinfo` (the example's Lambda zips are packed on the host)
- Docker (`make build-interlock` builds the Interlock Lambdas at `INTERLOCK_REF`; `make test`, `make lint` and `make tf-check` run in containers)
- `deploy/terraform/terraform.tfvars`, copied from `terraform.tfvars.example`, with the region and, for Slack, the channel and the ARN of a Secrets Manager secret holding the bot token (without a secret alerts are only logged, and the example file shows how to create one)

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

`aws_region` in `terraform.tfvars` sets the region, and `make deploy`, `make restart-schedules` and the harness targets read it back from the stack's `aws_region` output, which needs terraform on the host and `make tf-init`. A plain `make` ignores an `AWS_REGION` exported in the shell. A stack applied before that output existed needs one `make tf-apply` to create it. Until then, pass the region on the command line: `make restart-schedules AWS_REGION=<region>`.

### Manual Invocation

The generator takes the slot time from the scheduled event's `time`. Invoked by hand with a time, it writes what falls due in that slot and the one before, and nothing already written:

```bash
aws lambda invoke --function-name dev-feed-generator \
  --cli-binary-format raw-in-base64-out \
  --payload '{"time":"2026-12-12T03:05:00Z"}' /dev/stdout

# Check output (the bucket is the telecom_data_bucket output)
aws s3 ls s3://{bucket}/raw/ --recursive
```

A delivery made up this way lands late against its plan, so `make verify` can judge its run key a `MISMATCH`.

### Verify

`make verify` reads the Interlock events table and compares each run key with the scenario plan in `pipelines/scenario.py`. It only reads, and runs in a container with the AWS CLI's current credentials, passed by variable name. The data bucket and the control table come from the `S3_BUCKET` and `INTERLOCK_CONTROL_TABLE` variables of the `{env}-cdr-rollup-hour` function; no other variable is kept or printed. The calls it makes are DynamoDB `Query`, S3 `GetObject` and `ListObjectsV2`, and Lambda `GetFunctionConfiguration`.

```bash
make verify                                # judge every key since the earliest event
make verify SINCE=2026-12-09T03:00:00Z     # after an upgrade: judge only keys from this time on
make verify ENVIRONMENT=dev AWS_REGION=<region>   # region given by hand, not read from the aws_region output
```

A run key is judged once its period (hour `H:00`, or local midnight for daily pipelines) began at or after `SINCE` and its cutoff, watch window and 15 more minutes have passed; until then it is pending. Each tracked event type must appear as often as the scenario expects, in any order. Defect events (`RETRY_EXHAUSTED`, `SFN_TIMEOUT` and the like) fail a key; `EVALUATION_RELEASED` is listed but does not. The first output line shows the `SINCE` in use, then a table of judged keys per pipeline type and scenario.

After the keys come five assertions, each printed as `ok <name>` or `FAILED <name>: expected ...; saw ...`:

- `no_config_invalid`: no `CONFIG_INVALID` event
- `problems_cleared`: no open problem on a judged key, except a never key's `SENSOR_DEADLINE_EXPIRED`, which must have its reminders stopped by 15 minutes after its stop time
- `reminders_bounded`: a never key past its stop time got 1 to 3 reminders for its deadline
- `reminders_stopped_once`: one `REMINDERS_STOPPED` per never key past its stop time
- `no_unexpected_alarm`: every alarm change is to `OK`, except inside a check window that names the alarm, and the first `ALARM` of the heartbeat alarm and of the `{env}-interlock-component-watchdog` composite within 30 minutes of the earliest event read, which a first deploy raises before the watchdog's first run

The two reminder lines also show how many never keys they judged.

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
- `check-alarm-history`: each state change since `SINCE` in the CloudWatch alarm history of the metric and composite alarms named `{env}-interlock-` has exactly one `INFRA_ALARM` row, with the same alarm and state within a second of the change's time (the row carries the EventBridge time, which can be a second off). It lists changes with no row and changes with more than one. Changes from the last 15 minutes, which can still be on their way, and changes inside a check window that names the alarm are counted and not checked. On a quiet stack with a given `SINCE` and no alarm change since, it is `NOT JUDGED`, as expected.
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

- `check-watchdog-heartbeat`: Interlock's `terraform.md`, CloudWatch Alarms, says that with the `{env}-interlock-watchdog` rule disabled the `{env}-interlock-watchdog-heartbeat` alarm goes to `ALARM` after about `watchdog_heartbeat_minutes`, and up to about 10 minutes more; its `alerting.md`, CloudWatch Alarms, says each state change is written as an `INFRA_ALARM` row. The check records that the rule is enabled and disables it. Every minute it reads the alarm's state, for up to the alarm's evaluation periods times its period plus 20 minutes (35 minutes at the default 15), then waits up to 5 minutes for the `{env}-interlock-component-watchdog` composite to follow it to `ALARM` (DescribeAlarms with `AlarmTypes` `CompositeAlarm`). It then enables the rule again, waits up to 15 minutes for `OK`, and up to 5 more for the composite's `OK`. Once both are `OK`, it reads the alarm's history since the disable and the alarm's `INFRA_ALARM` rows, for up to 5 more minutes until they agree, which makes about 65 minutes at most with the defaults. It passes with one `ALARM` and one `OK` in the history and exactly one row for each change, within a second of it. It fails with "no ALARM within ..." when the alarm stays `OK` (the rule is enabled again first); with "<env>-interlock-component-watchdog not in ALARM within 0:05:00 of it" or "not OK within 0:05:00 of it" when the composite does not follow; with "no OK within 0:15:00 of the enable" and the hint that a `rate()` rule can stall after it is enabled (disable and enable it again); or listing the changes not recorded or recorded more than once, and the states when the history or the rows are not one `ALARM` and one `OK`. Slack delivery is not recorded, so once the composite went to `ALARM` the output ends with "look in Slack for the <env>-interlock-component-watchdog INFRA_ALARM message, whose reason names <env>-interlock-watchdog-heartbeat": the heartbeat alarm has no actions of its own, and the watchdog composite it raises sends the Slack message. Its window names every pipeline, since no watchdog pass runs while the rule is off and its missed schedule, SLA, cutoff, stale run and post-run events land late, and names the heartbeat alarm and the `{env}-interlock-component-watchdog` composite. It refuses before any change, exit 2, when the rule is already disabled ("the <env>-interlock-watchdog rule is DISABLED, not ENABLED; enable it first") or the alarm or the composite is not `OK`. A check killed in its window leaves the rule disabled until `make check-restore CONFIRM=1` enables it. It needs an AWS session that lasts about 70 minutes: the credentials are exported once when the container starts and do not refresh, so a session that expires during the check leaves the rule disabled until `make check-restore CONFIRM=1` runs with fresh credentials.

- `check-event-sink-dlq`: Interlock's `terraform.md`, Unwritten Events, says an event `{env}-interlock-event-sink` fails to write on every try lands on `{env}-interlock-event-sink-dlq`, the `{env}-interlock-dlq-event_sink-depth` alarm fires, and invoking the event-sink with the message's `requestPayload` writes it. The check records the event-sink's `EVENTS_TABLE`, and no other variable, then sets it to `<table>-harness-missing`, a table that does not exist, keeping the other variables as they are, and waits for the update to finish. Every minute, for up to 70 minutes, it reads the DLQ depth; once a message is there, it waits up to 15 minutes for the alarm to go to `ALARM`. It then puts `EVENTS_TABLE` back, receives every DLQ message and invokes the event-sink synchronously with the `requestPayload` of each message Lambda wrote for the event-sink with the condition `RetriesExhausted`, deleting a message only when its invoke returns no `FunctionError`. It passes when the alarm went to `ALARM`, every message was replayed and deleted, the DLQ reads empty twice a minute apart within 15 minutes, and the alarm is back to `OK` within 15 minutes, about two hours at most. It fails when the alarm never went to `ALARM` (after the restore and the replay), when an invoke returns a `FunctionError` or an error (the message stays, visible again after 300 seconds), when a message is from another function or condition (left on the queue and counted), or when the DLQ does not empty or the alarm does not clear. With no message in 70 minutes it puts the variable back and is `NOT JUDGED`, with "no event arrived in the window". Its window names every pipeline, the event-sink DLQ alarm and the `{env}-interlock-event_sink-errors` alarm, which fires too, since each failed write is a Lambda error. Both alarms reach Slack, and page the `critical` SNS topics when those are set. Every event in the window is written late, by the replay or by Lambda's own retries after the restore. It refuses before any change, exit 2, when the DLQ is not empty, the event-sink's `LastUpdateStatus` is not `Successful`, or its `EVENTS_TABLE` names no existing table. It reads a message body only to find the payload, and prints counts only: never a body, a payload or another variable. An AWS error raised after the change still puts `EVENTS_TABLE` back and closes the window, then exits 2. When the check is stopped or killed, or an AWS error ends the replay, the messages not yet replayed stay on the DLQ: replay them with the commands in Interlock's `terraform.md`, Unwritten Events. A check killed in its window also leaves `EVENTS_TABLE` broken until `make check-restore CONFIRM=1` puts it back: it writes the recorded table only over the check's own missing name, changes nothing when the recorded table is already there, and refuses any other value. It needs an AWS session that lasts about 2.5 hours: the credentials are exported once when the container starts and do not refresh, so a session that expires during the check leaves `EVENTS_TABLE` broken until `make check-restore CONFIRM=1` runs with fresh credentials.

Besides the reads of the read-only checks, these checks call Lambda `GetFunctionConcurrency`, plus `PutFunctionConcurrency` and `DeleteFunctionConcurrency` on the alert dispatcher only and `UpdateFunctionConfiguration` and `Invoke` on the event-sink only, EventBridge `DescribeRule`, plus `DisableRule` and `EnableRule` on the watchdog rule only, CloudWatch `DescribeAlarms` and `DescribeAlarmHistory`, DynamoDB `DescribeTable` and `Query` on the events table, SQS `GetQueueUrl` and `GetQueueAttributes`, plus `ReceiveMessage` and `DeleteMessage` on the event-sink DLQ only, and S3 `PutObject` and `DeleteObject` under `harness/`. `make check-restore` makes the writes of the restore for the check named in `harness/open.json`.

### Release runbook

Before tagging an Interlock release, run the demo against the release commit:

1. Set `INTERLOCK_REF` in the Makefile and the module `source` in `deploy/terraform/interlock.tf` to the release commit (`make check-interlock-ref` checks they agree), then deploy a fresh stack with `make tf-init` and `make deploy` (the changed module source needs the init).
2. Wait. Hourly keys are judged from about 3 to 4 hours after `SINCE`. A daily key needs its feed's next local midnight plus up to 32 hours to settle, so plan on about two days before every daily scenario has a judged key.
3. `make verify`. Read the per scenario table as well as the `RESULT` line: `RESULT: OK` needs only one judged key per pipeline type, while a release wants a count in every cell.
4. `make check-readonly`, before any check that changes the stack.
5. The changing checks, one at a time, each only after the one before has exited:
   - `make check-throttled-alerts CONFIRM=1`: about 10 to 25 minutes. It needs an alert inside its first 6 minutes. Every feed's zone is a whole number of hours off UTC, so the hourly SLA warnings and breaches of slow and never keys fall at about :20 and :30 past each hour; starting it at about :15 usually gives it one. If it ends `NOT JUDGED`, run it again at :15 of the next hour.
   - `make check-watchdog-heartbeat CONFIRM=1`: about 1 hour (65 minutes at most with the defaults).
   - `make check-event-sink-dlq CONFIRM=1`: up to about 2 hours, usually less.
6. `make verify` again.
7. Tag only when every command above exited 0.

Notes:

- The changing checks need a quiet stack with working Slack (`slack_secret_arn` and `slack_channel_id` set). The credentials are exported once when the container starts and must last the whole check: about 2.5 hours for `check-event-sink-dlq`.
- After an upgrade of a stack that already has events, pass `SINCE=<upgrade time>` so verify leaves out what the older release did; a fresh deploy needs none. A `SINCE` later than the deploy can hide a real heartbeat `ALARM`, since verify lets the first `ALARM` of the heartbeat alarm and of the `{env}-interlock-component-watchdog` composite within 30 minutes of the earliest event it reads pass.
- Check windows, like everything in the bucket, expire after `data_retention_days`. Run verify within that many days of the last changing check, or the keys it held come back as judged.
- Fail-once markers expire with `data_retention_days` too.
- The generator makes up one failed slot. Two failed slots in a row lose a delivery, and verify reports its run key as a `MISMATCH`.
- Stop rows have no ttl, and a never key's `SENSOR_DEADLINE_EXPIRED` problem never clears, so about 7 stopped problems a day pile up in the control table (2 daily never keys and about 5 hourly ones). Deleting a stop row starts the reminders again. The first stops pass after a deploy writes stop rows (up to about 14) for never keys that closed before the deploy, which have no problem behind them.
- The daily sensor is invoked asynchronously by EventBridge. A `JOB_COMPLETED` it fails on three times (Lambda's two retries) is never counted, so that day's `daily-status` never passes, the daily CDR date ends in `SENSOR_DEADLINE_EXPIRED`, and verify reports it as a `MISMATCH`.
- DST: London, New York and Los Angeles have no plan for the day of a clock change or the day before it. The next change is in March 2027.
- The demo never fails the banking `consumer_lag` rule: a made up slot lands at most about 8 minutes late, inside the 600 second limit.
- The harness targets take the region from the stack's `aws_region` output, or from `AWS_REGION=<region>` on the make command line. They stop with `no aws_region output` when neither is there.
- Event-sink messages that reach `{env}-interlock-event-sink-dlq` after the check's replay stay there. Replay each by hand: invoke `{env}-interlock-event-sink` with the message's `requestPayload`, then delete the message (Interlock's `terraform.md`, Unwritten Events).
- Alerts that queued during a check window reach Slack late after the restore. That is expected.
- An interrupted check leaves `harness/open.json`: run `make check-restore CONFIRM=1`.
- The AWS actions the operator needs:
  - `make verify` and the read-only checks: `dynamodb:Query`, `s3:GetObject`, `s3:ListBucket`, `lambda:GetFunctionConfiguration`, `cloudwatch:ListMetrics`, `cloudwatch:DescribeAlarms`, `cloudwatch:DescribeAlarmHistory`, `cloudwatch:GetMetricStatistics`, `events:ListRules`, `iam:ListRolePolicies`, `iam:GetRolePolicy`, `iam:ListAttachedRolePolicies`, `iam:GetPolicy`, `iam:GetPolicyVersion`.
  - The changing checks, on top of those: `s3:PutObject` and `s3:DeleteObject` under `harness/`; `lambda:GetFunctionConcurrency`, `lambda:PutFunctionConcurrency` and `lambda:DeleteFunctionConcurrency` on the alert dispatcher; `lambda:UpdateFunctionConfiguration` and `lambda:InvokeFunction` on the event-sink; `events:DescribeRule`, `events:DisableRule` and `events:EnableRule` on the watchdog rule; `dynamodb:DescribeTable`; `sqs:GetQueueUrl` and `sqs:GetQueueAttributes`, plus `sqs:ReceiveMessage` and `sqs:DeleteMessage` on the event-sink DLQ.
  - With `enable_cmk_encryption`, `kms:Decrypt` on the stack's key, and `kms:GenerateDataKey` for the S3 writes.

### Teardown

```bash
# Empty S3 bucket first (required for destroy)
aws s3 rm s3://{bucket} --recursive

make tf-destroy
```

`make tf-destroy` works without a prior build, because it creates empty stand-ins for any missing Lambda zip and renders the pipeline files if they are missing. If the pipeline files were rendered for another environment, terraform reports a message naming the `make render ENVIRONMENT=...` to run.

The Slack secret is not managed by Terraform. Delete it by hand: `aws secretsmanager delete-secret --region <region> --secret-id <secret ARN>`.

## Cost Estimate

The demo moves very little data: a few hundred small JSON files a day. Rough daily volumes, counted from the code:

| Resource | What drives it | About per day |
|----------|----------------|---------------|
| **Lambda** | Generator every 5 minutes (288), consumer per batch of landing files (under 200 files), rollups (about 175 runs with retries and reruns), run calendar (312), daily sensor (about 140), Interlock's six functions | 1,000 to 2,000 short invocations at 128 to 256 MB |
| **Step Functions** | One execution per run key that triggers, plus reruns | about 150 executions |
| **DynamoDB** | On demand; sensor, `RUN#` and stop rows, events | low thousands of writes |
| **S3** | Small JSON objects, expired after `data_retention_days` (7) | a few hundred puts |
| **SQS** | Landing queue, Interlock's alert queue | a few hundred messages |
| **CloudWatch** | Logs kept `log_retention_days` (7), Interlock's alarms | small |
| **KMS** | Only with `enable_cmk_encryption`: one key | |

At these volumes the bill should stay small, a few dollars a month, with Step Functions transitions and CloudWatch alarms the items to watch. This is an estimate from the code, not a measured bill: check Cost Explorer after a day of running. Teardown removes everything.

## Project Structure

```
generator/handler.py            # feed generator: writes the planned deliveries to raw/
bronze_consumer/
    handler.py                  # SQS consumer of the landing queue
    sensor.py                   # the sensor row each landing file writes
lambdas/
    daily_sensor/handler.py     # daily-status from hourly JOB_COMPLETED events
    rollup/handler.py           # the job of every pipeline: silver/ and gold/ rollups
    run_calendar/handler.py     # RUN# and STOP_REMINDERS rows
pipelines/
    timing.py                   # feeds, zones and every time per pipeline type
    render.py                   # templates; renders the pipeline and mapping files (make render)
    scenario.py                 # scenario per run key, deliveries and expected events
harness/
    verify.py                   # make verify
    check.py                    # make check-<name>
    readonly.py, changing.py    # the read-only checks and the checks that change the stack
    assertions.py               # verify's assertions
    events.py, control.py       # events table and control table reads
    stack.py, windows.py, env.py
deploy/
    configcheck/main.go         # loads the rendered files with interlock's config checks (make check-configs)
    terraform/                  # the stack, with the interlock module at INTERLOCK_REF
```

`banking/`, `dashboard/` and `lambdas/dashboard_api/` are left from earlier versions. `make build-all` skips them and Terraform deploys none of them; the dashboard comes back after v0.12.0.
