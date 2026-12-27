import datetime
import json
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest
from homeassistant import data_entry_flow
from homeassistant.components.recorder.statistics import valid_statistic_id
from homeassistant.components.sensor import SensorStateClass
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from myPyllant.api import MyPyllantAPI
from myPyllant.data_act import (
    DataActData,
    DataActExport,
    DataActRecord,
    DeviceSummary,
    EnergyKey,
    EnergyReading,
)
from myPyllant.tests.utils import list_data_act_test_data, load_data_act_test_data
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.mypyllant.const import (
    DATA_ACT_KEEP_EXPORTS,
    DATA_ACT_NIGHTLY_HOUR,
    DOMAIN,
    ENERGY_SOURCE_API,
    ENERGY_SOURCE_DATA_ACT,
    OPTION_DATA_ACT_NIGHTLY,
    OPTION_ENERGY_SOURCE,
    OPTION_FETCH_DATA_ACT,
    OPTION_FETCH_EEBUS,
    OPTION_REFRESH_ENERGY_NIGHTLY,
    OPTION_UPDATE_INTERVAL_DAILY,
    SERVICE_DATA_ACT_EXPORT,
)
from custom_components.mypyllant.data_act import (
    SERIES_NAMES,
    DataActCoordinator,
    async_import_daily_history,
    complete_daily_meter_wh,
    daily_electrical_and_cop,
    nightly_minute,
    parse_export,
    statistic_slug,
    store_export,
    stored_exports,
)
from custom_components.mypyllant.sensor import DataSensor
from tests.utils import get_config_entry, test_user_input

DATA_ACT_TEST_DATA = list_data_act_test_data()


def fixture_export(test_data: dict) -> DataActExport:
    data = load_data_act_test_data(test_data)
    assert data is not None
    return DataActExport.from_dict(data)


def config_entry_with_options(**options) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        title="Mock Title",
        data=test_user_input,
        options=options,
    )


def energy_export(day: int, value: float) -> DataActExport:
    return DataActExport(
        system_ids=["system"],
        records=[
            DataActRecord(
                topic="end-user-system-emf.inbound",
                timestamp=datetime.datetime(2026, 12, day, 12, tzinfo=datetime.UTC),
                message_value={
                    "eventPayload": {
                        "systemId": "system",
                        "deviceSerialNumber": "serial",
                        "ebusId": "HMU03",
                        "energyType": "CONSUMED_ELECTRICAL_ENERGY",
                        "operationMode": "HEATING",
                        "energyValue": value,
                    }
                },
            )
        ],
    )


def test_store_export_keeps_newest(tmp_path: Path) -> None:
    for day in range(1, DATA_ACT_KEEP_EXPORTS + 3):
        store_export(tmp_path, energy_export(day, day * 1000.0))
    store_export(tmp_path, DataActExport())
    files = stored_exports(tmp_path)
    assert len(files) == DATA_ACT_KEEP_EXPORTS
    assert files[-1].name == f"euda-data-2026-12-{DATA_ACT_KEEP_EXPORTS + 2:02d}.json"
    # Empty exports are stored, but never used
    assert (tmp_path / "euda-data-empty.json").exists()


def test_parse_export_uses_previous_export(tmp_path: Path) -> None:
    assert parse_export(tmp_path) is None
    store_export(tmp_path, energy_export(1, 1000.0))
    store_export(tmp_path, energy_export(2, 3000.0))
    data = parse_export(tmp_path)
    assert data is not None
    key = ("system", "serial", "CONSUMED_ELECTRICAL_ENERGY", "HEATING")
    assert data.energy_total(key) == 2000.0
    assert parse_export(tmp_path, DataActExport()) is None


def test_statistic_slug() -> None:
    slug = statistic_slug("a1-b2", "c3", "BuildPumpPWM")
    assert slug == "a1_b2_c3_build_pump_pwm"
    assert valid_statistic_id(f"{DOMAIN}:{slug}")
    assert 0 <= nightly_minute("entry") < 60


