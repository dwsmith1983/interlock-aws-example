"""The check runner: refusals, unknown names, printing, AWS_REGION and exit codes."""
import io

import pytest
from botocore.exceptions import ClientError

import harness.check as hc


def test_changing_check_refuses_without_confirm(monkeypatch, capsys):
    created, ran = [], []
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setattr(hc.boto3, "Session", lambda **kw: created.append(kw))
    monkeypatch.setattr(hc, "CHANGING", {"stop-watchdog": ran.append})
    assert hc.main(["stop-watchdog", "--environment", "dev"]) == 2
    assert "CONFIRM=1" in capsys.readouterr().err
    assert created == [] and ran == []
    with pytest.raises(PermissionError):
        hc.run("stop-watchdog", None, confirm=False)


def test_unknown_check_lists_the_known_names(capsys):
    assert hc.main(["no-such-check", "--environment", "dev"]) == 2
    err = capsys.readouterr().err
    assert "no-such-check" in err
    assert all(name in err for name in ("rule-dimensions", "config-index", "watchdog-policy"))


def test_show_prints_did_expected_and_saw():
    out = io.StringIO()
    hc.show(hc.Result("config-index", ("read the live index", "read GSI1"), "15 configs", "14 configs", False), out)
    hc.show(hc.Result("rule-dimensions", (), "dimensions match", "no metrics yet", True, judged=False), out)
    assert out.getvalue().splitlines() == [
        "check config-index", "did: read the live index", "did: read GSI1",
        "expected: 15 configs", "saw: 14 configs", "FAILED config-index",
        "check rule-dimensions", "expected: dimensions match", "saw: no metrics yet", "NOT JUDGED rule-dimensions"]


def test_env_fails_fast_when_aws_region_is_unset(monkeypatch, capsys):
    created = []
    monkeypatch.delenv("AWS_REGION", raising=False)
    monkeypatch.setattr(hc.boto3, "Session", lambda **kw: created.append(kw))
    assert hc.main(["watchdog-policy", "--environment", "dev"]) == 2
    assert "AWS_REGION" in capsys.readouterr().err
    assert created == []


def test_main_runs_past_not_judged_stops_at_a_failure_and_hides_aws_messages(monkeypatch, capsys):
    ran = []

    def check(name, ok=True, judged=True):
        return lambda env: ran.append(name) or hc.Result(name, (), "", "", ok, judged)

    def denied(env):
        raise ClientError({"Error": {"Code": "AccessDenied", "Message": "secret detail"}}, "ListRolePolicies")

    monkeypatch.setattr(hc, "make_env", lambda environment: None)
    monkeypatch.setattr(hc, "READ_ONLY", {"ok": check("ok"), "fail": check("fail", ok=False),
                                          "unjudged": check("unjudged", judged=False), "denied": denied})
    def run(*names):
        return hc.main([*names, "--environment", "dev"])

    assert run("ok", "ok") == 0
    assert run("fail", "ok") == 1 and ran[-1] == "fail"
    assert run("unjudged", "ok") == 2 and ran[-2:] == ["unjudged", "ok"]
    assert run("unjudged", "fail") == 1
    capsys.readouterr()
    assert run("ok", "denied") == 2
    err = capsys.readouterr().err
    assert "ListRolePolicies AccessDenied" in err and "secret detail" not in err
