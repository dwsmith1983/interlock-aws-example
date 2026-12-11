"""Check event-sink-dlq against moto. moto runs no async invoke, so the tick
puts the failed records on the DLQ and moves the alarm, and Invoke is answered
at the client without running anything."""
import json
from dataclasses import replace
from types import SimpleNamespace

import boto3
import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

from harness import changing as ch
from harness.tests.test_changing import CLOSED, START, Clock, env, objects, url
from harness.tests.test_readonly import TRUST
from harness.windows import OPEN_KEY, Window

SINK, DLQ, ALARM = "dev-interlock-event-sink", "dev-interlock-event-sink-dlq", "dev-interlock-dlq-event_sink-depth"
VARIABLES = {"EVENTS_TABLE": "dev-interlock-events", "OTHER": "kept value"}
MISSING = {**VARIABLES, "EVENTS_TABLE": "dev-interlock-events-harness-missing"}
ERRORS = "dev-interlock-event_sink-errors"
ARN = f"arn:aws:lambda:us-east-1:123456789012:function:{SINK}:$LATEST"
HIDDEN = ("event body text", "requested resource not found", "kept value")


def failed(n, arn=ARN, condition="RetriesExhausted"):
    """Lambda's record of an event-sink invoke that failed every try."""
    return json.dumps({
        "version": "1.0", "requestContext": {"requestId": f"r{n}", "functionArn": arn, "condition": condition},
        "requestPayload": payload(n), "responsePayload": {"errorMessage": "requested resource not found"}})


def payload(n):
    return {"detail-type": "JOB_COMPLETED", "id": f"event-{n}", "detail": {"note": "event body text"}}


TWO = (failed(1), failed(2))


def variables():
    return boto3.client("lambda").get_function_configuration(FunctionName=SINK)["Environment"]["Variables"]


def depth():
    attributes = boto3.client("sqs").get_queue_attributes(QueueUrl=url(DLQ), AttributeNames=list(ch.QUEUED))
    return sum(int(v) for v in attributes["Attributes"].values())


def alarm_state():
    return boto3.client("cloudwatch").describe_alarms(AlarmNames=[ALARM])["MetricAlarms"][0]["StateValue"]


def sink(clock, bodies=TWO, at=3, alarming=True, clears=True):
    """The event-sink's failure destination and the DLQ alarm as a tick: at
    the at-th sleep while EVENTS_TABLE names the missing table, the bodies
    land on the DLQ; the alarm follows the DLQ depth unless alarming is off,
    and stays in ALARM on an empty DLQ when clears is off."""
    def tick():
        if variables()["EVENTS_TABLE"] == MISSING["EVENTS_TABLE"] and len(clock.slept) == at:
            for body in bodies:
                boto3.client("sqs").send_message(QueueUrl=url(DLQ), MessageBody=body)
        if alarming and (clears or depth()):
            boto3.client("cloudwatch").set_alarm_state(AlarmName=ALARM, StateValue="ALARM" if depth() else "OK",
                                                       StateReason="depth")
    return tick


def invoking(invoked, calls, error=None):
    """A client factory whose Invoke answers at the client, with FunctionError
    error when given, or raises error when it is an exception; invoked gets (InvocationType, payload) of each, calls the
    name of every Lambda and SQS operation."""
    def answer(params, **kw):
        calls.append("Invoke")
        invoked.append((params["headers"].get("X-Amz-Invocation-Type"), json.loads(params["body"])))
        if isinstance(error, Exception):
            raise error
        return SimpleNamespace(status_code=200), {"StatusCode": 200, **({"FunctionError": error} if error else {})}

    def client(service):
        c = boto3.client(service)
        if service in ("lambda", "sqs"):
            c.meta.events.register(f"before-call.{service}", lambda model, **kw: calls.append(model.name))
        if service == "lambda":
            c.meta.events.register("before-call.lambda.Invoke", answer)
        return c
    return client