@pytest.mark.parametrize("test_data", DATA_ACT_TEST_DATA)
@pytest.mark.parametrize("with_previous", [False, True])
async def test_data_act_sensors(
    hass,
    mypyllant_aioresponses,
    mocked_api: MyPyllantAPI,
    test_data,
    tmp_path,
    with_previous,
) -> None:
    hass.config.config_dir = str(tmp_path)
    export = fixture_export(test_data)
    parsed = export.parse()
    assert parsed.start is not None
    if with_previous:
        # A synthetic preceding baseline for the public full-day fixture, with
        # zero increment between the final previous and first current reading.
        first: dict[EnergyKey, EnergyReading] = {}
        for reading in sorted(parsed.energy_readings, key=lambda r: r.timestamp):
            first.setdefault(reading.key, reading)
        previous_time = parsed.start.astimezone(datetime.UTC).replace(
            hour=0, minute=0, second=0, microsecond=0
        ) - datetime.timedelta(minutes=30)
        previous = DataActExport(
            system_ids=parsed.system_ids,
            records=[
                DataActRecord(
                    topic="end-user-system-emf.inbound",
                    timestamp=previous_time,
                    message_value={
                        "eventPayload": {
                            "systemId": reading.system_id,
                            "deviceSerialNumber": reading.device_serial_number,
                            "ebusId": reading.ebus_id,
                            "energyType": reading.energy_type,
                            "operationMode": reading.operation_mode,
                            "energyValue": reading.value,
                        }
                    },
                )
                for reading in first.values()
            ],
        )
        store_export(tmp_path / "mypyllant", previous)
    store_export(tmp_path / "mypyllant", export)

    with (
        mypyllant_aioresponses(test_data),
        mock.patch(
            "custom_components.mypyllant.data_act.async_add_external_statistics"
        ) as add_statistics,
        mock.patch("myPyllant.api.MyPyllantAPI.get_data_act_export") as get_export,
    ):
        config_entry = config_entry_with_options(
            **{
                OPTION_FETCH_DATA_ACT: True,
                OPTION_DATA_ACT_NIGHTLY: True,
                OPTION_ENERGY_SOURCE: ENERGY_SOURCE_API,
                OPTION_UPDATE_INTERVAL_DAILY: 7200,
                OPTION_REFRESH_ENERGY_NIGHTLY: False,
                OPTION_FETCH_EEBUS: True,
            }
        )
        config_entry.add_to_hass(hass)
        await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()

        # A stored export is used without downloading
        get_export.assert_not_called()
        statistic_ids = [
            c.args[1]["statistic_id"] for c in add_statistics.call_args_list
        ]
        assert statistic_ids
        assert all(valid_statistic_id(s) for s in statistic_ids)
        assert any(
            s.endswith("_data_act_daily_compressor_runtime") for s in statistic_ids
        )
        energy_points = {
            c.args[1]["statistic_id"]: c.args[2]
            for c in add_statistics.call_args_list
            if "_data_act_daily_electrical_energy_" in c.args[1]["statistic_id"]
        }
        cop_points = {
            c.args[1]["statistic_id"]: c.args[2]
            for c in add_statistics.call_args_list
            if "_data_act_daily_cop_" in c.args[1]["statistic_id"]
        }
        if with_previous:
            assert len(energy_points) == 2
            assert len(cop_points) == 2
            day = parsed.start.astimezone(datetime.UTC).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            for mode in ("HEATING", "DOMESTIC_HOT_WATER"):
                rows = next(
                    v for k, v in energy_points.items() if k.endswith(mode.lower())
                )
                expected = (
                    sum(
                        parsed.energy_total(key)
                        for key in parsed.energy_keys()
                        if key[2] == "CONSUMED_ELECTRICAL_ENERGY" and key[3] == mode
                    )
                    / 1000
                )
                assert list(rows) == [
                    {"start": day, "mean": expected, "min": expected, "max": expected}
                ]
                cop_rows = next(
                    v for k, v in cop_points.items() if k.endswith(mode.lower())
                )
                assert cop_rows[0]["start"] == day
                assert cop_rows[0]["mean"] > 0
        else:
            assert not energy_points
            assert not cop_points

        states = {
            s.entity_id: s
            for s in hass.states.async_all()
            if s.entity_id.startswith(("sensor.", "binary_sensor."))
        }
        totals = [s for e, s in states.items() if e.endswith("_total")]
        assert totals
        heat_total = next(
            s for e, s in states.items() if "heat_generated_heating_total" in e
        )
        assert float(heat_total.state) > 0
        assert "reading_time" in heat_total.attributes
        assert any(
            e.endswith("daily_compressor_runtime") and float(s.state) > 0
            for e, s in states.items()
        )
        assert any(e.endswith("daily_heating_energy_efficiency") for e in states)
        assert any(e.endswith("eu_data_act_export") for e in states)
        assert any(e.endswith("daily_grid_load_limitation") for e in states)

        # Historical diagnostics must coexist with the two-hour API telemetry.
        coordinator = hass.data[DOMAIN][config_entry.entry_id]["daily_data_coordinator"]
        assert coordinator.uses_data_act is False
        assert coordinator.update_interval == datetime.timedelta(hours=2)
        assert config_entry.options[OPTION_FETCH_EEBUS] is True
        registry = er.async_get(hass)
        for system_id in coordinator.data:
            entity_id = registry.async_get_entity_id(
                "sensor", DOMAIN, f"{DOMAIN}_{system_id}_heating_energy_efficiency"
            )
            assert entity_id is not None
            current = hass.states.get(entity_id)
            assert current is not None
            for mode in ("heating", "domestic_hot_water"):
                for field in (
                    "energy_today_kwh",
                    "power_kw",
                    "period_start",
                    "period_end",
                ):
                    assert f"electrical_{mode}_{field}" in current.attributes
        historical = [
            s
            for e, s in states.items()
            if e.endswith("daily_heating_energy_efficiency")
        ]
        assert historical
        assert all(
            "data_start" in s.attributes and "data_end" in s.attributes
            for s in historical
        )

        await hass.config_entries.async_unload(config_entry.entry_id)
    await mocked_api.aiohttp_session.close()


