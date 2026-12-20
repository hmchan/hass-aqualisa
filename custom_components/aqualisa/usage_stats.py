"""Historic & ongoing Aqualisa cloud usage statistics synchronisation."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
from typing import Any, Callable

from .const import DOMAIN, USAGE_PERIOD_DAY, USAGE_PERIOD_INDIVIDUAL

_LOGGER = logging.getLogger(__name__)

# Maximum lookback window when importing statistics for the first time.
DEFAULT_BACKFILL_MONTHS = 24
EMPTY_MONTH_STOP_THRESHOLD = 6
MAX_INCREMENTAL_CHUNK_DAYS = 31


@dataclass(frozen=True)
class UsageBucket:
    """Normalised usage totals for one top-of-hour UTC bucket."""

    start: datetime  # timezone-aware UTC, truncated to top of hour
    volume_litres: float
    duration_minutes: float
    uses: float


def statistic_ids_for_shower(shower_id: int, total_showers: int) -> dict[str, str]:
    """Return external statistic IDs for a shower.

    Single-shower accounts use short, clean IDs (`aqualisa:water_usage`, etc.).
    Multi-shower accounts namespace by appliance ID so showers never collide.
    """
    if total_showers <= 1:
        return {
            "water_usage": f"{DOMAIN}:water_usage",
            "shower_duration": f"{DOMAIN}:shower_duration",
            "shower_count": f"{DOMAIN}:shower_count",
        }
    return {
        "water_usage": f"{DOMAIN}:shower_{shower_id}_water_usage",
        "shower_duration": f"{DOMAIN}:shower_{shower_id}_shower_duration",
        "shower_count": f"{DOMAIN}:shower_{shower_id}_shower_count",
    }


def _parse_hour_utc(raw_ts: str) -> datetime | None:
    """Parse an ISO-8601 timestamp into a top-of-hour UTC datetime."""
    if not raw_ts:
        return None
    try:
        dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.replace(minute=0, second=0, microsecond=0)


def parse_usage_intervals(intervals: list[dict[str, Any]]) -> list[UsageBucket]:
    """Convert raw Aqualisa v2 usage intervals into sorted, deduplicated buckets."""
    by_start: dict[datetime, UsageBucket] = {}
    for item in intervals:
        if not isinstance(item, dict):
            continue
        start = _parse_hour_utc(str(item.get("startDate") or ""))
        if start is None:
            continue
        try:
            vol = max(0.0, float(item.get("totalVolume") or 0.0))
            dur_sec = max(0.0, float(item.get("totalDuration") or 0.0))
            uses = max(0.0, float(item.get("numberUses") or 0.0))
        except (ValueError, TypeError):
            continue
        if vol <= 0.0 and dur_sec <= 0.0 and uses <= 0.0:
            continue
        # Latest value wins if the same startDate appears twice across range boundaries.
        by_start[start] = UsageBucket(
            start=start,
            volume_litres=round(vol, 3),
            duration_minutes=round(dur_sec / 60.0, 3),
            uses=round(uses, 3),
        )
    return [by_start[k] for k in sorted(by_start)]


def has_fractional_uses(intervals: list[dict[str, Any]]) -> bool:
    """True when Aqualisa returned downsampled/interpolated fractional uses."""
    for item in intervals:
        if not isinstance(item, dict):
            continue
        try:
            uses = float(item.get("numberUses") or 0.0)
        except (ValueError, TypeError):
            continue
        if uses > 0.0 and abs(uses - round(uses)) > 0.001:
            return True
    return False


def select_anchor(last_records: list[dict[str, Any]] | None) -> tuple[datetime | None, float]:
    """Select a safe (anchor_start, anchor_sum) from the last 1–2 recorder rows.

    When at least 2 rows exist, anchor on the *second-newest* row so the newest
    hour can be safely recomputed and overwritten if a second shower occurred in
    that same hour, avoiding both drift and double-counting.
    """
    if not last_records:
        return None, 0.0
    ordered = sorted(last_records, key=lambda r: float(r["start"]))
    chosen = ordered[-2] if len(ordered) >= 2 else ordered[-1]
    raw_start = chosen["start"]
    if isinstance(raw_start, datetime):
        anchor_start = raw_start.astimezone(timezone.utc)
    else:
        anchor_start = datetime.fromtimestamp(float(raw_start), tz=timezone.utc)
    anchor_sum = float(chosen.get("sum") or 0.0)
    return anchor_start, anchor_sum


def build_cumulative_series(
    buckets: list[UsageBucket],
    anchor_start: datetime | None,
    anchor_sum: float,
    value_fn: Callable[[UsageBucket], float],
) -> list[dict[str, Any]]:
    """Build cumulative StatisticData-shaped dicts from usage buckets.

    Each returned dict has keys ``start``, ``state``, and ``sum`` so it can be
    passed directly into ``StatisticData(**row)`` or inspected in unit tests.
    """
    if not buckets:
        return []

    filtered = (
        [b for b in buckets if b.start > anchor_start]
        if anchor_start is not None
        else list(buckets)
    )
    if not filtered:
        return []

    rows: list[dict[str, Any]] = []
    running = anchor_sum

    if anchor_start is None:
        # Insert a zero baseline one hour before the earliest bucket so the
        # first bucket's change equals its full usage rather than 0.
        rows.append({
            "start": filtered[0].start - timedelta(hours=1),
            "state": 0.0,
            "sum": 0.0,
        })

    for bucket in filtered:
        delta = max(0.0, float(value_fn(bucket)))
        running = round(running + delta, 3)
        rows.append({
            "start": bucket.start,
            "state": running,
            "sum": running,
        })

    return rows


def iter_month_windows(now_utc: datetime, months_back: int) -> list[tuple[datetime, datetime]]:
    """Return (start_utc, end_utc) month windows from newest to oldest."""
    cur_start = now_utc.astimezone(timezone.utc).replace(
        day=1, hour=0, minute=0, second=0, microsecond=0
    )
    windows: list[tuple[datetime, datetime]] = []
    year, month = cur_start.year, cur_start.month
    for idx in range(months_back):
        start = datetime(year, month, 1, 0, 0, 0, tzinfo=timezone.utc)
        if idx == 0:
            end = now_utc.astimezone(timezone.utc)
        else:
            next_year = year + 1 if month == 12 else year
            next_month = 1 if month == 12 else month + 1
            end = datetime(next_year, next_month, 1, 0, 0, 0, tzinfo=timezone.utc) - timedelta(milliseconds=1)
        windows.append((start, end))
        if month == 1:
            year -= 1
            month = 12
        else:
            month -= 1
    return windows


def iter_chunk_windows(
    start_utc: datetime, end_utc: datetime, max_days: int = MAX_INCREMENTAL_CHUNK_DAYS
) -> list[tuple[datetime, datetime]]:
    """Split a date range into bounded chunks so API queries stay small."""
    start = start_utc.astimezone(timezone.utc)
    end = end_utc.astimezone(timezone.utc)
    if start >= end:
        return []
    chunks: list[tuple[datetime, datetime]] = []
    cursor = start
    step = timedelta(days=max_days)
    while cursor < end:
        chunk_end = min(cursor + step, end)
        chunks.append((cursor, chunk_end))
        cursor = chunk_end + timedelta(milliseconds=1)
    return chunks


async def async_sync_shower_usage(
    hass,
    api,
    shower_id: int,
    shower_name: str,
    total_showers: int,
    *,
    backfill_months: int = DEFAULT_BACKFILL_MONTHS,
) -> dict[str, Any] | None:
    """Sync Aqualisa v2 cloud usage into Home Assistant external statistics.

    Returns today's local-day usage summary dict for live cloud sensors, or
    None if the summary could not be computed.
    """
    now_utc = datetime.now(timezone.utc)
    stat_ids = statistic_ids_for_shower(shower_id, total_showers)

    # 1. Sync external Long-Term Statistics if recorder is available.
    try:
        from homeassistant.components.recorder import get_instance
        from homeassistant.components.recorder.models import (
            StatisticData,
            StatisticMeanType,
            StatisticMetaData,
        )
        from homeassistant.components.recorder.statistics import (
            async_add_external_statistics,
            get_last_statistics,
        )
        from homeassistant.const import UnitOfTime, UnitOfVolume
        from homeassistant.util import dt as dt_util
        from homeassistant.util.unit_conversion import DurationConverter, VolumeConverter
    except ImportError:
        _LOGGER.debug("Recorder component unavailable; skipping external statistics sync")
        recorder_available = False
        dt_util = None
    else:
        recorder_available = "recorder" in hass.data

    if recorder_available:
        recorder = get_instance(hass)
        anchors: dict[str, tuple[datetime | None, float]] = {}
        for key, stat_id in stat_ids.items():
            last = await recorder.async_add_executor_job(
                get_last_statistics, hass, 2, stat_id, True, {"sum"}
            )
            anchors[key] = select_anchor(last.get(stat_id) if last else None)

        has_existing = all(anchors[k][0] is not None for k in stat_ids)
        raw_intervals: list[dict[str, Any]] = []

        if not has_existing:
            _LOGGER.info(
                "Performing initial Aqualisa cloud usage backfill for shower %d (up to %d months)",
                shower_id,
                backfill_months,
            )
            empty_streak = 0
            for start, end in iter_month_windows(now_utc, backfill_months):
                day_resp = await api.get_usage(shower_id, USAGE_PERIOD_DAY, start, end)
                day_intervals = day_resp.get("intervals") or []
                active_days = parse_usage_intervals(day_intervals)
                if not active_days:
                    empty_streak += 1
                    if empty_streak >= EMPTY_MONTH_STOP_THRESHOLD:
                        break
                    continue
                empty_streak = 0
                if has_fractional_uses(day_intervals):
                    # Downsampled historic months store daily averages; avoid 24x hourly noise.
                    raw_intervals.extend(day_intervals)
                else:
                    ind_resp = await api.get_usage(shower_id, USAGE_PERIOD_INDIVIDUAL, start, end)
                    raw_intervals.extend(ind_resp.get("intervals") or [])
        else:
            earliest_anchor = min(
                anchors[k][0] for k in stat_ids if anchors[k][0] is not None
            )
            fetch_start = earliest_anchor + timedelta(hours=1)
            for chunk_start, chunk_end in iter_chunk_windows(fetch_start, now_utc):
                ind_resp = await api.get_usage(
                    shower_id, USAGE_PERIOD_INDIVIDUAL, chunk_start, chunk_end
                )
                raw_intervals.extend(ind_resp.get("intervals") or [])

        buckets = parse_usage_intervals(raw_intervals)
        label_prefix = shower_name if total_showers > 1 else "Aqualisa Shower"

        metric_specs = [
            (
                "water_usage",
                f"{label_prefix} Water Usage (Cloud)",
                VolumeConverter.UNIT_CLASS,
                UnitOfVolume.LITERS,
                lambda b: b.volume_litres,
            ),
            (
                "shower_duration",
                f"{label_prefix} Duration (Cloud)",
                DurationConverter.UNIT_CLASS,
                UnitOfTime.MINUTES,
                lambda b: b.duration_minutes,
            ),
            (
                "shower_count",
                f"{label_prefix} Count (Cloud)",
                None,
                "showers",
                lambda b: b.uses,
            ),
        ]

        for key, name, unit_class, unit, value_fn in metric_specs:
            anchor_start, anchor_sum = anchors[key]
            rows = build_cumulative_series(buckets, anchor_start, anchor_sum, value_fn)
            if not rows:
                continue
            metadata = StatisticMetaData(
                mean_type=StatisticMeanType.NONE,
                has_sum=True,
                name=name,
                source=DOMAIN,
                statistic_id=stat_ids[key],
                unit_class=unit_class,
                unit_of_measurement=unit,
            )
            stats = [StatisticData(**row) for row in rows]
            async_add_external_statistics(hass, metadata, stats)
            _LOGGER.debug(
                "Synced %d cloud usage statistic rows for %s (latest sum=%.3f)",
                len(stats),
                stat_ids[key],
                rows[-1]["sum"],
            )

    # 2. Fetch today's local-day aggregates for the live Cloud Today sensors.
    if dt_util is not None:
        local_now = dt_util.now()
        today_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
        today_end = local_now.astimezone(timezone.utc)
    else:
        today_start = now_utc.replace(hour=0, minute=0, second=0, microsecond=0)
        today_end = now_utc

    today_resp = await api.get_usage(shower_id, USAGE_PERIOD_DAY, today_start, today_end)
    agg = today_resp.get("aggregates") or {}
    return {
        "water_litres": round(max(0.0, float(agg.get("totalVolume") or 0.0)), 2),
        "duration_minutes": round(max(0.0, float(agg.get("totalDuration") or 0.0)) / 60.0, 2),
        "showers": int(round(max(0.0, float(agg.get("numberUses") or 0.0)))),
        "avg_temp_c": (
            round(float(agg["averageTemperature"]), 1)
            if agg.get("averageTemperature") is not None and float(agg.get("numberUses") or 0.0) > 0
            else None
        ),
    }
