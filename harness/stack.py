"""Resource names of the deployed stack, from the environment name alone."""
from dataclasses import dataclass

from pipelines.render import ENVIRONMENT_RE
from pipelines.timing import FEEDS, TIMINGS


@dataclass(frozen=True)
class Names:
    environment: str
    events_table: str
    control_table: str


def names(environment: str) -> Names:
    if not ENVIRONMENT_RE.fullmatch(environment):
        raise ValueError(f"environment {environment!r} must be lowercase letters, digits and -, starting with a letter")
    return Names(environment, f"{environment}-interlock-events", f"{environment}-interlock-control")


def pipeline_ids() -> tuple[str, ...]:
    """<template>-<feed>, as render.py names the pipelines."""
    return tuple(f"{template}-{feed}" for template in TIMINGS for feed in FEEDS)