@pytest.mark.parametrize("test_data", DATA_ACT_TEST_DATA)
async def test_data_act_energy_source(
    hass,
    mypyllant_aioresponses,
    mocked_api: MyPyllantAPI,
    test_data,
    tmp_path,
) -> None:
    hass.config.config_dir = str(tmp_path)
    export = fixture_export(test_data)
    store_export(tmp_path / "mypyllant", export)

    with (
        mypyllant_aioresponses(test_data),
        mock.patch(
            "custom_components.mypyllant.data_act.async_add_external_statistics"
        ),
        mock.patch(
            "myPyllant.api.MyPyllantAPI.get_data_by_device"
        ) as get_data_by_device,
    ):
        config_entry = config_entry_with_options(
            **{
                OPTION_FETCH_DATA_ACT: True,
                OPTION_ENERGY_SOURCE: ENERGY_SOURCE_DATA_ACT,
            }
        )
        config_entry.add_to_hass(hass)
        await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()

        get_data_by_device.assert_not_called()
        entry_data = hass.data[DOMAIN][config_entry.entry_id]
        daily = entry_data["daily_data_coordinator"]
        data_act: DataActCoordinator = entry_data["data_act_coordinator"]
        assert daily.uses_data_act is True
        assert data_act.data is not None

        system_id = next(iter(daily.data))
        checked = 0
        for de_index, devices_data in enumerate(daily.data[system_id]["devices_data"]):
            for da_index, device_data in enumerate(devices_data):
                key = (
                    system_id,
                    device_data.device.device_serial_number,
                    device_data.energy_type,
                    device_data.operation_mode,
                )
                sensor = DataSensor(system_id, de_index, da_index, daily)
                sensor.hass = hass
                assert sensor.state_class == SensorStateClass.TOTAL
                assert sensor.native_value == round(data_act.data.energy_total(key), -1)
                if device_data.data:
                    assert sensor.last_reset == device_data.data[0].start_date
                    checked += 1
        assert checked

        await hass.config_entries.async_unload(config_entry.entry_id)
    await mocked_api.aiohttp_session.close()


