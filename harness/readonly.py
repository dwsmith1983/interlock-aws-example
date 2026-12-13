"""Read-only live checks. Each makes read calls only and returns a Result;
the expected outcome comes from Interlock's docs at INTERLOCK_REF."""
import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from fnmatch import fnmatchcase

from harness.control import LIVE_INDEX, live_configs
from harness.env import Env, Result
from harness.events import EXTRA_KEYS, SETTLE_MARGIN, Event, read_events, resolve_since
from harness.stack import discover, pipeline_ids
from harness.windows import holds_alarm, read_windows
from pipelines.render import LEVELS

SCAN = "dynamodb:Scan"
TRIGGERED_RULES = {"Namespace": "AWS/Events", "MetricName": "TriggeredRules"}
FAILED_INVOCATIONS = ("AWS/Events", "FailedInvocations")
INVOCATIONS = ("AWS/Events", "Invocations")
CONSUMED_READS = ("AWS/DynamoDB", "ConsumedReadCapacityUnits")
# The detail types the level rules send to SNS: alerting.md, Paging by
# Criticality, and eventbridge.tf:131-148 at INTERLOCK_REF.
SNS_TYPES = frozenset({
    "JOB_FAILED", "INFRA_FAILURE", "SFN_TIMEOUT", "POST_RUN_FAILED", "RETRY_EXHAUSTED", "VALIDATION_EXHAUSTED",
    "SCHEDULE_MISSED", "IRREGULAR_SCHEDULE_MISSED", "SENSOR_DEADLINE_EXPIRED", "SLA_BREACH", "RELATIVE_SLA_BREACH",
    "MANUAL_RERUN_REQUIRED", "CONFIG_INVALID", "WATCHDOG_DEGRADED", "ALERT_REMINDER", "REMINDERS_STOPPED"})
HOUR = timedelta(hours=1)
CAPACITY_PERIOD = 300
SINCE_PERIOD = 3600  # 1440 datapoints, the most one call returns, cover 60 days
SETTLE_MINUTES = SETTLE_MARGIN // timedelta(minutes=1)
# The event-sink stamps INFRA_ALARM with the EventBridge envelope time, which
# can be a second off the alarm history time.
ALARM_TIME_TOLERANCE = timedelta(seconds=1)
# DescribeAlarmHistory leaves out composite alarms unless asked for them.
ALARM_TYPES = ["MetricAlarm", "CompositeAlarm"]


def rule_dimensions(env: Env) -> Result:
    """terraform.md, Alert rule delivery: each alert rule's alarm watches
    AWS/Events FailedInvocations with the dimension set its rule's AWS/Events
    metrics carry. A rule whose metric has no recent data yet is listed as
    not judged and not checked; with none judged, the check is not judged."""
    n, cw, sns = env.names, env.client("cloudwatch"), env.names.rule("sns-")
    rules = {"alert_events": n.rule("alert-events"), "cw_alarm_alert": n.rule("cw-alarm-alert")}
    for page in env.client("events").get_paginator("list_rules").paginate(EventBusName=n.bus, NamePrefix=sns):
        rules |= {"sns_" + r["Name"].removeprefix(sns): r["Name"] for r in page["Rules"]}
    alarms = {a["AlarmName"]: a for page in cw.get_paginator("describe_alarms").paginate(
        AlarmNames=[n.rule_alarm(k) for k in rules]) for a in page["MetricAlarms"]}
    bad, matched, unjudged = [], [], []
    for key, rule in rules.items():
        metrics = {_dims(m["Dimensions"]) for page in cw.get_paginator("list_metrics").paginate(
            **TRIGGERED_RULES, Dimensions=[{"Name": "RuleName", "Value": rule}]) for m in page["Metrics"]}
        name = n.rule_alarm(key)
        if (alarm := alarms.get(name)) is None:
            bad.append(f"{rule} has no alarm {name}")
        elif (watched := (alarm.get("Namespace"), alarm.get("MetricName"))) != FAILED_INVOCATIONS:
            bad.append(f"{name} watches {' '.join(map(str, watched))}, not {' '.join(FAILED_INVOCATIONS)}")
        elif not metrics:
            unjudged.append(rule)
        elif (dims := _dims(alarm.get("Dimensions", []))) in metrics:
            matched.append(f"{rule} {_show(dims)}")
        else:
            bad.append(f"{rule}: alarm {_show(dims)}, metrics {' or '.join(sorted(map(_show, metrics)))}")
    saw = [*bad, f"{len(matched)} of {len(rules)} rules matched" + (f": {', '.join(matched)}" if matched else "")]
    if unjudged:
        saw.append(f"no TriggeredRules metric yet, not checked: {', '.join(unjudged)}")
    did = (f"ListRules on {n.bus} named {sns}*", f"DescribeAlarms for {len(rules)} rule alarms",
           "ListMetrics AWS/Events TriggeredRules for each rule")
    return Result("rule-dimensions", did, "each rule alarm watches FailedInvocations with the dimensions of its "
                  "rule's TriggeredRules metric", "; ".join(saw), not bad, bool(matched))


