"""Resource names of the deployed stack, from the environment name alone."""
from dataclasses import dataclass

from pipelines.render import ENVIRONMENT_RE
from pipelines.timing import FEEDS, TIMINGS


@dataclass(frozen=True)
class Names:
    environment: str
    events_table: str
    control_table: str

    # Names from Interlock's deploy/terraform at INTERLOCK_REF.
    @property
    def bus(self) -> str:
        return f"{self.environment}-interlock-events"  # eventbridge.tf:2

    @property
    def watchdog_role(self) -> str:
        return f"{self.environment}-interlock-watchdog"  # lambda.tf:54

    @property
    def alarm_prefix(self) -> str:
        """Every Interlock alarm's name starts with it (cloudwatch.tf:63-190, eventbridge.tf:211)."""
        return f"{self.environment}-interlock-"

    @property
    def alert_dispatcher(self) -> str:
        return f"{self.environment}-interlock-alert-dispatcher"  # lambda.tf:111

    @property
    def alert_queue(self) -> str:
        return f"{self.environment}-interlock-alerts"  # alerting.tf:21

    @property
    def alert_dlq(self) -> str:
        return f"{self.environment}-interlock-alert-dlq"  # alerting.tf:12

    @property
    def watchdog_rule(self) -> str:
        return f"{self.environment}-interlock-watchdog"  # eventbridge.tf:13

    @property
    def heartbeat_alarm(self) -> str:
        return f"{self.environment}-interlock-watchdog-heartbeat"  # cloudwatch.tf:190

    @property
    def event_sink(self) -> str:
        return f"{self.environment}-interlock-event-sink"  # lambda.tf:85, EVENTS_TABLE at lambda.tf:98

    @property
    def event_sink_dlq(self) -> str:
        return f"{self.environment}-interlock-event-sink-dlq"  # lambda.tf:610, its failure destination at lambda.tf:624

    def dlq_alarm(self, key: str) -> str:
        """A DLQ's depth alarm (cloudwatch.tf:113): key is sr_control, sr_joblog,
        alert or event_sink (cloudwatch.tf:18-23), and from Interlock v0.12.0
        sla_schedule or sink_delivery."""
        return f"{self.environment}-interlock-dlq-{key}-depth"

    def errors_alarm(self, key: str) -> str:
        """A Lambda function's Errors alarm (cloudwatch.tf:63): key is stream_router,
        orchestrator, sla_monitor, watchdog, event_sink or alert_dispatcher (cloudwatch.tf:8-15)."""
        return f"{self.environment}-interlock-{key}-errors"

    def component_alarm(self, key: str) -> str:
        """A component's composite alarm, from Interlock v0.12.0 the only one of
        its members' alarms to notify: key is stream, execution, watchdog or
        alerting."""
        return f"{self.environment}-interlock-component-{key}"

    def rule(self, suffix: str) -> str:
        """alert-events, cw-alarm-alert, sns-<level> (eventbridge.tf:69, 253, 163)."""
        return f"{self.environment}-interlock-{suffix}"

    def rule_alarm(self, key: str) -> str:
        """The FailedInvocations alarm of an alert rule (cloudwatch.tf:163): key
        is alert_events, cw_alarm_alert or sns_<level> (cloudwatch.tf:27-41)."""
        return f"{self.environment}-interlock-rule-{key}-failed-invocations"


def names(environment: str) -> Names:
    if not ENVIRONMENT_RE.fullmatch(environment):
        raise ValueError(f"environment {environment!r} must be lowercase letters, digits and -, starting with a letter")
    return Names(environment, f"{environment}-interlock-events", f"{environment}-interlock-control")


def pipeline_ids() -> tuple[str, ...]:
    """<template>-<feed>, as render.py names the pipelines."""
    return tuple(f"{template}-{feed}" for template in TIMINGS for feed in FEEDS)


def discover(lambda_client, n: Names) -> tuple[str, str]:
    """(bucket, control table) from the hourly rollup's variables; no other
    value of its environment is kept or shown."""
    function = f"{n.environment}-cdr-rollup-hour"
    variables = lambda_client.get_function_configuration(FunctionName=function).get("Environment", {})
    variables = variables.get("Variables", {})
    if missing := [v for v in ("S3_BUCKET", "INTERLOCK_CONTROL_TABLE") if not variables.get(v)]:
        raise ValueError(f"{function} has no {missing[0]} variable")
    return variables["S3_BUCKET"], variables["INTERLOCK_CONTROL_TABLE"]
