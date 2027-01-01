"""Validation, time-window, layout, and preview-cache helpers for :mod:`seatlab.service`."""

from __future__ import annotations

import math
import re
from collections.abc import Callable
from datetime import datetime, timedelta
from functools import lru_cache
from typing import Any

from .constants import DAY_MINUTES
from .model import PRESET_POLICIES, Params, Policy, validate_policy_overrides
from .store import DEFAULT_VENUE

POINTS = {"no_show": 1, "away_overrun": 2, "reported_hoarding": 2}
VENUE_FIELDS = frozenset(DEFAULT_VENUE)


class OpsError(Exception):
    """An expected, user-facing failure with an HTTP status."""

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


# ------------------------------------------------------------ preview caches
def make_preview_cache(
    get_runner: Callable[[], Callable[..., dict[str, Any]]],
    *,
    maxsize: int = 256,
) -> Any:
    """Build an LRU-cached preview runner that resolves ``run`` dynamically."""

    @lru_cache(maxsize=maxsize)
    def _preview(params: Params, policy: Policy, demand: float, days: int) -> dict[str, Any]:
        result = get_runner()(params, policy, demand, days)
        return {k: v for k, v in result.items() if k not in ("study", "values")}

    return _preview


def make_sweep_cache(
    get_sweeper: Callable[[], Callable[..., dict[str, Any]]],
    *,
    maxsize: int = 64,
) -> Any:
    """Build an LRU-cached capacity/demand sweep runner."""

    @lru_cache(maxsize=maxsize)
    def _sweep(
        params: Params,
        policy: Policy,
        caps: tuple[int, ...],
        demands: tuple[float, ...],
        days: int,
    ) -> dict[str, Any]:
        return get_sweeper()(params, policy, caps=caps, demands=demands, days=days)

    return _sweep


def venue_simulation_params(venue: dict[str, Any], *, days: int) -> Params:
    """Build simulation :class:`Params` aligned with a venue's opening hours."""
    open_window = int(venue["close_minute"]) - int(venue["open_minute"])
    return Params(
        days=days,
        cap=int(venue["cap"]),
        mean_present_h=float(venue["mean_present_h"]),
        seed=int(venue["seed"]),
        open_minutes=min(DAY_MINUTES, max(60, open_window)),
    )


def summarize_preview(active: dict[str, Any], base: dict[str, Any]) -> dict[str, Any]:
    """Assemble the dashboard policy-preview summary from active and FCFS runs."""
    base_welfare = float(base["welfare_day"])
    delta_pct = (
        round((float(active["welfare_day"]) - base_welfare) / abs(base_welfare) * 100, 2)
        if abs(base_welfare) >= 1e-9
        else None
    )
    return {
        "policy": active["key"],
        "served_rate": round(active["served_rate"], 4),
        "empty_share": round(active["empty_share"], 4),
        "wait": round(active["wait"], 2),
        "welfare_day": round(active["welfare_day"], 1),
        "baseline_fcfs_welfare_day": round(base["welfare_day"], 1),
        "delta_pct": delta_pct,
    }


# ----------------------------------------------------------------- validation
def require_int(venue: dict[str, Any], field: str, lo: int, hi: int) -> int:
    value = venue.get(field)
    if isinstance(value, bool) or not isinstance(value, int):
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        else:
            raise OpsError(422, f"{field} must be an integer")
    if not lo <= value <= hi:
        raise OpsError(422, f"{field} must be within [{lo}, {hi}]")
    return value


def require_float(
    venue: dict[str, Any], field: str, lo: float, hi: float, *, strict_lo: bool = False
) -> float:
    value = venue.get(field)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise OpsError(422, f"{field} must be a number")
    number = float(value)
    if not math.isfinite(number):
        raise OpsError(422, f"{field} must be finite")
    if strict_lo:
        if not lo < number <= hi:
            raise OpsError(422, f"{field} must be within ({lo}, {hi}]")
    elif not lo <= number <= hi:
        raise OpsError(422, f"{field} must be within [{lo}, {hi}]")
    return number


def validate_policy_overrides_ops(key: str, overrides: Any) -> dict[str, Any]:
    try:
        return validate_policy_overrides(key, overrides)
    except ValueError as exc:
        raise OpsError(422, str(exc)) from exc


def validate_venue_keys(mapping: Any, *, object_error: str = "venue must be an object") -> None:
    if not isinstance(mapping, dict):
        raise OpsError(422, object_error)
    unknown = sorted(set(mapping) - VENUE_FIELDS)
    if unknown:
        raise OpsError(422, f"unknown venue fields: {', '.join(unknown)}")