def config_index(env: Env) -> Result:
    """aws.md Live Index: the control table's live index holds exactly the
    rendered pipelines' CONFIG rows."""
    n, rendered = env.names, set(pipeline_ids())
    _, control = discover(env.client("lambda"), n)
    live = set(live_configs(env.resource("dynamodb").Table(control)))
    bad = [f"missing {p}" for p in sorted(rendered - live)] + [f"unexpected {p}" for p in sorted(live - rendered)]
    saw = "; ".join(bad) or f"{len(live)} live configs, the rendered pipelines"
    did = (f"read the control table name from {n.environment}-cdr-rollup-hour",
           f"Query {control} index {LIVE_INDEX} for live = CONFIG")
    return Result("config-index", did, f"the {len(rendered)} rendered pipelines on the live index", saw, not bad)


def watchdog_policy(env: Env) -> Result:
    """aws.md IAM table: the watchdog reads control and joblog with no Scan.
    Only the statements that allow Scan are shown, never a whole policy."""
    iam, role = env.client("iam"), env.names.watchdog_role
    policies = {}
    for page in iam.get_paginator("list_role_policies").paginate(RoleName=role):
        for name in page["PolicyNames"]:
            policies[f"inline {name}"] = iam.get_role_policy(RoleName=role, PolicyName=name)["PolicyDocument"]
    for page in iam.get_paginator("list_attached_role_policies").paginate(RoleName=role):
        for p in page["AttachedPolicies"]:
            version = iam.get_policy(PolicyArn=p["PolicyArn"])["Policy"]["DefaultVersionId"]
            policies[f"attached {p['PolicyName']}"] = iam.get_policy_version(
                PolicyArn=p["PolicyArn"], VersionId=version)["PolicyVersion"]["Document"]
    bad = [f"{name} statement {sid} allows {SCAN} through {', '.join(hits)}"
           for name, document in policies.items() for sid, hits in _allowing(document, SCAN)]
    saw = "; ".join(bad) or (f"read {', '.join(policies)}" if policies else f"no policies on {role}")
    return Result("watchdog-policy", (f"read the inline and attached policies of role {role}",),
                  f"no Allow statement matches {SCAN}, counting dynamodb:* and *", saw, bool(policies) and not bad)


def alarm_history(env: Env) -> Result:
    """alerting.md, CloudWatch Alarms: every state change of an Interlock alarm
    reaches the events table as an INFRA_ALARM row carrying the change's time.
    Changes from the last SETTLE_MARGIN, which can still be on their way, and
    changes inside a check window that names the alarm are not checked."""
    if isinstance(found := _since(env, "alarm-history"), Result):
        return found
    (since, shown), n, now = found, env.names, env.now()
    bucket, _ = discover(env.client("lambda"), n)
    windows = read_windows(env.client("s3"), bucket)
    pages = env.client("cloudwatch").get_paginator("describe_alarm_history").paginate(
        AlarmTypes=ALARM_TYPES, HistoryItemType="StateUpdate", StartDate=since, EndDate=now)
    checked, recent, held = [], 0, 0
    for h in (h for page in pages for h in page["AlarmHistoryItems"] if h["AlarmName"].startswith(n.alarm_prefix)):
        if h["Timestamp"] > now - SETTLE_MARGIN:
            recent += 1
        elif holds_alarm(windows, h["AlarmName"], h["Timestamp"]):
            held += 1
        else:
            checked.append(h)
    table = env.resource("dynamodb").Table(n.events_table)
    rows = [e for e in read_events(table, ("INFRASTRUCTURE",), since - timedelta(seconds=1), now)
            if e.type == "INFRA_ALARM"]
    unrecorded, twice = match_transitions(checked, rows)
    saw = [f"{label}: {', '.join(items)}" for label, items in
           (("not recorded", unrecorded), ("recorded more than once", twice)) if items]
    saw.append(f"{len(checked)} transitions checked")
    saw += [f"{count} {why} not checked" for count, why in
            ((recent, f"from the last {SETTLE_MINUTES} minutes"), (held, "in a check window")) if count]
    did = (shown, f"DescribeAlarmHistory StateUpdate items for metric and composite alarms named {n.alarm_prefix}*",
           f"Query {n.events_table} for INFRA_ALARM rows", "read the check windows in the data bucket")
    return Result("alarm-history", did, "one INFRA_ALARM row per alarm state change, at the change's second",
                  "; ".join(saw), not (unrecorded or twice), bool(checked))