@pytest.mark.parametrize("test_data", DATA_ACT_TEST_DATA)
async def test_data_act_first_and_nightly_export(
    hass,
    mypyllant_aioresponses,
    mocked_api: MyPyllantAPI,
    test_data,
    tmp_path,
) -> None:
    hass.config.config_dir = str(tmp_path)
    export = fixture_export(test_data)

    with (
        mypyllant_aioresponses(test_data),
        mock.patch(
            "custom_components.mypyllant.data_act.async_add_external_statistics"
        ),
        mock.patch(
            "myPyllant.api.MyPyllantAPI.get_data_act_export", return_value=export
        ) as get_export,
    ):
        config_entry = config_entry_with_options(
            **{OPTION_FETCH_DATA_ACT: True, OPTION_DATA_ACT_NIGHTLY: True}
        )
        config_entry.add_to_hass(hass)
        await hass.config_entries.async_setup(config_entry.entry_id)
        # The first export runs as a background task
        await hass.async_block_till_done(wait_background_tasks=True)

        # Without a stored export, the first one is downloaded right away and its sensors are added
        assert get_export.call_count == 1
        assert stored_exports(tmp_path / "mypyllant")
        assert any(
            s.entity_id.endswith("daily_compressor_runtime")
            for s in hass.states.async_all()
        )

        async_fire_time_changed(
            hass,
            (dt_util.now() + datetime.timedelta(days=1)).replace(
                hour=DATA_ACT_NIGHTLY_HOUR,
                minute=nightly_minute(config_entry.entry_id),
                second=0,
                microsecond=0,
            ),
        )
        await hass.async_block_till_done()
        assert get_export.call_count == 2

        await hass.config_entries.async_unload(config_entry.entry_id)
    await mocked_api.aiohttp_session.close()


@pytest.mark.parametrize("test_data", DATA_ACT_TEST_DATA)
async def test_data_act_service_updates_sensors(
    hass,
    mypyllant_aioresponses,
    mocked_api: MyPyllantAPI,
    test_data,
    tmp_path,
) -> None:
    hass.config.config_dir = str(tmp_path)
    export = fixture_export(test_data)
    store_export(tmp_path / "mypyllant", export)

    with (
        mypyllant_aioresponses(test_data),
        mock.patch(
            "custom_components.mypyllant.data_act.async_add_external_statistics"
        ),
        mock.patch(
            "myPyllant.api.MyPyllantAPI.get_data_act_export", return_value=export
        ) as get_export,
    ):
        config_entry = config_entry_with_options(**{OPTION_FETCH_DATA_ACT: True})
        config_entry.add_to_hass(hass)
        await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
        data_act: DataActCoordinator = hass.data[DOMAIN][config_entry.entry_id][
            "data_act_coordinator"
        ]
        listener = mock.Mock()
        data_act.async_add_listener(listener)

        result = await hass.services.async_call(
            DOMAIN,
            SERVICE_DATA_ACT_EXPORT,
            {},
            blocking=True,
            return_response=True,
        )
        assert get_export.call_count == 1
        assert result["file"].endswith(export.file_name)
        assert json.loads(Path(result["file"]).read_text())["system_ids"]
        listener.assert_called()

        await hass.config_entries.async_unload(config_entry.entry_id)
    await mocked_api.aiohttp_session.close()


async def test_options_data_act_required(hass) -> None:
    config_entry = get_config_entry()
    config_entry.add_to_hass(hass)
    for user_input in (
        {OPTION_DATA_ACT_NIGHTLY: True},
        {OPTION_ENERGY_SOURCE: ENERGY_SOURCE_DATA_ACT},
    ):
        result = await hass.config_entries.options.async_init(config_entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], user_input=user_input
        )
        assert result["type"] == data_entry_flow.FlowResultType.FORM
        assert result["errors"] == {"base": "data_act_required"}

    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            OPTION_FETCH_DATA_ACT: True,
            OPTION_DATA_ACT_NIGHTLY: True,
            OPTION_ENERGY_SOURCE: ENERGY_SOURCE_DATA_ACT,
        },
    )
    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert config_entry.options[OPTION_ENERGY_SOURCE] == ENERGY_SOURCE_DATA_ACT


