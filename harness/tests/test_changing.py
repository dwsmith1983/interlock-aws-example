"""The check window, its markers and restore, and check throttled-alerts, against moto."""
import json
import os
import signal
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import boto3
import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

import harness.check as hc
from harness import changing as ch
from harness.env import Env, Result
from harness.stack import names
from harness.tests.test_readonly import TRUST
from harness.windows import CLOSED_PREFIX, OPEN_KEY, Window

START = datetime(2026, 12, 9, 4, tzinfo=UTC)
CLOSED = f"{CLOSED_PREFIX}1796788800000-"  # START in epoch ms
FN = "dev-interlock-alert-dispatcher"
ALERTS, DLQ, ALARM = "dev-interlock-alerts", "dev-interlock-alert-dlq", "dev-interlock-dlq-alert-depth"
SECRETS = {"SLACK_BOT_TOKEN": "xoxb-not-a-real-token", "SLACK_CHANNEL_ID": "C0000000000"}
BODY = '{"detail-type": "SLA_BREACH", "note": "alert body text"}'
HOLD, DRAINED = [30] * 9, [60] * 2  # an alert at the first read, then 4 minutes; two empty reads after the restore
STOPPED = "stopped; if a check window is still open, run make check-restore CONFIRM=1"
UNREACHABLE = EndpointConnectionError(endpoint_url="https://s3.example")


class Clock:
    """Each sleep moves now on, then lets the stack act."""

    def __init__(self, tick=lambda: None):
        self.t, self.slept, self.tick = START, [], tick

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.t += timedelta(seconds=seconds)
        self.tick()


def env(clock):
    return Env(names("dev"), "us-east-1", boto3.client, boto3.resource, clock.now, clock.sleep)


def recording(calls, event="before-call"):
    """A client factory whose clients add the operation name of each call
    matching event to calls."""
    def client(service):
        c = boto3.client(service)
        c.meta.events.register(event, lambda model, **kw: calls.append(model.name))
        return c
    return client


def failing(operation, error, when=lambda params: True):
    """A client factory whose clients raise error before a call of operation
    ("<service>.<Operation>") whose parameters pass when."""
    def fail(params, **kw):
        if when(params):
            raise error

    def client(service):
        c = boto3.client(service)
        c.meta.events.register(f"before-parameter-build.{operation}", fail)
        return c
    return client


def url(name):
    return boto3.client("sqs").get_queue_url(QueueName=name)["QueueUrl"]


def reserved():
    return boto3.client("lambda").get_function_concurrency(FunctionName=FN).get("ReservedConcurrentExecutions")


def send_alert(queue=ALERTS):
    boto3.client("sqs").send_message(QueueUrl=url(queue), MessageBody=BODY)


def mapping(stack, throttled="takes", delivers=True):
    """The dispatcher's queue mapping, cut down, as a tick. An alert arrives at
    the first sleep. While the dispatcher is at 0 the mapping takes each alert
    (not visible), leaves it visible (waits), or takes it and then drops it
    (loses); once the concurrency is back it delivers every alert."""
    sqs, handles = boto3.client("sqs"), []

    def take():
        handles.extend(m["ReceiptHandle"] for m in sqs.receive_message(
            QueueUrl=url(ALERTS), MaxNumberOfMessages=10, VisibilityTimeout=3600).get("Messages", []))

    def drop():
        while handles:
            sqs.delete_message(QueueUrl=url(ALERTS), ReceiptHandle=handles.pop())

    def tick():
        if len(stack.slept) == 1:
            send_alert()
        if reserved() != 0:
            if delivers:
                take()
                drop()
        elif throttled != "waits":
            take()
            if throttled == "loses" and len(stack.slept) > 1:
                drop()
    return tick


def objects():
    s3 = boto3.client("s3")
    return {o["Key"]: json.loads(s3.get_object(Bucket="data", Key=o["Key"])["Body"].read())
            for o in s3.list_objects_v2(Bucket="data").get("Contents", [])}


