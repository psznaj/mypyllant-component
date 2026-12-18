#!/usr/bin/env python3
"""Load a candidate using actual HA and myPyllant classes, with offline data."""

import argparse
import asyncio
from datetime import UTC, datetime, timedelta
from importlib.metadata import version
import json
import logging
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

from awesomeversion import AwesomeVersion
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import EntityPlatform
from myPyllant.enums import ControlIdentifier, DHWCurrentSpecialFunction, DHWOperationMode
from myPyllant.models import DeviceData, DeviceDataBucket


async def check_native_holiday(holiday, switch, water_heater):
    api = object.__new__(holiday.TLIHolidayAPI)
    api.aiohttp_session = MagicMock()
    api.get_system_api_base = AsyncMock(return_value="https://example.test/tli")
    api.get_authorized_headers = dict
    warsaw = ZoneInfo("Europe/Warsaw")
    start = datetime(2026, 12, 18, 19, tzinfo=warsaw)
    end = start + timedelta(days=7)
    dhw = SimpleNamespace(
        current_special_function=DHWCurrentSpecialFunction.HOLIDAY,
        is_cylinder_boosting=False,
        operation_mode_dhw=DHWOperationMode.TIME_CONTROLLED,
        time_program_dhw={"monday": []},
        time_program_circulation_pump={"monday": []},
        extra_fields={},
    )
    system = SimpleNamespace(
        id="fixture", control_identifier=ControlIdentifier.TLI, timezone=warsaw,
        zones=[SimpleNamespace(general=SimpleNamespace(holiday_planned=False))],
        domestic_hot_water=[dhw],
    )
    assert holiday.supports_holiday_setpoint(api, system)
    assert not holiday.supports_holiday_setpoint(object(), system)
    await api.set_holiday(system, start, end, 18)
    api.aiohttp_session.post.assert_called_once_with(
        "https://example.test/tli/holiday",
        json={
            "startDateTime": "2026-12-18T18:00:00.000Z",
            "endDateTime": "2026-12-25T18:00:00.000Z",
            "setpoint": 18,
        },
        headers={},
    )
    coordinator = SimpleNamespace(
        data=[system], api=api, _refresh_session=AsyncMock(),
        async_request_refresh_delayed=AsyncMock(),
    )
    config = SimpleNamespace(options={"default_holiday_setpoint": 18})
    away = switch.SystemHolidaySwitch(0, coordinator, config)
    await away.async_turn_on()
    assert api.aiohttp_session.post.call_args.kwargs["json"]["setpoint"] == 18
    await away.async_turn_off()
    api.aiohttp_session.delete.assert_called_once_with("https://example.test/tli/holiday", headers={})
    assert coordinator.async_request_refresh_delayed.await_count == 2
    dhw_entity = water_heater.DomesticHotWaterEntity(0, 0, coordinator, {})
    assert dhw_entity.current_operation == DHWOperationMode.TIME_CONTROLLED.display_value
    assert dhw_entity.extra_state_attributes["current_special_function"] == "HOLIDAY"
    dhw.current_special_function = DHWCurrentSpecialFunction.REGULAR
    assert dhw_entity.extra_state_attributes["current_special_function"] == "REGULAR"
    assert dhw_entity.extra_state_attributes["time_program_dhw"] == dhw.time_program_dhw
    print("Native TLI holiday: UTC dates, 18 C, cancellation and DHW readback")


async def check(component, expected_ha):
    manifest = json.loads((component / "manifest.json").read_bytes())
    cloud_version = version("myPyllant")
    if version("homeassistant") != expected_ha or f"myPyllant=={cloud_version}" not in manifest["requirements"]:
        raise RuntimeError("The test environment does not match the pinned HA and integration dependencies")
    hacs_manifest = component.parent.parent / "hacs.json"
    if hacs_manifest.is_file():
        minimum = json.loads(hacs_manifest.read_bytes()).get("homeassistant")
        if minimum and AwesomeVersion(expected_ha) < AwesomeVersion(minimum):
            raise RuntimeError(f"The candidate requires Home Assistant {minimum} or newer")
    package = ModuleType("custom_components")
    package.__path__ = [str(component.parent)]
    with patch.dict(sys.modules, {"custom_components": package}):
        from custom_components.mypyllant import energy, sensor

        if (component / "holiday.py").is_file():
            from custom_components.mypyllant import holiday, switch, water_heater

            await check_native_holiday(holiday, switch, water_heater)

    if Path(sensor.__file__).resolve().parent != component:
        raise RuntimeError("Imported mypyllant from outside the candidate")
    tz = ZoneInfo("Europe/Warsaw")
    start = datetime(2026, 11, 6, 13, tzinfo=UTC)
    end = start + timedelta(hours=1)

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return (end + timedelta(minutes=30)).astimezone(tz)

    devices = [SimpleNamespace(device_uuid=uid) for uid in ("outdoor", "indoor")]
    rows = [
        [
            DeviceData(
                operation_mode=mode, device=device, energy_type="CONSUMED_ELECTRICAL_ENERGY",
                total_consumption=wh, data=[DeviceDataBucket(start_date=start, end_date=end, value=wh)],
            )
            for mode, wh in (("HEATING", heating), ("DOMESTIC_HOT_WATER", dhw))
        ]
        for device, heating, dhw in zip(devices, (500, 30), (70, 30), strict=True)
    ]
    system = SimpleNamespace(id="fixture", devices=devices, timezone=tz)
    coordinator = SimpleNamespace(
        last_update_success=True,
        async_add_listener=lambda *_: lambda: None,
        data={"fixture": {"devices_data": rows, "home_name": "Fixture"}},
        hass_data={"system_coordinator": SimpleNamespace(data=[system])},
    )
    expected = {}
    for mode, amount in (("heating", 0.53), ("domestic_hot_water", 0.1)):
        expected.update({
            f"electrical_{mode}_energy_today_kwh": amount,
            f"electrical_{mode}_power_kw": amount,
            f"electrical_{mode}_period_start": start.isoformat(),
            f"electrical_{mode}_period_end": end.isoformat(),
        })
    with TemporaryDirectory(prefix="vaillant-ha-") as config_dir:
        hass = HomeAssistant(config_dir)
        try:
            platform = EntityPlatform(
                hass=hass, logger=logging.getLogger(__name__), domain="sensor",
                platform_name="mypyllant", platform=sensor, scan_interval=timedelta(seconds=30),
                entity_namespace=None,
            )
            with patch.object(energy, "datetime", FrozenDatetime):
                whole_system = sensor.EfficiencySensor("fixture", None, coordinator)
                device = sensor.EfficiencySensor("fixture", 0, coordinator)
                assert whole_system.unique_id == "mypyllant_fixture_heating_energy_efficiency"
                assert device.unique_id == "mypyllant_fixture_device_outdoor_heating_energy_efficiency"
                assert device.extra_state_attributes is None
                assert whole_system.extra_state_attributes == expected
                whole_system.entity_id = "sensor.fixture_heating_energy_efficiency"
                whole_system.add_to_platform_start(hass, platform, None)
                await whole_system.add_to_platform_finish()
                state = hass.states.get(whole_system.entity_id)
                assert {k: state.attributes[k] for k in expected} == expected
        finally:
            await hass.async_stop()
    print(f"HA {expected_ha}, myPyllant {cloud_version}, {manifest['version']}: eight published attributes and stable IDs")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("component", type=Path)
    parser.add_argument("--ha-version", required=True)
    args = parser.parse_args()
    asyncio.run(check(args.component.resolve(strict=True), args.ha_version))


if __name__ == "__main__":
    main()