@pytest.fixture
def stack(aws, monkeypatch):
    """The rollup function naming the bucket, the bucket, the event-sink, the events table, the DLQ and its alarm."""
    monkeypatch.setattr(ch, "RECEIVE_WAIT", 0)  # moto waits out a long poll in real time
    session = boto3.Session()  # moto shows no RevisionId, which Lambda always returns: its update time stands in
    session.events.register("after-call.lambda.GetFunctionConfiguration",
                            lambda parsed, **kw: parsed.setdefault("RevisionId", parsed["LastModified"]))
    monkeypatch.setattr(boto3, "DEFAULT_SESSION", session)
    role = boto3.client("iam").create_role(RoleName="r", AssumeRolePolicyDocument=json.dumps(TRUST))["Role"]["Arn"]
    rollup = {"S3_BUCKET": "data", "INTERLOCK_CONTROL_TABLE": "dev-interlock-control"}
    for name, variables in (("dev-cdr-rollup-hour", rollup), (SINK, VARIABLES)):
        boto3.client("lambda").create_function(FunctionName=name, Runtime="python3.12", Role=role, Handler="h.h",
                                               Code={"ZipFile": b"not run"}, Environment={"Variables": variables})
    boto3.client("s3").create_bucket(Bucket="data")
    boto3.client("sqs").create_queue(QueueName=DLQ)
    boto3.resource("dynamodb").create_table(
        TableName="dev-interlock-events", BillingMode="PAY_PER_REQUEST",
        KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
        AttributeDefinitions=[{"AttributeName": n, "AttributeType": "S"} for n in ("PK", "SK")])
    cw = boto3.client("cloudwatch")
    cw.put_metric_alarm(AlarmName=ALARM, MetricName="ApproximateNumberOfMessagesVisible", Namespace="AWS/SQS",
                        ComparisonOperator="GreaterThanOrEqualToThreshold", EvaluationPeriods=1, Period=300,
                        Statistic="Sum", Threshold=1)
    cw.set_alarm_state(AlarmName=ALARM, StateValue="OK", StateReason="empty")
    return Clock()


def run(clock, error=None):
    invoked, calls = [], []
    r = ch.event_sink_dlq(replace(env(clock), client=invoking(invoked, calls, error)))
    return r, invoked, [c for c in calls if c in ("Invoke", "DeleteMessage", "UpdateFunctionConfiguration")]


def in_progress():
    """A client factory whose GetFunctionConfiguration shows an update in progress."""
    def client(service):
        c = boto3.client(service)
        c.meta.events.register("after-call.lambda.GetFunctionConfiguration",
                               lambda parsed, **kw: parsed.update(LastUpdateStatus="InProgress"))
        return c
    return client


@pytest.mark.parametrize(("arrange", "refusal"), [
    (lambda: boto3.client("sqs").send_message(QueueUrl=url(DLQ), MessageBody=failed(1)),
     "^dev-interlock-event-sink-dlq holds 1 message already; replay or remove what is there first$"),
    (lambda: boto3.client("lambda").update_function_configuration(
        FunctionName=SINK, Environment={"Variables": {**VARIABLES, "EVENTS_TABLE": "gone"}}),
     "^the EVENTS_TABLE of dev-interlock-event-sink names no existing table$")])
def test_sink_refuses_before_any_change(stack, arrange, refusal):
    arrange()
    before, invoked, calls = variables(), [], []
    with pytest.raises(ValueError, match=refusal):
        ch.event_sink_dlq(replace(env(stack), client=invoking(invoked, calls)))
    assert variables() == before and objects() == {}
    assert "UpdateFunctionConfiguration" not in calls


def test_sink_refuses_while_an_update_is_in_progress(stack):
    with pytest.raises(ValueError, match="^dev-interlock-event-sink has LastUpdateStatus InProgress, not "
                                         "Successful; run the check once its update is done$"):
        ch.event_sink_dlq(replace(env(stack), client=in_progress()))
    assert variables() == VARIABLES and objects() == {}


def test_sink_records_only_events_table_and_keeps_the_other_variables(stack):
    base, seen = sink(stack), []
    stack.tick = lambda: (seen.append((objects(), variables())), base())
    r, _, calls = run(stack)
    assert r.ok, r.saw
    opened = Window(ch.SINK, START, None, None, (ALARM, ERRORS)).to_json()
    assert seen[0] == ({OPEN_KEY: {**opened, "prior": {"events_table": "dev-interlock-events"}}}, MISSING)
    assert variables() == VARIABLES and calls.count("UpdateFunctionConfiguration") == 2
    assert list(objects()) == [f"{CLOSED}event-sink-dlq.json"]


def test_sink_replays_each_failed_event_and_deletes_it_after_a_clean_invoke(stack):
    stack.tick = sink(stack)
    r, invoked, calls = run(stack)
    assert r.ok and r.judged, r.saw
    assert r.saw == (f"2 messages on {DLQ} 0:03:00 after the change; {ALARM} went to ALARM; replayed and deleted 2; "
                     f"{DLQ} empty on two reads a minute apart; {ALARM} back to OK")
    assert sorted(invoked, key=lambda i: i[1]["id"]) == [("RequestResponse", payload(1)), ("RequestResponse", payload(2))]
    assert calls == ["UpdateFunctionConfiguration"] * 2 + ["Invoke", "DeleteMessage"] * 2
    assert depth() == 0 and alarm_state() == "OK" and stack.slept == [60] * 4


