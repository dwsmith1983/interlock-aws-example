# interlock-aws-example

A stack you deploy to your own AWS account to watch [Interlock](https://github.com/dwsmith1983/interlock) v0.12.0 at work, then tear down.

## What this example shows

Interlock is a safety controller for data pipelines on AWS. Your data writes small sensor rows to a DynamoDB table, and Interlock decides from them when a pipeline may run, runs its job, and alerts when a run misses its SLA, fails, or gets data after it finished. It ships as a Terraform module ([code](https://github.com/dwsmith1983/interlock), [docs](https://dwsmith1983.github.io/interlock/docs/)). This example deploys that module with 15 pipelines and a generator that feeds them on a fixed plan, so every feature below fires at a time you can predict.

## Terms

- **Feed**: one of five simulated data sources, `tyo`, `sin`, `lon`, `nyc` and `lax`, each in its own time zone. Every pipeline exists once per feed, for example `silver-cdr-hour-tyo`.
- **CDR**: call detail records, the telecom data the hourly and daily CDR pipelines (`silver-cdr-hour`, `silver-cdr-day`) roll up. The generator makes up a few rows per file.
- **Run key**: the period a run is for, local to the feed: `YYYY-MM-DDThh` for the hourly CDR, `YYYY-MM-DD` for the daily CDR and banking close. Interlock's docs call it the run date.
- **Landing file**: one JSON file the generator writes to S3 for a feed and run key. A **partial file** holds part of the period and does not start the run, the **complete file** does, and a **straggler** lands after the run completed, with more data for the same key. The daily CDR also needs a **partner file** for its day. For banking close, the close of business of a feed's day, the complete file is called the close file.
- **Sensor row**: an item in Interlock's control table, `PK` `PIPELINE#<pipeline>` and `SK` `SENSOR#<sensor>#<run key>`, whose `data` map Interlock checks before it starts a run. The bronze consumer writes one for each landing file.
- **Trigger**: the sensor row value that starts a run, for example `complete` = true in the hourly CDR's `hourly-status` row. Validation rules are further checks on other rows that must pass too.
- **Evaluation window**: how long, and how often, Interlock rechecks the validation rules after the trigger passes. If they still fail at its end, the execution ends without running the job.
- **Rollup**: the job every pipeline runs, a Lambda that reads the run key's landing files and writes one summary object to `silver/` or `gold/` in the bucket.
- **Event**: a named record, for example `JOB_COMPLETED`, that Interlock writes to its events table, `{env}-interlock-events`. Most types are also sent as an alert.
- **SLA warning and breach**: each pipeline has a deadline per run key. While the run has not finished, `SLA_WARNING` fires a set time before the deadline and `SLA_BREACH` at it. When the run ends, its verdict is `SLA_MET` or `SLA_BREACH`.
- **Cutoff**: the latest time a run key may start on its own. Past it, a key that has not run is closed with `SENSOR_DEADLINE_EXPIRED`.
- **Watchdog**: Interlock's Lambda that runs every 5 minutes. It schedules SLA alerts, closes keys at their cutoff and sends reminders.
- **RUN# row**: an item with `SK` `RUN#<run key>` that tells Interlock a run is expected for that key. Without it the key gets no scheduled `SLA_WARNING` or `SLA_BREACH`, and the watchdog does not close it at its cutoff. The run calendar writes them.
- **Watch window**: how long after a run completes a repeated trigger write counts as late data and reruns the key.
- **Criticality**: a pipeline's level in the mapping file, `critical` or `high` here. It sets the reminder interval and the SNS topic that pages.
- **Open problem**: a `PROBLEM#` row that an alert such as `SLA_BREACH` or `SENSOR_DEADLINE_EXPIRED` opens for its pipeline and run key. It clears once the key's run finishes (for `SLA_BREACH`) or completes (for `SENSOR_DEADLINE_EXPIRED`). Until then the watchdog repeats it as a reminder at its level's interval, and a `STOP_REMINDERS` row stops the reminders without clearing it.

## Scenarios and features

Each run key plays one of five scenarios, chosen by `pipelines/scenario.py`:

| Scenario | What happens | Interlock feature | Docs |
|----------|--------------|-------------------|------|
| `on-time` | The complete file lands on time, the job runs once | Sensor trigger, `lambda` job, `JOB_COMPLETED` and `SLA_MET` | [Pushing Sensor Data](https://dwsmith1983.github.io/interlock/docs/configuration/pipelines/#pushing-sensor-data), [lambda job](https://dwsmith1983.github.io/interlock/docs/configuration/triggers/#lambda) |
| `slow` | A partial file on time, the complete file after the breach | `SLA_WARNING` and `SLA_BREACH` at their scheduled times, then `SLA_BREACH` again as the verdict when the late run ends | [Deadline Evaluation](https://dwsmith1983.github.io/interlock/docs/configuration/schedules/#deadline-evaluation) |
| `never` | A partial file at most, never the complete one | Warning and breach, then the cutoff closes the key with `SENSOR_DEADLINE_EXPIRED`, which reminds until a `STOP_REMINDERS` row stops it | [Cutoff](https://dwsmith1983.github.io/interlock/docs/configuration/schedules/#cutoff), [Reminders](https://dwsmith1983.github.io/interlock/docs/reference/alerting/#reminders), [Stopping Reminders](https://dwsmith1983.github.io/interlock/docs/guides/stopping-reminders/) |
| `late` | The complete file on time, then a straggler after the run | Watch window: `LATE_DATA_ARRIVAL` and an automatic rerun (`RERUN_ACCEPTED`, `JOB_COMPLETED`) | [Watch window](https://dwsmith1983.github.io/interlock/docs/configuration/pipelines/#watch-window) |
| `fail-once` | The complete file on time, the rollup fails its first attempt | `JOB_FAILED`, then one retry under `maxCodeRetries` about a minute later | [Retry Budgets](https://dwsmith1983.github.io/interlock/docs/configuration/pipelines/#retry-budgets) |

The pipeline setup shows the rest:

| Setup | What happens | Interlock feature | Docs |
|-------|--------------|-------------------|------|
| The run calendar Lambda | Writes a `RUN#` row for each run key ahead of time | Expected run dates, which give a key its scheduled SLA alerts and its cutoff | [Expected Run Dates](https://dwsmith1983.github.io/interlock/docs/configuration/schedules/#expected-run-dates) |
| Daily CDR pipelines | Triggered once every hour of the day has completed, then wait up to 3h15m for the partner file | Trigger condition, a second validation rule, evaluation window | [Trigger Condition](https://dwsmith1983.github.io/interlock/docs/configuration/schedules/#trigger-condition), [Evaluation Window](https://dwsmith1983.github.io/interlock/docs/configuration/schedules/#evaluation-window) |
| Banking close pipelines | Run only if the close file landed at most 600 seconds after its plan | Validation rule with `lte` | [Validation Rules](https://dwsmith1983.github.io/interlock/docs/configuration/pipelines/#validation-rules) |
| The mapping file | Banking close is `critical` (reminders every 30 minutes), the CDR pipelines `high` (every 2 hours) | Criticality levels and reminder intervals | [Mapping File](https://dwsmith1983.github.io/interlock/docs/configuration/mapping/) |
| Two SNS topics | Problem events page the topic of their level, CloudWatch alarms the critical one | Paging by criticality | [Paging by Criticality](https://dwsmith1983.github.io/interlock/docs/reference/alerting/#paging-by-criticality) |

## What it costs

The demo moves very little data: a few hundred small JSON files a day. Rough daily volumes, counted from the code:

| Resource | What drives it | About per day |
|----------|----------------|---------------|
| Lambda | Generator every 5 minutes (288), consumer per batch of landing files (under 200 files), rollups (about 180 runs with retries and reruns), run calendar (312), daily sensor (about 140), plus Interlock's six functions (the watchdog alone runs 288 times) | about 1,100 short invocations of the example's functions at 128 to 256 MB, plus Interlock's |
| Step Functions | One execution per run key that triggers, plus one per rerun and per retry | about 180 executions |
| DynamoDB | On demand: sensor, `RUN#` and stop rows, Interlock's own rows, events | low thousands of writes |
| S3 | Small JSON objects, expired after `data_retention_days` (7) | a few hundred puts |
| SQS | Landing queue, Interlock's alert queue | a few hundred messages |
| CloudWatch | Logs kept `log_retention_days` (7), Interlock's alarms | small |
| KMS | Only with `enable_cmk_encryption`: one key | |

At these volumes the bill should stay small, a few dollars a month, with Step Functions transitions and CloudWatch alarms the items to watch. This is an estimate from the code, not a measured bill: check Cost Explorer after a day of running. Teardown removes everything.

## Prerequisites

- A git clone of this repository, with `make`, `bash` and `git` on the host. The Makefile streams the tracked files into its containers.
- AWS CLI v2 with credentials, or a profile, for the account you deploy to.
- Docker running. `make deploy` builds Interlock's Lambdas and renders and checks the pipeline files in containers.
- Terraform 1.5 or later on the host. State stays local in `deploy/terraform`: there is no backend. `make tf-init` downloads the `hashicorp/aws` and `hashicorp/time` providers and the Interlock module, once per clone, before the first `make deploy`.
- `zip` and `zipinfo`, which pack the example's Lambda zips on the host.
- IAM rights to create what the stack uses: Lambda functions, event source mappings and permissions, IAM roles and inline policies, S3, SQS, SNS, DynamoDB tables and streams, Step Functions, EventBridge rules and a custom bus, an EventBridge Scheduler group, CloudWatch log groups, metric alarms and composite alarms, and a KMS key and alias when `enable_cmk_encryption` is set.

Slack is optional for a first deploy. Without it the alert dispatcher only writes each alert to its log, and you still have:

- the events table, `{env}-interlock-events`, with every event Interlock published
- the Lambda logs, `/aws/lambda/{env}-interlock-alert-dispatcher` among them
- email from the `{env}-interlock-alerts-critical` and `-high` topics, if you set `alert_email` and accept the confirmation mail AWS sends

To post to Slack, create a Slack app with a bot token that has the `chat:write` scope and invite the bot to the channel. Store the token as a plain text secret in the deploy region, as `deploy/terraform/terraform.tfvars.example` shows, then set `slack_secret_arn` to the full ARN and `slack_channel_id` to the channel ID. The checks in [HARNESS.md](HARNESS.md) that change the stack need Slack.

## Deploy

```bash
cp deploy/terraform/terraform.tfvars.example deploy/terraform/terraform.tfvars
# Edit terraform.tfvars: aws_region is required, the rest is optional.
make tf-init
make deploy
```

Set `aws_region` to the region to deploy to. The optional values are `environment` (default `dev`, the `{env}` prefix of every name), the Slack values, `alert_email`, `enable_cmk_encryption` and the tuning values listed in the file.

The Makefile does not read `terraform.tfvars`. It takes the environment from `ENVIRONMENT`, default `dev`, to render the pipeline files and to name the AWS resources its targets call. If you set `environment` in `terraform.tfvars` to something other than `dev`, pass the same value to every make target: `make deploy ENVIRONMENT=<env>`, `make verify ENVIRONMENT=<env>`, `make tf-destroy ENVIRONMENT=<env>` and so on.

`make deploy` builds the Lambda zips, renders the 15 pipeline files and the mapping file into `build/rendered/` and loads them with Interlock's own config checks, runs `terraform apply` (which asks you to confirm), then disables and enables the generator and run calendar schedules, since EventBridge `rate()` rules can stall after an apply. Once the stack exists, the make targets that need the region read it back from the stack's `aws_region` output, which needs terraform on the host and `make tf-init`. A plain `make` ignores an `AWS_REGION` exported in the shell, and `make <target> AWS_REGION=<region>` overrides the output.

## The first hour

All times are wall clock in the feed's zone. Every feed's zone is a whole number of hours off UTC, so the hourly marks below fall at the same minutes past the hour in UTC.

1. The generator runs every 5 minutes and writes the deliveries that fell due in its slot or the one before. It never writes files that were due earlier than that, so nothing lands for the time more than a few minutes before the deploy. Hourly files land at about :05 past each hour for every feed, and at about :40 for slow and late keys. The daily CDR and banking files land at the local times in the table under [Pipelines](#pipelines).
2. Seconds after a file lands, the bronze consumer writes its sensor row. A row that passes the trigger starts a Step Functions execution, which invokes the rollup Lambda. `JOB_COMPLETED` follows within a minute or two, then `SLA_MET` for an on-time key. A fail-once key shows `JOB_FAILED` first and its retry about a minute later.
3. The run calendar writes `RUN#` rows once an hour, so the first ones can take up to an hour to appear. Until then no key gets a scheduled `SLA_WARNING` or `SLA_BREACH`, though a run that ends still gets its `SLA_MET` or `SLA_BREACH` verdict. To write them at once, invoke the run calendar by hand (below).
4. Run keys whose data was due before the deploy are not scheduled. Terraform records the stack start once, during the first apply, and the run calendar writes no `RUN#` row for a key whose complete file was due before it, or for a daily CDR key when the complete file of any of its hours was. Those keys get no SLA alerts and no cutoff, so apart from never keys the first SLA alerts and cutoffs belong to keys whose data arrives after the deploy. This leaves out the hourly keys whose complete files were due just before the deploy, a banking close key whose close file was due before it, and a daily CDR key whose first hours were (in most feeds, the key of the local day under way). A never hourly or banking key has no complete file, so it keeps its `RUN#` row and ends as planned.
5. Once a key has its `RUN#` row, the watchdog (every 5 minutes) schedules its SLA alerts. Slow and never hourly keys warn at about :20 and breach at about :30. Most hours, though not every hour, have at least one such key across the five feeds. At about :40 the slow keys' complete files land and their runs end with a second `SLA_BREACH`, and the late keys' stragglers bring `LATE_DATA_ARRIVAL`, `RERUN_ACCEPTED` and a second `JOB_COMPLETED`. A straggler whose complete file never landed has no run to join: the bronze consumer refuses it, SQS delivers it again for about an hour, then moves it to `{env}-landing-dlq`.
6. At the cutoff, :50 for an hourly key, a never key is closed with `SENSOR_DEADLINE_EXPIRED` on the next watchdog pass.
7. Later, that open problem reminds at its level's interval: every 2 hours for an hourly never key. The run calendar writes the key's `STOP_REMINDERS` row 2.5 intervals after the cutoff, 5 hours for the CDR pipelines and 75 minutes for banking close, so each never key gets about two reminders and then one `REMINDERS_STOPPED`.

With Slack set, the first alert of a run key starts a thread in the channel (for an on-time key, its `JOB_COMPLETED`). Later alerts of the key, reminders among them, reply in its thread and do not show in the channel. That makes about 130 threads a day, one per run key. `INFRA_ALARM` messages post in the channel on their own. A first deploy raises the `{env}-interlock-watchdog-heartbeat` alarm and the `{env}-interlock-component-watchdog` composite once, before the watchdog's first run, and both go back to `OK`. With `alert_email` set, expect over a hundred mails a day: every `JOB_FAILED`, `SLA_BREACH`, `SENSOR_DEADLINE_EXPIRED`, reminder and stop pages its level's topic.

### How to look

Set `{env}` to your environment (default `dev`) and `<region>` to your region. The bucket name and the state machine ARN come from the Terraform outputs.

```bash
# Landing files
bucket=$(terraform -chdir=deploy/terraform output -raw telecom_data_bucket)
aws s3 ls "s3://$bucket/raw/" --recursive --region <region>

# Sensor rows of one pipeline (use "RUN#" for its RUN# rows)
aws dynamodb query --region <region> --table-name {env}-interlock-control \
  --key-condition-expression 'PK = :pk AND begins_with(SK, :prefix)' \
  --expression-attribute-values '{":pk": {"S": "PIPELINE#silver-cdr-hour-tyo"}, ":prefix": {"S": "SENSOR#"}}'

# Events of one pipeline, oldest first
aws dynamodb query --region <region> --table-name {env}-interlock-events \
  --key-condition-expression 'PK = :pk AND SK < :letters' \
  --expression-attribute-values '{":pk": {"S": "PIPELINE#silver-cdr-hour-tyo"}, ":letters": {"S": "A"}}' \
  --query 'Items[].[date.S, eventType.S]' --output text

# Events of one type across every pipeline, in the last hour
from=$(( ($(date +%s) - 3600) * 1000 ))
aws dynamodb query --region <region> --table-name {env}-interlock-events --index-name GSI1 \
  --key-condition-expression 'eventType = :type AND #ts > :from' \
  --expression-attribute-names '{"#ts": "timestamp"}' \
  --expression-attribute-values '{":type": {"S": "SLA_WARNING"}, ":from": {"N": "'"$from"'"}}' \
  --query 'Items[].[pipelineId.S, date.S]' --output text

# Step Functions executions, newest first
aws stepfunctions list-executions --region <region> --max-results 10 \
  --state-machine-arn "$(terraform -chdir=deploy/terraform output -raw interlock_sfn_arn)" \
  --query 'executions[].[name, status, startDate]' --output table

# The alert dispatcher log: without Slack it logs every alert
aws logs tail /aws/lambda/{env}-interlock-alert-dispatcher --since 1h --region <region>

# Write the RUN# rows now instead of waiting for the hourly job
aws lambda invoke --region <region> --function-name {env}-run-calendar \
  --cli-binary-format raw-in-base64-out --payload '{"write": "runs"}' /dev/stdout
```

To judge the whole stack against the scenario plan, run `make verify`. It reads the events table and compares each run key with what `pipelines/scenario.py` expects. An hourly key is judged about 3 hours after its hour begins, and every pipeline type has a judged key after about two days. [HARNESS.md](HARNESS.md) covers its output, the read-only checks, the checks that change the stack and the release runbook.

## How it works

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

The bronze consumer keeps its name from an earlier version: it writes sensor rows only, no data layer. A pipeline runs when its trigger sensor row passes, and no pipeline has a cron schedule.

### Pipelines

Three templates run once per feed, 15 pipelines in all. `make render` writes them and the mapping file from `pipelines/render.py`, with every time from `pipelines/timing.py`. Times are wall clock in the feed's zone, from the start of the run key's period (`H` is the run hour, `D+1` the day after the run date):

| Pipeline | Level | Trigger | Other rule | Job | SLA warning, breach | Cutoff | Watch window |
|----------|-------|---------|------------|-----|---------------------|--------|--------------|
| `silver-cdr-hour-<feed>` | high | `hourly-status` `complete` = true | none | `{env}-cdr-rollup-hour` | H+1:20, H+1:30 | H+1:50 | 1h |
| `silver-cdr-day-<feed>` | high | `daily-status` `all_hours_complete` = true | `partner-file` exists | `{env}-cdr-rollup-day` | D+1 01:30, 02:00 | D+1 03:00 | 4h |
| `banking-close-<feed>` | critical | `cob_status` `complete` = true | `consumer_lag` `lag_seconds` <= 600 | `{env}-banking-rollup` | 17:45, 18:00 | 19:00 | 3h |

When the files land:

- Hourly CDR, hour H: on time at H+1:05, the slow complete file and the late straggler at H+1:40.
- Daily CDR, day D: the partner file at D+1 00:30 (slow at 02:15), the late CDR straggler at D+1 03:30. Its trigger, `daily-status`, passes once every hour of D has completed, the last rollup at about D+1 00:05.
- Banking close, day D: the close file at 17:05 (slow at 18:10), backdated transactions as the straggler at 18:40.

The daily CDR evaluates every 5 minutes for up to 3h15m, so one evaluation can wait from hour 23's rollup for the partner file until past the cutoff. A banking file also writes `consumer_lag#<date>`: how late the file landed in S3 against its plan.

### Scenarios

| Feed | Zone |
|------|------|
| `tyo` | Asia/Tokyo |
| `sin` | Asia/Singapore |
| `lon` | Europe/London |
| `nyc` | America/New_York |
| `lax` | America/Los_Angeles |

`make verify` expects these events per run key, counted per type in any order:

| Scenario | Expected events |
|----------|-----------------|
| `on-time` | `JOB_COMPLETED`, `SLA_MET` |
| `slow` | `SLA_WARNING`, `SLA_BREACH`, `JOB_COMPLETED`, `SLA_BREACH` |
| `never` | `SLA_WARNING`, `SLA_BREACH`, `SENSOR_DEADLINE_EXPIRED` |
| `late` | `JOB_COMPLETED`, `SLA_MET`, `LATE_DATA_ARRIVAL`, `RERUN_ACCEPTED`, `JOB_COMPLETED` |
| `fail-once` | `JOB_FAILED`, `JOB_COMPLETED`, `SLA_MET` |

The scenarios rotate across the feeds. A daily key plays scenario (feed index + day number) mod 5, so each day every daily template plays all five, one per feed. On a feed's daily CDR never day its hours rotate over all five scenarios, so hourly never keys fall only on those days. On other days its hours rotate over the four that land, and hours 21 to 23 are on time unless that day's daily CDR is slow.

The plan does not cover DST changes: for London, New York and Los Angeles the generator skips the day of a clock change and the day before it. The next change is in March 2027.

### Landing files

Each delivery is one JSON file. `complete` is false for a partial file, and `rows` holds 6 rows for a partial file, 10 for a complete one and 2 for a straggler. A complete hourly file, with the first of its 10 rows shown:

```json
{"at": "2026-12-08T06:05:00+09:00", "complete": true, "date": "2026-12-08", "feed": "tyo", "hour": "05",
 "kind": "complete", "rows": [{"id": "tyo-2026-12-08T05-complete-0", "value": 1}],
 "sensor": "hourly-status#2026-12-08T05"}
```

`at` is the planned landing time with its zone. Every write is a conditional put, which S3 refuses when the object exists, so a repeated generator run lands nothing twice. A rollup writes one JSON object with `pipeline`, `run_key`, `files`, `rows` and `value_sum`.

### S3 layout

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

A lifecycle rule expires every object in the bucket after `data_retention_days` (default 7).

## Project structure

```
.github/workflows/ci.yml        # CI: make test, lint, tf-check, check-region-guard, build-interlock and check-teardown
Makefile                        # build, deploy, teardown, test and harness targets
HARNESS.md                      # make verify, the live checks and the release runbook
ruff.toml                       # lint settings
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
    render.py                   # templates: renders the pipeline and mapping files (make render)
    scenario.py                 # scenario per run key, deliveries and expected events
harness/
    verify.py                   # make verify
    check.py                    # make check-<name>
    readonly.py, changing.py    # the read-only checks and the checks that change the stack
    assertions.py               # verify's assertions
    events.py, control.py       # events table and control table reads
    stack.py, windows.py, env.py  # resource names, check windows, check results
deploy/
    configcheck/main.go         # loads the rendered files with Interlock's config checks (make check-configs)
    check_region_guard.sh       # make check-region-guard: the region guard of the make targets
    check_teardown.sh           # make check-teardown: make tf-destroy on a tree with no build output
    terraform/                  # the stack, with the Interlock module at INTERLOCK_REF
```

Each Python package has its tests in a `tests/` directory beside it.

## Teardown

```bash
# Empty the bucket first: it has no force_destroy
bucket=$(terraform -chdir=deploy/terraform output -raw telecom_data_bucket)
aws s3 rm "s3://$bucket" --recursive --region <region>

make tf-destroy
```

The generator writes every 5 minutes until its Lambda is gone. If destroy stops on a bucket that is not empty, empty it again and rerun `make tf-destroy`.

`make tf-destroy` works without a prior build, because it creates empty stand-ins for any missing Lambda zip and renders the pipeline files if they are missing. If the pipeline files were rendered for another environment, terraform reports a message naming the `make render ENVIRONMENT=...` to run.

The Slack secret is not managed by Terraform. Delete it by hand: `aws secretsmanager delete-secret --region <region> --secret-id <secret ARN>`.