@pytest.fixture
def stack(aws):
    """The rollup function naming the bucket, the dispatcher, the bucket and the alert queues."""
    role = boto3.client("iam").create_role(RoleName="r", AssumeRolePolicyDocument=json.dumps(TRUST))["Role"]["Arn"]
    rollup = {"S3_BUCKET": "data", "INTERLOCK_CONTROL_TABLE": "dev-interlock-control"}
    for name, variables in (("dev-cdr-rollup-hour", rollup), (FN, SECRETS)):
        boto3.client("lambda").create_function(FunctionName=name, Runtime="python3.12", Role=role, Handler="h.h",
                                               Code={"ZipFile": b"not run"}, Environment={"Variables": variables})
    boto3.client("s3").create_bucket(Bucket="data")
    for name in (ALERTS, DLQ):
        boto3.client("sqs").create_queue(QueueName=name)
    return Clock()


@pytest.fixture
def probe(monkeypatch):
    """A check named probe whose restore records the prior state it is given."""
    restored = []
    monkeypatch.setitem(ch.RESTORERS, "probe", lambda env, prior: restored.append(dict(prior)))
    return restored


@pytest.fixture
def sigterm():
    """A SIGTERM handler that fails the test, in place of the default that would end pytest."""
    def outside(signum, frame):
        raise AssertionError("SIGTERM reached the handler from outside the window")
    previous = signal.signal(signal.SIGTERM, outside)
    yield outside
    signal.signal(signal.SIGTERM, previous)


def returns(e):
    """A changing check named probe that opens its window and passes."""
    with ch.window(e, "probe", lambda: {"reserved": 3}):
        return Result("probe", (), "", "", True)


def main_with(monkeypatch, e, check):
    """check.main running check as the changing check probe, on env e."""
    monkeypatch.setattr(hc, "CHANGING", {"probe": check})
    monkeypatch.setattr(hc, "make_env", lambda environment: e)
    return hc.main(["probe", "--environment", "dev", "--confirm"])


def test_window_writes_the_open_marker_before_the_body_runs(stack, probe):
    opened = Window("probe", START, None, ("hourly-cdr-nyc",), (ALARM,)).to_json()

    def record():  # holding the lock, before the prior state is written
        assert objects() == {OPEN_KEY: {**opened, "prior": None}}
        return {"reserved": 3}

    with ch.window(env(stack), "probe", record, pipelines=("hourly-cdr-nyc",), alarms=(ALARM,)) as prior:
        assert prior == {"reserved": 3}
        assert objects() == {OPEN_KEY: {**opened, "prior": {"reserved": 3}}}
        assert probe == []
    assert probe == [{"reserved": 3}]


def test_window_releases_the_lock_when_recording_fails(stack, probe):
    def record():
        raise ValueError("already changed")

    with pytest.raises(ValueError, match="already changed"), ch.window(env(stack), "probe", record):
        pytest.fail("the body ran")
    assert objects() == {} and probe == []


def closes_after(clock, probe, body):
    """Runs body in a window five minutes long; returns what it raised once the window is restored and closed."""
    with pytest.raises(BaseException) as raised, ch.window(env(clock), "probe", lambda: {"reserved": None}):
        clock.t += timedelta(minutes=5)
        body()
    assert probe == [{"reserved": None}]
    closed = Window("probe", START, START + timedelta(minutes=5), (), ()).to_json()
    assert objects() == {f"{CLOSED}probe.json": closed}
    return raised.value


def test_window_restores_and_closes_the_marker_when_the_body_raises(stack, probe):
    def body():
        raise RuntimeError("check failed")
    assert isinstance(closes_after(stack, probe, body), RuntimeError)


def test_window_restores_on_keyboard_interrupt(stack, probe):
    def body():
        raise KeyboardInterrupt
    assert isinstance(closes_after(stack, probe, body), KeyboardInterrupt)


def test_window_restores_on_sigterm(stack, probe, sigterm):
    assert isinstance(closes_after(stack, probe, lambda: os.kill(os.getpid(), signal.SIGTERM)), KeyboardInterrupt)
    assert signal.getsignal(signal.SIGTERM) is sigterm


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
def test_window_ignores_signals_during_the_restore(stack, monkeypatch, sigterm, signum):
    on_sigint = signal.getsignal(signal.SIGINT)
    monkeypatch.setitem(ch.RESTORERS, "probe", lambda env, prior: os.kill(os.getpid(), signum))
    with ch.window(env(stack), "probe", dict):
        pass
    assert list(objects()) == [f"{CLOSED}probe.json"]
    assert signal.getsignal(signal.SIGINT) is on_sigint and signal.getsignal(signal.SIGTERM) is sigterm