@pytest.mark.parametrize("test_data", DATA_ACT_TEST_DATA)
async def test_import_series_statistics(hass, test_data) -> None:
    """
    Runs Home Assistant's own validation of statistic ids, units and timestamps, without a recorder
    """
    from custom_components.mypyllant.data_act import async_import_series_statistics

    data = fixture_export(test_data).parse()
    with mock.patch(
        "homeassistant.components.recorder.statistics.get_instance"
    ) as get_instance:
        async_import_series_statistics(hass, data, mock.Mock(data=[]))
    imports = get_instance.return_value.async_import_statistics.call_args_list
    assert len(imports) == len(data.series)
    metadata = {c.args[0]["statistic_id"]: c.args[0] for c in imports}
    names = [m["name"] for m in metadata.values()]
    assert len(names) == len(set(names)), "Every statistic needs its own name"
    assert all(key.name in SERIES_NAMES for key in data.series)
    key, values = next(
        (k, v) for k, v in data.series.items() if k.name == "CompressorFrequencySignal"
    )
    statistic_id = f"{DOMAIN}:{statistic_slug(key.system_id, key.device_id, key.name)}"
    assert metadata[statistic_id]["unit_class"] == "frequency"
    statistics = next(
        list(c.args[1]) for c in imports if c.args[0]["statistic_id"] == statistic_id
    )
    assert len(statistics) == 24
    assert max(s["max"] for s in statistics) == max(v for _, v in values)


DAILY_DAY = datetime.datetime(2026, 12, 14, tzinfo=datetime.UTC)
ELECTRIC = "CONSUMED_ELECTRICAL_ENERGY"
ENVIRONMENT = "EARNED_ENVIRONMENT_ENERGY"
GENERATED = "HEAT_GENERATED"


def daily_history_fixture():
    devices = []
    data = DataActData(
        system_ids=["system"],
        start=DAILY_DAY + datetime.timedelta(minutes=1),
        end=DAILY_DAY + datetime.timedelta(hours=23, minutes=59),
    )
    for serial, co, dhw, environment_co, environment_dhw in (
        ("outdoor", 10000, 4000, 22000, 8000),
        ("indoor", 2000, 0, None, None),
    ):
        streams = []
        for mode, consumed, environment in (
            ("HEATING", co, environment_co),
            ("DOMESTIC_HOT_WATER", dhw, environment_dhw),
        ):
            streams.append(
                SimpleNamespace(
                    value_type=GENERATED, energy_type=None, operation_mode=mode
                )
            )
            for kind, delta in ((ELECTRIC, consumed), (ENVIRONMENT, environment)):
                if delta is None:
                    continue
                streams.append(
                    SimpleNamespace(
                        value_type=kind, energy_type=None, operation_mode=mode
                    )
                )
                key = ("system", serial, kind, mode)
                data.previous_energy_readings[key] = EnergyReading(
                    "system",
                    serial,
                    "ebus",
                    kind,
                    mode,
                    DAILY_DAY - datetime.timedelta(minutes=30),
                    100000,
                )
                for hour in range(24):
                    data.energy_readings.append(
                        EnergyReading(
                            "system",
                            serial,
                            "ebus",
                            kind,
                            mode,
                            DAILY_DAY + datetime.timedelta(hours=hour, minutes=30),
                            100000 + (delta if hour == 23 else 0),
                        )
                    )
        devices.append(
            SimpleNamespace(
                device_serial_number=serial,
                device_uuid=serial,
                name_display=serial,
                data=streams,
            )
        )
    data.device_summaries.append(
        DeviceSummary(
            system_id="system",
            device_id="outdoor",
            device_serial_number="outdoor",
            ebus_id="ebus",
            compressor_runtime=datetime.timedelta(hours=8),
            compressor_runtime_heating=datetime.timedelta(hours=6),
            compressor_runtime_domestic_hot_water=datetime.timedelta(hours=2),
            compressor_starts=4,
            compressor_frequency_mean=35,
            compressor_frequency_max=55,
        )
    )
    system = SimpleNamespace(
        id="system", devices=devices, home=SimpleNamespace(home_name="Fixture")
    )
    return data, system


