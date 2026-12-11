"""Electrical telemetry from the existing hourly cloud data, independent of order."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, tzinfo
from math import isfinite
from typing import Any


def electrical_energy_summary(
    streams: list[Any],
    device_ids: set[str],
    operation_mode: str,
    timezone: tzinfo,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Sum real daily readings and the latest common, completed one-hour bucket.

    Device UUIDs, rather than positions in the API's device list, identify the
    inputs. Missing streams/buckets remain unknown; explicit zero is valid.
    The coordinator requests HOUR resolution, so Wh per bucket / 1000 is kW.
    """
    now = now or datetime.now(UTC)
    today = now.astimezone(timezone).date()
    unknown = {"energy_today_kwh": None, "power_kw": None,
               "period_start": None, "period_end": None}
    by_device: dict[str, dict[datetime, float | None]] = {}
    for stream in streams:
        if (stream.energy_type != "CONSUMED_ELECTRICAL_ENERGY"
                or stream.operation_mode != operation_mode):
            continue
        device_id = stream.device.device_uuid if stream.device else None
        if device_id not in device_ids:
            continue
        if device_id in by_device:
            return unknown
        buckets: dict[datetime, float | None] = {}
        for bucket in stream.data or []:
            if bucket.start_date.tzinfo is None:
                return unknown
            start = bucket.start_date.astimezone(UTC)
            value = bucket.value
            if value is not None:
                value = float(value)
                if not isfinite(value) or value < 0:
                    return unknown
            if start in buckets and buckets[start] != value:
                return unknown
            buckets[start] = value
        by_device[device_id] = buckets
    if not device_ids or set(by_device) != device_ids:
        return unknown

    result = dict(unknown)
    daily_values = [
        [value for start, value in buckets.items()
         if value is not None and start <= now
         and start.astimezone(timezone).date() == today]
        for buckets in by_device.values()
    ]
    if all(daily_values):
        result["energy_today_kwh"] = round(sum(map(sum, daily_values)) / 1000, 3)

    complete_hours = [
        {start for start, value in buckets.items()
         if value is not None and start + timedelta(hours=1) <= now}
        for buckets in by_device.values()
    ]
    common_hours = set.intersection(*complete_hours)
    if common_hours:
        start = max(common_hours)
        result.update(
            power_kw=round(sum(buckets[start] for buckets in by_device.values()) / 1000, 3),
            period_start=start.isoformat(),
            period_end=(start + timedelta(hours=1)).isoformat(),
        )
    return result