def match_transitions(history: Sequence[Mapping], rows: Sequence[Event]) -> tuple[list[str], list[str]]:
    """Pairs each alarm history item with the INFRA_ALARM rows of its alarm and
    new state within ALARM_TIME_TOLERANCE of its time cut to the second.
    Returns the items with no row and those with more than one, as
    '<alarm> at <time>', the second with ' x<rows>'."""
    recorded: dict[tuple[str, str], list[datetime]] = {}
    for e in rows:
        name, _, rest = e.message.partition(": ")
        recorded.setdefault((name, rest.split(" ", 1)[0]), []).append(e.at)
    unrecorded, twice = [], []
    for h in history:
        at = h["Timestamp"].astimezone(UTC).replace(microsecond=0)
        state = json.loads(h["HistoryData"])["newState"]["stateValue"]
        shown = f"{h['AlarmName']} at {at:%Y-%m-%dT%H:%M:%SZ}"
        times = recorded.get((h["AlarmName"], state), [])
        if (count := sum(abs(t - at) <= ALARM_TIME_TOLERANCE for t in times)) == 0:
            unrecorded.append(shown)
        elif count > 1:
            twice.append(f"{shown} x{count}")
    return unrecorded, twice


def read_capacity(env: Env) -> Result:
    """aws.md Live Index: configs load with one Query of the live index, so the
    read stays the same size however many rows the table collects. The last
    hour's read units of the control table and the index are shown for
    information, with no bound."""
    _, control = discover(env.client("lambda"), env.names)
    cw, now, table = env.client("cloudwatch"), env.now(), [{"Name": "TableName", "Value": control}]
    figures = {f"table {control}": table,
               f"index {LIVE_INDEX}": [*table, {"Name": "GlobalSecondaryIndexName", "Value": LIVE_INDEX}]}
    sums = {label: _sum(cw, CONSUMED_READS, dims, now - HOUR, now, CAPACITY_PERIOD) for label, dims in figures.items()}
    saw = ", ".join(f"{label} {'no datapoints' if s is None else f'{s:g} RCU'}" for label, s in sums.items())
    did = (f"read the control table name from {env.names.environment}-cdr-rollup-hour",
           f"GetMetricStatistics {' '.join(CONSUMED_READS)} of the last hour for the table and the index")
    return Result("read-capacity", did, "the figures, shown for information with no bound", f"{saw} in the last hour",
                  True)


