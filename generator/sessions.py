import hashlib
import random
from datetime import datetime, timedelta

from generator.phones import pick_phone_pair

WINDOW_MINUTES = 15
PING_INTERVAL_S = 10.0

# CDR parameters
CDR_MEAN_DURATION_S = 120.0
CDR_MIN_DURATION_S = 10.0
CDR_MAX_DURATION_S = 900.0
CDR_AVG_PINGS_PER_CALL = 12


def make_seed(stream: str, window_start: datetime) -> int:
    raw = f"{stream}:{window_start.isoformat()}"
    digest = hashlib.sha256(raw.encode()).hexdigest()
    return int(digest[:16], 16)


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


def _format_time(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _generate_cdr_sessions(
    rng: random.Random,
    session_start_lo: datetime,
    session_start_hi: datetime,
    filter_lo: datetime,
    filter_hi: datetime,
    num_calls: int,
) -> list[dict]:
    records: list[dict] = []
    window_seconds = (session_start_hi - session_start_lo).total_seconds()

    for _ in range(num_calls):
        phone_out, phone_in = pick_phone_pair(rng)
        duration = _clamp(
            rng.expovariate(1.0 / CDR_MEAN_DURATION_S),
            CDR_MIN_DURATION_S,
            CDR_MAX_DURATION_S,
        )
        start_offset = rng.random() * window_seconds
        call_start = session_start_lo + timedelta(seconds=start_offset)
        cell_tower = f"{rng.getrandbits(32):08x}"

        num_pings = max(1, int(duration / PING_INTERVAL_S))
        for i in range(num_pings):
            t = call_start + timedelta(seconds=i * PING_INTERVAL_S)
            if t < filter_lo or t >= filter_hi:
                continue

            records.append({
                "phone_out": phone_out,
                "phone_in": phone_in,
                "cell_tower": cell_tower,
                "time": _format_time(t),
            })

    return records


def generate_window(
    stream: str, window_start: datetime, daily_target: int
) -> list[dict]:
    from generator.distribution import compute_window_records

    target_records = compute_window_records(daily_target, window_start)
    window_end = window_start + timedelta(minutes=WINDOW_MINUTES)

    # Current window sessions
    current_seed = make_seed(stream, window_start)
    current_rng = random.Random(current_seed)

    # Max lookback: CDR calls last at most 15 min (1 window)
    if stream != "cdr":
        raise ValueError(f"Unknown stream: {stream}")
    max_lookback = 1
    avg_pings = CDR_AVG_PINGS_PER_CALL

    num_units = max(1, target_records // avg_pings)
    current_records = _generate_cdr_sessions(
        current_rng, window_start, window_end,
        filter_lo=window_start, filter_hi=window_end,
        num_calls=num_units,
    )

    # Collect spillover from previous windows
    spillover_records: list[dict] = []
    for lookback in range(1, max_lookback + 1):
        prev_ws = window_start - timedelta(minutes=WINDOW_MINUTES * lookback)
        prev_rng = random.Random(make_seed(stream, prev_ws))
        prev_target = compute_window_records(daily_target, prev_ws)
        prev_count = max(1, prev_target // avg_pings)

        spill = _generate_cdr_sessions(
            prev_rng, prev_ws, prev_ws + timedelta(minutes=WINDOW_MINUTES),
            filter_lo=window_start, filter_hi=window_end,
            num_calls=prev_count,
        )
        spillover_records.extend(spill)

    all_records = current_records + spillover_records
    all_records.sort(key=lambda r: r["time"])
    return all_records