def test_second_check_is_refused_while_a_marker_is_open(stack, probe, monkeypatch, capsys):
    with ch.window(env(stack), "probe", lambda: {"reserved": 1}):
        held = objects()
        with pytest.raises(ch.CheckOpen):
            returns(env(stack))
        assert objects() == held
        assert main_with(monkeypatch, env(stack), returns) == 2
        assert "a check window is open" in capsys.readouterr().err
    assert probe == [{"reserved": 1}]


def test_failed_restore_keeps_the_open_marker_and_exits_1(stack, monkeypatch, capsys):
    def fails(env, prior):
        raise ClientError({"Error": {"Code": "AccessDenied", "Message": SECRETS["SLACK_BOT_TOKEN"]}},
                          "PutFunctionConcurrency")
    monkeypatch.setitem(ch.RESTORERS, "probe", fails)
    assert main_with(monkeypatch, env(stack), returns) == 1
    err = capsys.readouterr().err
    assert "PutFunctionConcurrency AccessDenied" in err and "make check-restore" in err
    assert SECRETS["SLACK_BOT_TOKEN"] not in err
    assert list(objects()) == [OPEN_KEY]


@pytest.mark.parametrize(("operation", "error"), [
    ("s3.DeleteObject", ClientError({"Error": {"Code": "AccessDenied"}}, "DeleteObject")),
    ("s3.PutObject", KeyboardInterrupt), ("s3.DeleteObject", UNREACHABLE)])
def test_failed_close_after_the_restore_says_the_window_is_still_open_and_exits_1(stack, probe, monkeypatch, capsys,
                                                                                  operation, error):
    client = failing(operation, error, lambda p: operation == "s3.DeleteObject" or p["Key"].startswith(CLOSED_PREFIX))
    assert main_with(monkeypatch, replace(env(stack), client=client), returns) == 1
    assert "probe is put back, but its window is still open; run make check-restore CONFIRM=1" in capsys.readouterr().err
    assert probe == [{"reserved": 3}] and OPEN_KEY in objects()


def test_lock_is_reported_held_when_letting_it_go_fails_after_a_refused_record(stack, probe):
    def record():
        raise ValueError("refused")

    e = replace(env(stack), client=failing("s3.DeleteObject", UNREACHABLE))
    with pytest.raises(ch.RestoreFailed, match="probe changed nothing, but its lock is still held"), \
            ch.window(e, "probe", record):
        pytest.fail("the body ran")
    assert list(objects()) == [OPEN_KEY] and probe == []


def test_ctrl_c_inside_a_window_says_it_is_put_back_and_exits_130(stack, probe, monkeypatch, capsys):
    def stopped(e):
        with ch.window(e, "probe", lambda: {"reserved": 3}):
            raise KeyboardInterrupt

    assert main_with(monkeypatch, env(stack), stopped) == 130
    assert capsys.readouterr().err.splitlines() == ["stopped; probe is put back and its window closed", STOPPED]
    assert probe == [{"reserved": 3}] and list(objects()) == [f"{CLOSED}probe.json"]


def test_ctrl_c_before_the_window_opens_claims_no_put_back(stack, monkeypatch, capsys):
    def stopped(e):
        raise KeyboardInterrupt

    assert main_with(monkeypatch, env(stack), stopped) == 130
    assert capsys.readouterr().err.splitlines() == [STOPPED]