def test_sink_with_no_message_restores_and_is_not_judged_after_70_minutes(stack):
    stack.tick = sink(stack, bodies=())
    r, invoked, _ = run(stack)
    assert r.ok and not r.judged and r.saw == "no event arrived in the window; EVENTS_TABLE is put back"
    assert variables() == VARIABLES and invoked == [] and stack.slept == [60] * 70
    assert list(objects()) == [f"{CLOSED}event-sink-dlq.json"]


def test_sink_leaves_a_message_whose_replay_returns_a_function_error_and_fails(stack):
    stack.tick = sink(stack, bodies=(failed(1),))
    r, invoked, calls = run(stack, error="Unhandled")
    assert not r.ok
    assert "replayed and deleted 0, 1 failed (FunctionError or an invoke error) and left" in r.saw
    assert len(invoked) == 1 and "DeleteMessage" not in calls and depth() == 1
    assert variables() == VARIABLES and stack.slept == [60] * 3


@pytest.mark.parametrize("other", [failed(2, arn=ARN.replace(SINK, "dev-interlock-watchdog")),
                                   failed(2, condition="EventAgeExceeded"), "not a record"])
def test_sink_leaves_and_reports_a_message_from_another_function_or_condition(stack, other):
    stack.tick = sink(stack, bodies=(failed(1), other))
    r, invoked, _ = run(stack)
    assert not r.ok
    assert "replayed and deleted 1, 1 from another function or condition left" in r.saw
    assert invoked == [("RequestResponse", payload(1))] and depth() == 1


def test_sink_fails_after_the_replay_when_the_alarm_does_not_go_to_alarm(stack):
    stack.tick = sink(stack, alarming=False)
    r, invoked, _ = run(stack)
    assert not r.ok
    assert r.saw == (f"2 messages on {DLQ} 0:03:00 after the change; {ALARM} not in ALARM within 0:15:00; "
                     f"replayed and deleted 2; {DLQ} empty on two reads a minute apart; {ALARM} back to OK")
    assert len(invoked) == 2 and depth() == 0 and stack.slept == [60] * 19


def test_sink_never_shows_message_bodies_payloads_or_other_variables(stack):
    base, seen = sink(stack, bodies=(failed(1), failed(2, condition="EventAgeExceeded"))), []
    stack.tick = lambda: (seen.append(objects()), base())
    r, _, _ = run(stack)
    text = repr(r) + json.dumps(seen) + json.dumps(objects())
    assert OPEN_KEY in json.dumps(seen)
    assert not [v for v in HIDDEN if v in text]


def test_check_restore_puts_the_events_table_back_from_the_marker_alone(stack):
    boto3.client("lambda").update_function_configuration(FunctionName=SINK, Environment={"Variables": MISSING})
    opened = Window(ch.SINK, START, None, None, (ALARM,))
    boto3.client("s3").put_object(Bucket="data", Key=OPEN_KEY, Body=json.dumps(
        {**opened.to_json(), "prior": {"events_table": "dev-interlock-events"}}))
    assert ch.restore_open(env(stack)).ok
    assert variables() == VARIABLES and list(objects()) == [f"{CLOSED}event-sink-dlq.json"]


@pytest.mark.parametrize("recorded", ["", 3, MISSING["EVENTS_TABLE"]])
def test_check_restore_refuses_a_recorded_value_that_is_not_the_table(stack, recorded):
    boto3.client("lambda").update_function_configuration(FunctionName=SINK, Environment={"Variables": MISSING})
    opened = Window(ch.SINK, START, None, None, (ALARM,))
    boto3.client("s3").put_object(Bucket="data", Key=OPEN_KEY, Body=json.dumps(
        {**opened.to_json(), "prior": {"events_table": recorded}}))
    with pytest.raises(ch.RestoreFailed, match="restoring event-sink-dlq failed"):
        ch.restore_open(env(stack))
    assert variables() == MISSING and list(objects()) == [OPEN_KEY]