def test_daily_energy_and_cop_uses_both_devices_and_explicit_zero():
    data, system = daily_history_fixture()
    assert daily_electrical_and_cop(data, system, "HEATING", DAILY_DAY) == (12.0, 2.83)
    assert daily_electrical_and_cop(data, system, "DOMESTIC_HOT_WATER", DAILY_DAY) == (
        4.0,
        3.0,
    )
    assert (
        complete_daily_meter_wh(
            data, ("system", "indoor", ELECTRIC, "DOMESTIC_HOT_WATER"), DAILY_DAY
        )
        == 0
    )


@pytest.mark.parametrize(
    "problem", ["first_export", "gap", "missing_hour", "reset", "missing_device"]
)
def test_daily_energy_does_not_invent_complete_day(problem):
    data, system = daily_history_fixture()
    key = ("system", "outdoor", ELECTRIC, "HEATING")
    if problem == "first_export":
        data.previous_energy_readings.clear()
    elif problem == "gap":
        data.previous_energy_readings[key].timestamp -= datetime.timedelta(days=1)
    elif problem == "missing_hour":
        data.energy_readings = [
            r
            for r in data.energy_readings
            if not (r.key == key and r.timestamp.hour == 5)
        ]
    elif problem == "reset":
        next(
            r for r in data.energy_readings if r.key == key and r.timestamp.hour == 12
        ).value = 1
    else:
        data.energy_readings = [r for r in data.energy_readings if r.key != key]
    assert daily_electrical_and_cop(data, system, "HEATING", DAILY_DAY) == (None, None)


def test_missing_thermal_meter_retains_electrical_energy():
    data, system = daily_history_fixture()
    data.previous_energy_readings.pop(("system", "outdoor", ENVIRONMENT, "HEATING"))
    assert daily_electrical_and_cop(data, system, "HEATING", DAILY_DAY) == (12.0, None)


async def test_daily_history_actual_recorder_metadata(hass):
    data, system = daily_history_fixture()
    coordinator = SimpleNamespace(data=[system])
    with mock.patch(
        "homeassistant.components.recorder.statistics.get_instance"
    ) as get_instance:
        async_import_daily_history(hass, data, coordinator)
        async_import_daily_history(hass, data, coordinator)
    calls = get_instance.return_value.async_import_statistics.call_args_list
    ids = {c.args[0]["statistic_id"]: c for c in calls}
    assert len(calls) == 2 * len(ids) == 20
    expected = {
        "system_data_act_daily_electrical_energy_heating": 12.0,
        "system_data_act_daily_electrical_energy_domestic_hot_water": 4.0,
        "system_data_act_daily_cop_heating": 2.83,
        "system_data_act_daily_cop_domestic_hot_water": 3.0,
        "system_outdoor_data_act_daily_compressor_runtime": 8.0,
        "system_outdoor_data_act_daily_compressor_runtime_heating": 6.0,
        "system_outdoor_data_act_daily_compressor_runtime_dhw": 2.0,
        "system_outdoor_data_act_daily_compressor_starts": 4,
        "system_outdoor_data_act_daily_compressor_frequency_mean": 35,
        "system_outdoor_data_act_daily_compressor_frequency_max": 55,
    }
    for suffix, value in expected.items():
        meta, stats = ids[f"{DOMAIN}:{suffix}"].args[:2]
        assert meta["has_sum"] is False
        assert list(stats) == [
            {"start": DAILY_DAY, "mean": value, "min": value, "max": value}
        ]
    assert all(valid_statistic_id(key) for key in ids)


async def test_first_export_imports_compressor_but_not_partial_daily_energy(hass):
    data, system = daily_history_fixture()
    data.previous_energy_readings.clear()
    with mock.patch(
        "homeassistant.components.recorder.statistics.get_instance"
    ) as get_instance:
        async_import_daily_history(hass, data, SimpleNamespace(data=[system]))
    ids = [
        c.args[0]["statistic_id"]
        for c in get_instance.return_value.async_import_statistics.call_args_list
    ]
    assert len(ids) == 6
    assert all("compressor_" in key for key in ids)