@pytest.mark.parametrize("operation", ["lambda.GetFunctionConfiguration", "s3.GetObject"])
def test_ctrl_c_during_the_reads_of_check_restore_claims_no_put_back(stack, probe, monkeypatch, capsys, operation):
    marker = {**Window("probe", START, None, (), ()).to_json(), "prior": {"reserved": 3}}
    boto3.client("s3").put_object(Bucket="data", Key=OPEN_KEY, Body=json.dumps(marker))
    e = replace(env(stack), client=failing(operation, KeyboardInterrupt))
    monkeypatch.setattr(hc, "make_env", lambda environment: e)
    assert hc.main(["restore", "--environment", "dev", "--confirm"]) == 130
    assert capsys.readouterr().err.splitlines() == [STOPPED]
    assert probe == [] and list(objects()) == [OPEN_KEY]


def test_check_restore_restores_from_the_marker_alone(stack, probe):
    opened = Window("probe", START, None, (), (ALARM,))
    boto3.client("s3").put_object(Bucket="data", Key=OPEN_KEY, Body=json.dumps(
        {**opened.to_json(), "prior": {"reserved": 3}}))
    stack.t += timedelta(hours=1)
    r = ch.restore_open(env(stack))
    assert r.ok and probe == [{"reserved": 3}]
    closed = replace(opened, end=START + timedelta(hours=1)).to_json()
    assert objects() == {f"{CLOSED}probe.json": closed}


def test_check_restore_removes_a_lock_taken_before_any_change(stack, probe):
    marker = {**Window("probe", START, None, (), ()).to_json(), "prior": None}
    boto3.client("s3").put_object(Bucket="data", Key=OPEN_KEY, Body=json.dumps(marker))
    r = ch.restore_open(env(stack))
    assert r.ok and "before any change" in r.saw
    assert objects() == {} and probe == []


def test_check_restore_with_no_open_marker_changes_nothing(stack):
    calls = []
    r = ch.restore_open(replace(env(stack), client=recording(calls)))
    assert r.ok and "nothing to restore" in r.saw
    assert calls == ["GetFunctionConfiguration", "GetObject"]


@pytest.mark.parametrize("prior", [3, None])
def test_throttle_restores_the_exact_prior_reserved_concurrency(stack, prior):
    if prior is not None:
        boto3.client("lambda").put_function_concurrency(FunctionName=FN, ReservedConcurrentExecutions=prior)
    stack.tick, calls = mapping(stack), []
    r = ch.throttled_alerts(replace(env(stack), client=recording(calls, "before-call.lambda")))
    assert r.ok and r.judged, r.saw
    assert reserved() == prior and stack.slept == HOLD + DRAINED
    changes = [c for c in calls if c in ("PutFunctionConcurrency", "DeleteFunctionConcurrency")]
    assert changes == ["PutFunctionConcurrency", "DeleteFunctionConcurrency" if prior is None else "PutFunctionConcurrency"]
    assert list(objects()) == [f"{CLOSED}throttled-alerts.json"]


def test_check_restore_puts_back_the_recorded_reserved_concurrency(stack):
    opened = Window("throttled-alerts", START, None, (), (ALARM,))
    boto3.client("s3").put_object(Bucket="data", Key=OPEN_KEY, Body=json.dumps(
        {**opened.to_json(), "prior": {"reserved": 3}}))
    boto3.client("lambda").put_function_concurrency(FunctionName=FN, ReservedConcurrentExecutions=0)
    assert ch.restore_open(env(stack)).ok and reserved() == 3


def test_check_restore_refuses_a_recorded_value_that_is_not_a_count(stack):
    opened = Window("throttled-alerts", START, None, (), (ALARM,))
    boto3.client("s3").put_object(Bucket="data", Key=OPEN_KEY, Body=json.dumps(
        {**opened.to_json(), "prior": {"reserved": "3"}}))
    with pytest.raises(ch.RestoreFailed, match="restoring throttled-alerts failed"):
        ch.restore_open(env(stack))
    assert list(objects()) == [OPEN_KEY]


@pytest.mark.parametrize(("arrange", "refusal"), [
    (lambda: boto3.client("lambda").put_function_concurrency(FunctionName=FN, ReservedConcurrentExecutions=0),
     "^the alert dispatcher is already throttled; set its reserved concurrency back first$"),
    (send_alert, "^dev-interlock-alerts holds 1 alert already; run the check on a quiet queue$")])