def test_check_restore_changes_nothing_when_the_variables_cannot_be_read(stack):
    boto3.client("lambda").update_function_configuration(FunctionName=SINK, Environment={"Variables": MISSING})
    opened = Window(ch.SINK, START, None, None, (ALARM,))
    boto3.client("s3").put_object(Bucket="data", Key=OPEN_KEY, Body=json.dumps(
        {**opened.to_json(), "prior": {"events_table": "dev-interlock-events"}}))

    def client(service):  # an Environment Error in place of the variables, as when they cannot be decrypted
        c = boto3.client(service)
        c.meta.events.register("after-call.lambda.GetFunctionConfiguration", lambda parsed, **kw: parsed.update(
            Environment={"Error": {"ErrorCode": "AccessDeniedException"}}) if parsed["FunctionName"] == SINK else None)
        return c

    with pytest.raises(ch.RestoreFailed, match="restoring event-sink-dlq failed"):
        ch.restore_open(replace(env(stack), client=client))
    assert variables() == MISSING and list(objects()) == [OPEN_KEY]


@pytest.mark.parametrize("error", [ClientError({"Error": {"Code": "TooManyRequestsException"}}, "Invoke"),
                                   EndpointConnectionError(endpoint_url="https://lambda.example")])
def test_sink_counts_an_invoke_error_as_failed_and_leaves_the_message(stack, error):
    stack.tick = sink(stack, bodies=(failed(1),))
    r, invoked, calls = run(stack, error=error)
    assert not r.ok
    assert "replayed and deleted 0, 1 failed (FunctionError or an invoke error) and left" in r.saw
    assert len(invoked) == 1 and "DeleteMessage" not in calls and depth() == 1


def test_sink_fails_when_the_dlq_is_not_empty_after_the_replay(stack):
    base = sink(stack)

    def tick():
        base()
        if len(stack.slept) == 4:  # a late record, after the replay
            boto3.client("sqs").send_message(QueueUrl=url(DLQ), MessageBody=failed(9))

    stack.tick = tick
    r, _, _ = run(stack)
    assert not r.ok
    assert r.saw.endswith(f"replayed and deleted 2; {DLQ} not empty on two reads in a row within 0:15:00 (last read 1)")
    assert stack.slept == [60] * 18


def test_sink_fails_when_the_alarm_does_not_go_back_to_ok(stack):
    stack.tick = sink(stack, clears=False)
    r, _, _ = run(stack)
    assert not r.ok and r.saw.endswith(f"{DLQ} empty on two reads a minute apart; {ALARM} not OK within 0:15:00")
    assert stack.slept == [60] * 19


def test_sink_stopped_during_the_hold_puts_the_table_back_and_replays_nothing(stack):
    base, invoked, calls = sink(stack), [], []

    def tick():
        base()
        if len(stack.slept) == 2:
            raise KeyboardInterrupt

    stack.tick = tick
    with pytest.raises(KeyboardInterrupt):
        ch.event_sink_dlq(replace(env(stack), client=invoking(invoked, calls)))
    assert variables() == VARIABLES and list(objects()) == [f"{CLOSED}event-sink-dlq.json"]
    assert not {"Invoke", "ReceiveMessage", "DeleteMessage"} & set(calls)


def test_sink_updates_against_the_revision_it_read(stack):
    sent = []

    def client(service):
        c = boto3.client(service)
        c.meta.events.register("before-parameter-build.lambda.UpdateFunctionConfiguration",
                               lambda params, **kw: sent.append(params.get("RevisionId")))
        return c

    read = boto3.client("lambda").get_function_configuration(FunctionName=SINK)["RevisionId"]
    stack.tick = sink(stack, bodies=())
    ch.event_sink_dlq(replace(env(stack), client=client))
    assert sent[0] == read and None not in sent and len(sent) == 2


def restore_over(live):
    boto3.client("lambda").update_function_configuration(
        FunctionName=SINK, Environment={"Variables": {**VARIABLES, "EVENTS_TABLE": live}})
    opened = Window(ch.SINK, START, None, None, (ALARM, ERRORS))
    boto3.client("s3").put_object(Bucket="data", Key=OPEN_KEY, Body=json.dumps(
        {**opened.to_json(), "prior": {"events_table": "dev-interlock-events"}}))


def test_check_restore_changes_nothing_when_the_table_is_already_back(stack):
    restore_over("dev-interlock-events")
    calls = []
    assert ch.restore_open(replace(env(stack), client=invoking([], calls))).ok
    assert "UpdateFunctionConfiguration" not in calls and variables() == VARIABLES
    assert list(objects()) == [f"{CLOSED}event-sink-dlq.json"]


def test_check_restore_refuses_when_the_table_is_neither_recorded_nor_missing(stack):
    restore_over("another-table")
    with pytest.raises(ch.RestoreFailed, match="restoring event-sink-dlq failed"):
        ch.restore_open(env(stack))
    assert variables()["EVENTS_TABLE"] == "another-table" and list(objects()) == [OPEN_KEY]
