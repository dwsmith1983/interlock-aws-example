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

### Checking a deployment

Run `make verify` first: it reads the Interlock events table and compares each run key with the scenario plan.
[HARNESS.md](HARNESS.md) covers its output, the read-only checks, the checks that change the stack and the release runbook.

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