def test_throttle_refuses_before_any_change(stack, arrange, refusal):
    arrange()
    before, calls = reserved(), []
    with pytest.raises(ValueError, match=refusal):
        ch.throttled_alerts(replace(env(stack), client=recording(calls, "before-call.lambda")))
    assert reserved() == before and objects() == {}
    assert not {"PutFunctionConcurrency", "DeleteFunctionConcurrency"} & set(calls)


def test_throttle_with_no_alert_restores_and_is_not_judged_after_6_minutes(stack):
    r = ch.throttled_alerts(env(stack))
    assert r.ok and not r.judged and "no alert arrived in the window" in r.saw
    assert reserved() is None and stack.slept == [30] * 12
    assert list(objects()) == [f"{CLOSED}throttled-alerts.json"]


def test_throttle_fails_when_the_alert_leaves_the_queue_while_throttled(stack):
    stack.tick = mapping(stack, throttled="loses")
    r = ch.throttled_alerts(env(stack))
    assert not r.ok and "the alert left the queue while the dispatcher was at 0" in r.saw
    assert reserved() is None and stack.slept == HOLD


def test_throttle_does_not_fail_on_one_empty_read_at_the_end_of_the_hold(stack):
    base, sqs = mapping(stack, throttled="waits"), boto3.client("sqs")

    def tick():
        base()
        if len(stack.slept) == len(HOLD):  # empties the queue just before the last hold read
            for m in sqs.receive_message(QueueUrl=url(ALERTS)).get("Messages", []):
                sqs.delete_message(QueueUrl=url(ALERTS), ReceiptHandle=m["ReceiptHandle"])

    stack.tick = tick
    r = ch.throttled_alerts(env(stack))
    assert r.ok, r.saw
    assert stack.slept == HOLD + [60]


def test_throttle_fails_when_an_alert_reaches_the_dlq(stack):
    send_alert(DLQ)  # there before the check: not counted against it
    base = mapping(stack)
    stack.tick = lambda: (base(), len(stack.slept) == 2 and send_alert(DLQ))
    r = ch.throttled_alerts(env(stack))
    assert not r.ok and f"{DLQ} depth 1 before, 2 after" in r.saw


def test_throttle_fails_when_the_queue_does_not_drain(stack):
    stack.tick = mapping(stack, delivers=False)
    r = ch.throttled_alerts(env(stack))
    assert not r.ok and f"{ALERTS} not empty on two reads in a row within 0:15:00 (last read 1)" in r.saw
    assert reserved() is None and stack.slept == HOLD + [60] * 15


def test_throttle_drains_only_on_two_empty_reads_in_a_row(stack):
    base = mapping(stack)
    stack.tick = lambda: send_alert() if len(stack.slept) == 11 else base()  # a new alert between empty reads
    r = ch.throttled_alerts(env(stack))
    assert r.ok, r.saw
    assert stack.slept == HOLD + [60] * 4


@pytest.mark.parametrize(("throttled", "how"), [
    ("takes", "the queue mapping took an alert while the dispatcher was at 0"),
    ("waits", "the alerts waited visible while the dispatcher was at 0")])
def test_throttle_says_whether_the_mapping_took_the_alert(stack, throttled, how):
    stack.tick = mapping(stack, throttled=throttled)
    r = ch.throttled_alerts(env(stack))
    assert r.ok and r.saw.startswith(how), r.saw


def test_throttle_reads_only_queue_attributes_and_never_a_message(stack):
    stack.tick, calls = mapping(stack), []
    r = ch.throttled_alerts(replace(env(stack), client=recording(calls, "before-call.sqs")))
    assert r.ok, r.saw
    assert set(calls) == {"GetQueueUrl", "GetQueueAttributes"}


def test_environment_values_and_message_bodies_never_appear_in_the_result_or_markers(stack):
    seen, base = [], mapping(stack)
    stack.tick = lambda: (seen.append(objects()), base())
    r = ch.throttled_alerts(env(stack))
    assert r.ok, r.saw
    text = repr(r) + json.dumps(seen) + json.dumps(objects())
    assert OPEN_KEY in json.dumps(seen)
    assert not [v for v in (*SECRETS.values(), "alert body text") if v in text]
