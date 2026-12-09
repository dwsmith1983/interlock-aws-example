"""Read-only live checks. Each makes read calls only and returns a Result;
the expected outcome comes from Interlock's docs at INTERLOCK_REF."""
from collections.abc import Mapping, Sequence
from fnmatch import fnmatchcase

from harness.control import LIVE_INDEX, live_configs
from harness.env import Env, Result
from harness.stack import discover, pipeline_ids

SCAN = "dynamodb:Scan"
TRIGGERED_RULES = {"Namespace": "AWS/Events", "MetricName": "TriggeredRules"}
FAILED_INVOCATIONS = ("AWS/Events", "FailedInvocations")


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