def validate_venue(venue: dict[str, Any]) -> None:
    validate_venue_keys(venue)
    name = venue.get("name")
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 80:
        raise OpsError(422, "name must be a string of 1-80 characters")
    require_int(venue, "cap", 10, 5000)
    open_minute = require_int(venue, "open_minute", 0, 1439)
    close_minute = require_int(venue, "close_minute", 1, 1440)
    if not open_minute < close_minute:
        raise OpsError(422, "open/close minutes are inconsistent")
    zones = venue.get("zones")
    if not isinstance(zones, list) or not zones:
        raise OpsError(422, "zones must be a non-empty list")
    keys: list[str] = []
    for zone in zones:
        if not isinstance(zone, dict):
            raise OpsError(422, "each zone must be an object")
        key = zone.get("key")
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,8}", key):
            raise OpsError(422, f"invalid zone key: {key!r} (1-8 letters, digits, _ or -)")
        keys.append(key)
        zname = zone.get("name")
        if not isinstance(zname, str) or not 1 <= len(zname.strip()) <= 40:
            raise OpsError(422, f"zone {key!r} needs a name of 1-40 characters")
        share = zone.get("share")
        if (
            isinstance(share, bool)
            or not isinstance(share, (int, float))
            or not math.isfinite(float(share))
        ):
            raise OpsError(422, f"zone {key!r} share must be a number")
        if not 0 < float(share) <= 1:
            raise OpsError(422, f"zone {key!r} share must be within (0, 1]")
    if len(set(keys)) != len(keys):
        raise OpsError(422, "zones need unique keys")
    policy_key = venue.get("policy_key")
    if not isinstance(policy_key, str) or policy_key not in PRESET_POLICIES:
        raise OpsError(422, f"unknown policy: {policy_key}")
    validate_policy_overrides_ops(policy_key, venue.get("policy_overrides", {}))
    require_int(venue, "reservation_grace_min", 1, 120)
    require_int(venue, "away_limit_min", 5, 240)
    require_int(venue, "max_active_reservations", 1, 5)
    require_int(venue, "max_reservation_minutes", 30, 720)
    require_int(venue, "credit_threshold", 1, 20)
    require_int(venue, "credit_block_days", 0, 60)
    require_int(venue, "credit_window_days", 1, 365)
    require_float(venue, "demand_scale", 0.0, 3.0, strict_lo=True)
    mean_present_h = require_float(venue, "mean_present_h", 0.5, 13.0)
    open_window = min(DAY_MINUTES, max(60, close_minute - open_minute))
    if mean_present_h * 60 >= open_window:
        raise OpsError(422, "mean_present_h must be shorter than the opening window")
    require_int(venue, "seed", 0, 2**32 - 1)


# --------------------------------------------------------------- time & slots
def iso_timestamp(dt: datetime) -> str:
    return dt.replace(microsecond=0).isoformat()


def parse_timestamp(value: str) -> datetime:
    return datetime.fromisoformat(value)


def at_minute(day: datetime, minute: int) -> datetime:
    """Midnight of ``day`` plus ``minute``; supports close_minute=1440."""
    midnight = day.replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight + timedelta(minutes=minute)


def is_open(day: datetime, venue: dict[str, Any]) -> bool:
    minute = day.hour * 60 + day.minute
    return int(venue["open_minute"]) <= minute < int(venue["close_minute"])


def closing_time(day: datetime, venue: dict[str, Any]) -> datetime:
    return at_minute(day, int(venue["close_minute"]))


def opening_time(day: datetime, venue: dict[str, Any]) -> datetime:
    return at_minute(day, int(venue["open_minute"]))


def last_closing_time(now: datetime, venue: dict[str, Any]) -> datetime:
    """Return the most recent closing timestamp at or before ``now``."""
    if now.hour * 60 + now.minute >= int(venue["close_minute"]):
        return closing_time(now, venue)
    return closing_time(now - timedelta(days=1), venue)


def minutes_until_close(now: datetime, venue: dict[str, Any]) -> int:
    if not is_open(now, venue):
        return 0
    return max(0, int(venue["close_minute"]) - (now.hour * 60 + now.minute))


def split_capacity(cap: int, zones: list[dict[str, Any]]) -> list[int]:
    """Largest-remainder split so zone counts always add up to ``cap``."""
    shares = [float(z.get("share", 0)) for z in zones]
    total = sum(shares) or 1.0
    raw = [cap * s / total for s in shares]
    base = [int(math.floor(x)) for x in raw]
    rest = cap - sum(base)
    order = sorted(range(len(raw)), key=lambda i: raw[i] - base[i], reverse=True)
    for i in range(rest):
        base[order[i % len(order)]] += 1
    return base


def build_seat_records(venue: dict[str, Any]) -> list[dict[str, Any]]:
    """Expand a venue's capacity and zones into ordered seat rows."""
    counts = split_capacity(int(venue["cap"]), venue["zones"])
    seats: list[dict[str, Any]] = []
    sid = 1
    for zone, count in zip(venue["zones"], counts, strict=True):
        for n in range(1, count + 1):
            seats.append(
                {
                    "id": sid,
                    "label": f"{zone['key']}-{n:03d}",
                    "zone": zone["key"],
                }
            )
            sid += 1
    return seats