def sns_topics(env: Env) -> Result:
    """alerting.md, Paging by Criticality: every level in the mapping has its
    rule, the rule is invoked once per event of SNS_TYPES at its level and none
    failed. Invocations count each target; here each level has one topic.
    Metrics lag the table, so only events older than SETTLE_MARGIN must be
    counted, and more invocations than events pass (CloudWatch can round SINCE
    down). A level with no Invocations datapoint fails when it has settled
    events and is not judged otherwise."""
    if isinstance(found := _since(env, "sns-topics"), Result):
        return found
    (since, shown), n, now, prefix = found, env.names, env.now(), env.names.rule("sns-")
    cw, pages = env.client("cloudwatch"), env.client("events").get_paginator("list_rules")
    rules = {r["Name"] for page in pages.paginate(EventBusName=n.bus, NamePrefix=prefix) for r in page["Rules"]}
    events = read_events(env.resource("dynamodb").Table(n.events_table), (*pipeline_ids(), *EXTRA_KEYS), since, now)
    lines, ok, judged = [], True, True
    for level in sorted(LEVELS):
        sent = [e.at for e in events if e.type in SNS_TYPES and e.criticality == level]
        settled = sum(t <= now - SETTLE_MARGIN for t in sent)
        on_rule = [{"Name": "EventBusName", "Value": n.bus}, {"Name": "RuleName", "Value": prefix + level}]
        if prefix + level not in rules:
            problems, line = [f"no rule {prefix + level}"], f"{level}:"
        elif (invoked := _sum(cw, INVOCATIONS, on_rule, since, now, SINCE_PERIOD)) is None:
            if not settled:
                judged = False
                lines.append(f"{level}: no Invocations datapoints and no settled events, not judged")
                continue
            problems, line = [f"rule never invoked, {settled} settled events"], f"{level}:"
        else:
            failed = _sum(cw, FAILED_INVOCATIONS, on_rule, since, now, SINCE_PERIOD) or 0
            problems = [p for p, wrong in (("fewer invocations than settled events", invoked < settled),
                                           ("failed invocations", failed > 0)) if wrong]
            line = f"{level}: {invoked:g} invocations, {len(sent)} events ({settled} settled), {failed:g} failed"
        ok = ok and not problems
        lines.append(line + (f" FAILED: {', '.join(problems)}" if problems else ""))
    did = (shown, f"ListRules on {n.bus} named {prefix}*", f"Query {n.events_table} from SINCE",
           f"GetMetricStatistics {' '.join(INVOCATIONS)} and FailedInvocations of each rule")
    expected = (f"a rule for each of {', '.join(sorted(LEVELS))}, invoked at least once per event of the "
                f"{len(SNS_TYPES)} paging types older than {SETTLE_MINUTES} minutes, and no failed invocation")
    return Result("sns-topics", did, expected, "; ".join(lines), ok, judged)


def allows(policy: Mapping[str, object], action: str) -> bool:
    """Whether an Allow statement matches the action. Resources and
    conditions are not read, so a scoped grant still counts."""
    return bool(_allowing(policy, action))


def _allowing(policy: Mapping[str, object], action: str) -> list[tuple[str, list[str]]]:
    """(Sid, or #n when it has none; the patterns that matched) per Allow statement matching the action."""
    statements = policy.get("Statement", [])
    out = []
    for i, s in enumerate([statements] if isinstance(statements, Mapping) else statements):
        if s.get("Effect") != "Allow":
            continue
        sid = s.get("Sid") or f"#{i + 1}"
        if "NotAction" in s:
            if not _matching(s["NotAction"], action):
                out.append((sid, ["NotAction"]))
        elif hits := _matching(s.get("Action", []), action):
            out.append((sid, hits))
    return out


def _matching(patterns: str | Sequence[str], action: str) -> list[str]:
    """IAM action patterns are case insensitive, with * and ? wildcards."""
    patterns = [patterns] if isinstance(patterns, str) else patterns
    return [p for p in patterns if fnmatchcase(action.lower(), p.lower())]


def _dims(dimensions: Sequence[Mapping[str, str]]) -> frozenset[tuple[str, str]]:
    return frozenset((d["Name"], d["Value"]) for d in dimensions)


def _show(dims: frozenset[tuple[str, str]]) -> str:
    return "{" + " ".join(f"{k}={v}" for k, v in sorted(dims)) + "}"


def _since(env: Env, name: str) -> tuple[datetime, str] | Result:
    """SINCE and a line showing it, or a Result not judged when the events
    table is empty, so checks that need no SINCE run on a new stack."""
    table = env.names.events_table
    since, source = resolve_since(env.since, env.resource("dynamodb").Table(table), (*pipeline_ids(), *EXTRA_KEYS))
    if since is None:
        return Result(name, (f"Query {table} for its earliest event",), "events since SINCE",
                      f"no events in {table}, nothing to judge", True, False)
    return since, f"SINCE {since:%Y-%m-%dT%H:%M:%SZ} ({source})"


def _sum(cw, metric: tuple[str, str], dims: list[dict[str, str]], start: datetime, end: datetime,
         period: int) -> float | None:
    """The metric's Sum from start to end, or None when CloudWatch has no datapoint."""
    points = cw.get_metric_statistics(Namespace=metric[0], MetricName=metric[1], Dimensions=dims, StartTime=start,
                                      EndTime=end, Period=period, Statistics=["Sum"])["Datapoints"]
    return sum(p["Sum"] for p in points) if points else None
