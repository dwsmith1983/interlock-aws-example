"""Read-only live checks. Each makes read calls only and returns a Result;
the expected outcome comes from Interlock's docs at INTERLOCK_REF."""
from collections.abc import Mapping, Sequence
from fnmatch import fnmatchcase

from harness.env import Env, Result

SCAN = "dynamodb:Scan"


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
