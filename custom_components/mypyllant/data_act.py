"""
Sensors and long-term statistics from Vaillant's EU Data Act portal

The portal exports the previous day's raw data (energy meters, eBUS readings), so everything here is at least a day old.
Values are shown as daily summaries and imported as hourly statistics with their original timestamps.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from math import isfinite
from pathlib import Path
from typing import TYPE_CHECKING, Any

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.components.recorder.statistics import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
    async_add_external_statistics,
)
from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    PERCENTAGE,
    EntityCategory,
    UnitOfEnergy,
    UnitOfFrequency,
    UnitOfPressure,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
)
from myPyllant.data_act import (
    MAX_SAMPLE_GAP,
    DataActData,
    DataActExport,
    DataPointReading,
    DeviceSummary,
    EnergyKey,
    EnergyReading,
    SystemSummary,
)

from .const import (
    DATA_ACT_EXPORT_DIR,
    DATA_ACT_KEEP_EXPORTS,
    DOMAIN,
)

if TYPE_CHECKING:
    from myPyllant.api import MyPyllantAPI
    from myPyllant.models import Device, System

    from .coordinator import SystemCoordinator

_LOGGER = logging.getLogger(__name__)

EXPORT_FILE_RE = re.compile(r"^euda-data-\d{4}-\d{2}-\d{2}\.json$")

# Names and statistic metadata of the eBUS time series parsed by myPyllant
SERIES_NAMES = {
    "CompressorFrequencySignal": "Compressor Frequency",
    "FanUnitAirInletTemperature": "Air Inlet Temperature",
    "FlowTemperatureSensor": "Flow Temperature",
    "ReturnTemperatureSensor": "Return Temperature",
    "BuildPumpPWM": "Pump PWM",
    "waterPressure": "Water Pressure",
    # Status values of boilers (and the hydraulic module of heat pumps)
    "flowTemperature": "Flow Temperature (Status)",
    "returnTemperature": "Return Temperature (Status)",
    "modulationValue1": "Modulation",
    "modulationValue2": "Modulation 2",
}
UNIT_CLASSES = {
    UnitOfTemperature.CELSIUS: "temperature",
    UnitOfPressure.BAR: "pressure",
    UnitOfFrequency.HERTZ: "frequency",
    PERCENTAGE: "unitless",
}


def export_dir(hass: HomeAssistant) -> Path:
    return Path(hass.config.path(DATA_ACT_EXPORT_DIR))


def stored_exports(directory: Path) -> list[Path]:
    """
    Stored exports, oldest first
    """
    if not directory.is_dir():
        return []
    return sorted(p for p in directory.iterdir() if EXPORT_FILE_RE.match(p.name))


def store_export(directory: Path, export: DataActExport) -> Path:
    """
    Writes an export and deletes all but the newest DATA_ACT_KEEP_EXPORTS
    """
    directory.mkdir(exist_ok=True)
    path = directory / export.file_name
    with path.open("w") as fh:
        json.dump(export.to_dict(), fh)
    for old in stored_exports(directory)[:-DATA_ACT_KEEP_EXPORTS]:
        _LOGGER.debug("Deleting old EU Data Act export %s", old)
        old.unlink(missing_ok=True)
    return path


def load_export(path: Path) -> DataActExport:
    with path.open() as fh:
        return DataActExport.from_dict(json.load(fh))


@dataclass
class DataActDataWithHistory(DataActData):
    """The latest export and independently validated UTC-day history."""

    daily_history: list[DataActData] = field(default_factory=list)


def utc_day(timestamp: datetime) -> datetime:
    return timestamp.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)


def complete_signal_day(readings: list[DataPointReading], day: datetime) -> bool:
    timestamps = sorted({reading.timestamp.astimezone(UTC) for reading in readings})
    return (
        len({timestamp.hour for timestamp in timestamps}) == 24
        and timestamps[0] - day <= MAX_SAMPLE_GAP
        and day + timedelta(days=1) - timestamps[-1] <= MAX_SAMPLE_GAP
        and all(
            following - current <= MAX_SAMPLE_GAP
            for current, following in pairwise(timestamps)
        )
    )


def parse_daily_history(
    export: DataActExport, data: DataActData, previous: DataActExport | None
) -> list[DataActData]:
    """Partition an overlapping portal export by UTC day and meter/signal coverage."""
    energy_by_day: dict[datetime, list[EnergyReading]] = defaultdict(list)
    baseline_candidates: dict[datetime, dict[EnergyKey, list[EnergyReading]]] = (
        defaultdict(lambda: defaultdict(list))
    )
    for reading in data.energy_readings:
        energy_by_day[utc_day(reading.timestamp)].append(reading)
    for reading in [
        *(previous.energy_readings() if previous else []),
        *data.energy_readings,
    ]:
        if reading.timestamp.astimezone(UTC).hour == 23:
            next_day = utc_day(reading.timestamp) + timedelta(days=1)
            baseline_candidates[next_day][reading.key].append(reading)

    signal_names = {
        "flameCompressor",
        "flameCompressorOnInHeating",
        "flameCompressorOnInTankLoading",
        "CompressorFrequencySignal",
    }
    signals_by_day: dict[
        datetime, dict[tuple[str, str], dict[str, list[DataPointReading]]]
    ] = defaultdict(lambda: defaultdict(lambda: defaultdict(list)))
    for sample in export.data_point_readings():
        if sample.name in signal_names:
            signals_by_day[utc_day(sample.timestamp)][
                sample.system_id, sample.device_id
            ][sample.name].append(sample)

    days = []
    for day in sorted(energy_by_day.keys() | signals_by_day.keys()):
        readings = energy_by_day[day]
        baseline = {}
        for key, candidates in baseline_candidates[day].items():
            latest = max(candidates, key=lambda reading: reading.timestamp)
            if all(
                candidate.value == latest.value
                for candidate in candidates
                if candidate.timestamp == latest.timestamp
            ):
                baseline[key] = latest

        timestamps = [reading.timestamp for reading in readings]
        summaries = []
        for signals in signals_by_day[day].values():
            complete = {}
            for name, samples in signals.items():
                timestamps.extend(sample.timestamp for sample in samples)
                if not complete_signal_day(samples, day):
                    continue
                if name == "CompressorFrequencySignal":
                    valid = all(
                        (value := sample.numeric_value) is not None
                        and isfinite(value)
                        and value >= 0
                        for sample in samples
                    )
                else:
                    valid = all(sample.is_on is not None for sample in samples)
                if valid:
                    complete[name] = samples
            if "flameCompressor" in complete:
                summaries.append(
                    DeviceSummary.from_readings(
                        sorted(
                            (
                                sample
                                for samples in complete.values()
                                for sample in samples
                            ),
                            key=lambda sample: sample.timestamp,
                        )
                    )
                )

        days.append(
            DataActData(
                system_ids=data.system_ids,
                start=min(timestamps),
                end=max(timestamps),
                energy_readings=readings,
                previous_energy_readings=baseline,
                device_summaries=summaries,
            )
        )
    return days


def parse_export(
    directory: Path, export: DataActExport | None = None
) -> DataActData | None:
    """
    Parses an export, or the newest stored one, with the stored export before it as baseline for energy meters

    If days are missing in between, their energy is counted in the first hour
    """
    files = stored_exports(directory)
    if export is None:
        if not files:
            return None
        export = load_export(files[-1])
    if not export.records:
        return None
    previous_files = [f for f in files if f.name < export.file_name]
    previous = load_export(previous_files[-1]) if previous_files else None
    data = export.parse(previous)
    return DataActDataWithHistory(
        system_ids=data.system_ids,
        start=data.start,
        end=data.end,
        energy_readings=data.energy_readings,
        previous_energy_readings=data.previous_energy_readings,
        series=data.series,
        device_summaries=data.device_summaries,
        system_summaries=data.system_summaries,
        daily_history=parse_daily_history(export, data, previous),
    )


def nightly_minute(entry_id: str) -> int:
    """
    Spreads the nightly export of all installations over an hour
    """
    return (
        int(hashlib.sha1(entry_id.encode(), usedforsecurity=False).hexdigest(), 16) % 60
    )


class DataActCoordinator(DataUpdateCoordinator[DataActData | None]):
    """
    Holds the parsed newest export, it's only updated by `async_fetch()`
    """

    def __init__(self, hass: HomeAssistant, api: MyPyllantAPI, entry: ConfigEntry):
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name="myVAILLANT EU Data Act",
            update_interval=None,
        )
        self.api = api
        self.energy_meters: dict[EnergyKey, EnergyReading] = {}

    def _set_data(self, data: DataActData | None) -> None:
        self.energy_meters = data.latest_energy_readings() if data else {}
        self.async_set_updated_data(data)

    async def async_load_stored(self) -> None:
        """
        Loads the newest stored export, without downloading anything
        """
        try:
            data = await self.hass.async_add_executor_job(
                parse_export, export_dir(self.hass)
            )
        except OSError, ValueError, KeyError:
            _LOGGER.warning("Could not load stored EU Data Act export", exc_info=True)
            data = None
        self._set_data(data)

    async def async_fetch(self) -> tuple[DataActExport, Path]:
        """
        Downloads, stores and parses the previous day's export

        Raises the errors of `MyPyllantAPI.get_data_act_export()`
        """
        export = await self.api.get_data_act_export()
        path, data = await self.hass.async_add_executor_job(
            store_and_parse_export, export_dir(self.hass), export
        )
        self._set_data(data)
        return export, path

    async def _async_update_data(self) -> DataActData | None:
        return self.data


def store_and_parse_export(
    directory: Path, export: DataActExport
) -> tuple[Path, DataActData | None]:
    path = store_export(directory, export)
    return path, parse_export(directory, export)


def find_system(system_coordinator: SystemCoordinator, system_id: str) -> System | None:
    return next((s for s in system_coordinator.data or [] if s.id == system_id), None)


def find_device(
    system: System | None,
    device_uuid: str | None = None,
    serial_number: str | None = None,
) -> tuple[int, Device] | tuple[None, None]:
    if system is None:
        return None, None
    for index, device in enumerate(system.devices):
        if (device_uuid and device.device_uuid == device_uuid) or (
            serial_number and device.device_serial_number == serial_number
        ):
            return index, device
    return None, None


def home_name(system: System | None) -> str:
    if system is None:
        return ""
    return system.home.home_name or system.home.nomenclature


def statistic_slug(*parts: str) -> str:
    slug = "_".join(re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", p) for p in parts).lower()
    slug = re.sub(r"[^a-z0-9]+", "_", slug)
    return re.sub(r"_+", "_", slug).strip("_")


def complete_daily_meter_wh(
    data: DataActData, key: EnergyKey, day: datetime
) -> float | None:
    """Use a previous-day baseline and a complete, monotonic UTC day's meter readings."""
    previous = data.previous_energy_readings.get(key)
    if previous is None:
        return None
    prior_hour = previous.timestamp.astimezone(UTC).replace(
        minute=0, second=0, microsecond=0
    )
    if prior_hour != day - timedelta(hours=1):
        return None
    readings = sorted(
        (reading for reading in data.energy_readings if reading.key == key),
        key=lambda reading: reading.timestamp,
    )
    hours = {
        reading.timestamp.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
        for reading in readings
    }
    if hours != {day + timedelta(hours=hour) for hour in range(24)}:
        return None
    last = previous
    if not isfinite(last.value) or last.value < 0:
        return None
    for reading in readings:
        if (
            not isfinite(reading.value)
            or reading.value < last.value
            or (reading.timestamp == last.timestamp and reading.value != last.value)
        ):
            return None
        last = reading
    return last.value - previous.value


def expected_energy_keys(system: System, energy_type: str, mode: str) -> set[EnergyKey]:
    return {
        (system.id, device.device_serial_number, energy_type, mode)
        for device in system.devices
        if any(
            (stream.value_type or stream.energy_type) == energy_type
            and stream.operation_mode == mode
            for stream in device.data
        )
    }


def daily_electrical_and_cop(
    data: DataActData, system: System, mode: str, day: datetime
) -> tuple[float | None, float | None]:
    """Return complete daily kWh and COP, using each active device once."""
    electricity = expected_energy_keys(system, "CONSUMED_ELECTRICAL_ENERGY", mode)
    if not electricity:
        return None, None
    electrical_values = [complete_daily_meter_wh(data, key, day) for key in electricity]
    if any(value is None for value in electrical_values):
        return None, None
    consumed = sum(value for value in electrical_values if value is not None)
    if consumed == 0:
        return 0.0, None

    direct = data.last_readings()
    environment = expected_energy_keys(system, "EARNED_ENVIRONMENT_ENERGY", mode)
    heat_meters = expected_energy_keys(system, "HEAT_GENERATED", mode)
    if {key[:2] for key in heat_meters} != {key[:2] for key in electricity}:
        return consumed / 1000, None
    generated = 0.0
    for key in heat_meters:
        if key in direct:
            sources = {key}
        else:
            electricity_key = (key[0], key[1], "CONSUMED_ELECTRICAL_ENERGY", mode)
            environment_key = (key[0], key[1], "EARNED_ENVIRONMENT_ENERGY", mode)
            sources = {electricity_key}
            if environment_key in environment or environment_key in direct:
                sources.add(environment_key)
            if key not in data.energy_keys():
                return consumed / 1000, None
        values = [complete_daily_meter_wh(data, source, day) for source in sources]
        if any(value is None for value in values):
            return consumed / 1000, None
        generated += sum(value for value in values if value is not None)
    return consumed / 1000, round(generated / consumed, 2)


@callback
def async_import_daily_history(
    hass: HomeAssistant,
    data: DataActData,
    system_coordinator: SystemCoordinator,
) -> None:
    """Record one point per completed export day, independently of the live API."""
    if data.start is None or data.end is None:
        return
    start = data.start.astimezone(UTC)
    end = data.end.astimezone(UTC)
    if start.date() != end.date() or start.hour != 0 or end.hour != 23:
        return
    day = start.replace(hour=0, minute=0, second=0, microsecond=0)

    def write_statistic(
        parts: tuple[str, ...],
        title: str,
        value: float | None,
        unit: str | None,
        unit_class: str | None,
    ) -> None:
        if value is None or not isfinite(value):
            return
        statistic_id = f"{DOMAIN}:{statistic_slug(*parts)}"
        try:
            async_add_external_statistics(
                hass,
                StatisticMetaData(
                    mean_type=StatisticMeanType.ARITHMETIC,
                    has_sum=False,
                    name=f"{title} (EU Data Act, daily UTC)",
                    source=DOMAIN,
                    statistic_id=statistic_id,
                    unit_class=unit_class,
                    unit_of_measurement=unit,
                ),
                [StatisticData(start=day, mean=value, min=value, max=value)],
            )
        except Exception:
            _LOGGER.warning(
                "Could not import daily EU Data Act statistic %s",
                statistic_id,
                exc_info=True,
            )

    for system_id in data.system_ids:
        system = find_system(system_coordinator, system_id)
        if system is None:
            continue
        for mode, label in (
            ("HEATING", "Heating"),
            ("DOMESTIC_HOT_WATER", "Domestic Hot Water"),
        ):
            energy, cop = daily_electrical_and_cop(data, system, mode, day)
            system_prefix = (system_id, "data_act_daily")
            write_statistic(
                (*system_prefix, "electrical_energy", mode),
                f"{home_name(system)} {label} Electrical Energy",
                energy,
                UnitOfEnergy.KILO_WATT_HOUR,
                "energy",
            )
            write_statistic(
                (*system_prefix, "cop", mode),
                f"{home_name(system)} {label} COP",
                cop,
                None,
                None,
            )
        for summary in data.device_summaries:
            if summary.system_id != system_id:
                continue
            de_index, device = find_device(
                system,
                device_uuid=summary.device_id,
                serial_number=summary.device_serial_number,
            )
            if device is None:
                continue
            device_prefix = (system_id, summary.device_id, "data_act_daily")
            title = f"{home_name(system)} Device {de_index} {device.name_display}"
            for key, label, value, unit, unit_class in (
                (
                    "compressor_runtime",
                    "Compressor Runtime",
                    _hours(summary.compressor_runtime),
                    UnitOfTime.HOURS,
                    "duration",
                ),
                (
                    "compressor_runtime_heating",
                    "Compressor Runtime Heating",
                    _hours(summary.compressor_runtime_heating),
                    UnitOfTime.HOURS,
                    "duration",
                ),
                (
                    "compressor_runtime_dhw",
                    "Compressor Runtime DHW",
                    _hours(summary.compressor_runtime_domestic_hot_water),
                    UnitOfTime.HOURS,
                    "duration",
                ),
                (
                    "compressor_starts",
                    "Compressor Starts",
                    summary.compressor_starts,
                    None,
                    None,
                ),
                (
                    "compressor_frequency_mean",
                    "Compressor Frequency Mean",
                    summary.compressor_frequency_mean,
                    UnitOfFrequency.HERTZ,
                    "frequency",
                ),
                (
                    "compressor_frequency_max",
                    "Compressor Frequency Max",
                    summary.compressor_frequency_max,
                    UnitOfFrequency.HERTZ,
                    "frequency",
                ),
            ):
                write_statistic(
                    (*device_prefix, key), f"{title} {label}", value, unit, unit_class
                )


@callback
def async_import_series_statistics(
    hass: HomeAssistant,
    data: DataActData | None,
    system_coordinator: SystemCoordinator,
) -> None:
    """
    Imports eBUS time series as hourly mean/min/max statistics with their original timestamps
    """
    if data is None:
        return
    for key, values in data.series.items():
        hourly: dict[datetime, list[float]] = {}
        for timestamp, value in values:
            hour = timestamp.replace(minute=0, second=0, microsecond=0)
            hourly.setdefault(hour, []).append(value)
        if not hourly:
            continue
        system = find_system(system_coordinator, key.system_id)
        de_index, device = find_device(system, device_uuid=key.device_id)
        device_name = (
            f"Device {de_index} {device.name_display}"
            if device is not None
            else key.ebus_id
        )
        statistic_id = (
            f"{DOMAIN}:{statistic_slug(key.system_id, key.device_id, key.name)}"
        )
        try:
            async_add_external_statistics(
                hass,
                StatisticMetaData(
                    mean_type=StatisticMeanType.ARITHMETIC,
                    has_sum=False,
                    name=f"{home_name(system)} {device_name} "
                    f"{SERIES_NAMES.get(key.name, key.name)} (EU Data Act)".strip(),
                    source=DOMAIN,
                    statistic_id=statistic_id,
                    unit_class=UNIT_CLASSES.get(key.unit),
                    unit_of_measurement=key.unit,
                ),
                [
                    StatisticData(
                        start=hour,
                        mean=round(sum(v) / len(v), 2),
                        min=min(v),
                        max=max(v),
                    )
                    for hour, v in sorted(hourly.items())
                ],
            )
        except Exception:
            _LOGGER.warning(
                "Could not import EU Data Act statistics %s",
                statistic_id,
                exc_info=True,
            )
    days = data.daily_history if isinstance(data, DataActDataWithHistory) else [data]
    for day in days:
        try:
            async_import_daily_history(hass, day, system_coordinator)
        except Exception:
            _LOGGER.warning("Could not import daily EU Data Act history", exc_info=True)


class DataActEntity(CoordinatorEntity[DataActCoordinator]):
    """
    Entity of a system, or of one of its devices, with values from the newest EU Data Act export
    """

    def __init__(
        self,
        coordinator: DataActCoordinator,
        system_coordinator: SystemCoordinator,
        system_id: str,
        device_uuid: str | None = None,
        serial_number: str | None = None,
        ebus_id: str | None = None,
    ) -> None:
        super().__init__(coordinator)
        self.system_id = system_id
        self.system = find_system(system_coordinator, system_id)
        self.de_index: int | None
        self.device: Device | None
        self.de_index, self.device = find_device(
            self.system, device_uuid, serial_number
        )
        self.ebus_id = ebus_id

    @property
    def name_prefix(self) -> str:
        if self.device is not None:
            return f"{home_name(self.system)} Device {self.de_index} {self.device.name_display}"
        if self.ebus_id:
            return f"{home_name(self.system)} {self.ebus_id}"
        return home_name(self.system)

    @property
    def id_infix(self) -> str:
        if self.device is not None:
            return f"{self.system_id}_device_{self.device.device_uuid}"
        if self.ebus_id:
            return f"{self.system_id}_{self.ebus_id}"
        return f"{self.system_id}_home"

    @property
    def device_info(self) -> DeviceInfo:
        if self.device is not None:
            return DeviceInfo(
                identifiers={
                    (DOMAIN, f"{self.system_id}_device_{self.device.device_uuid}")
                }
            )
        return DeviceInfo(identifiers={(DOMAIN, f"{self.system_id}_home")})

    @property
    def available(self) -> bool:
        return super().available and self.coordinator.data is not None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if self.coordinator.data is None:
            return None
        return {
            "data_start": self.coordinator.data.start,
            "data_end": self.coordinator.data.end,
        }


class DataActEnergyMeterSensor(DataActEntity, SensorEntity):
    """
    Lifetime energy meter, as shown on the device

    Without state class, its statistics would count yesterday's energy at the time of the download.
    The hourly statistics of the energy sensors are the ones for the energy dashboard.
    """

    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_native_unit_of_measurement = UnitOfEnergy.WATT_HOUR
    _attr_suggested_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_suggested_display_precision = 0

    def __init__(
        self,
        coordinator: DataActCoordinator,
        system_coordinator: SystemCoordinator,
        key: EnergyKey,
    ) -> None:
        self.key = key
        reading = coordinator.energy_meters[key]
        super().__init__(
            coordinator,
            system_coordinator,
            key[0],
            serial_number=key[1],
            ebus_id=reading.ebus_id,
        )

    @property
    def reading(self) -> EnergyReading | None:
        return self.coordinator.energy_meters.get(self.key)

    @property
    def name(self) -> str:
        energy_type = self.key[2].replace("_", " ").title()
        operation_mode = self.key[3].replace("_", " ").title()
        return f"{self.name_prefix} {energy_type} {operation_mode} Total"

    @property
    def unique_id(self) -> str:
        return f"{DOMAIN}_{self.id_infix}_data_act_{self.key[2]}_{self.key[3]}_total".lower()

    @property
    def native_value(self) -> float | None:
        return self.reading.value if self.reading else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        attributes = super().extra_state_attributes or {}
        if self.reading:
            attributes["reading_time"] = self.reading.timestamp
        return attributes


def _hours(value: timedelta | None) -> float | None:
    return round(value.total_seconds() / 3600, 2) if value is not None else None


@dataclass(frozen=True)
class SummaryDescription:
    key: str
    name: str
    value_fn: Callable[[Any], Any]
    unit: str | None = None
    device_class: SensorDeviceClass | None = None
    state_class: SensorStateClass | None = SensorStateClass.MEASUREMENT
    attributes_fn: Callable[[Any], dict[str, Any]] | None = None
    entity_category: EntityCategory | None = None


DEVICE_SUMMARIES: tuple[SummaryDescription, ...] = (
    SummaryDescription(
        "daily_compressor_runtime",
        "Daily Compressor Runtime",
        lambda s: _hours(s.compressor_runtime),
        UnitOfTime.HOURS,
        SensorDeviceClass.DURATION,
        attributes_fn=lambda s: {
            "status_minutes": {
                status: round(d.total_seconds() / 60)
                for status, d in s.status_durations.items()
            }
        },
    ),
    SummaryDescription(
        "daily_compressor_runtime_heating",
        "Daily Compressor Runtime Heating",
        lambda s: _hours(s.compressor_runtime_heating),
        UnitOfTime.HOURS,
        SensorDeviceClass.DURATION,
    ),
    SummaryDescription(
        "daily_compressor_runtime_domestic_hot_water",
        "Daily Compressor Runtime Domestic Hot Water",
        lambda s: _hours(s.compressor_runtime_domestic_hot_water),
        UnitOfTime.HOURS,
        SensorDeviceClass.DURATION,
    ),
    SummaryDescription(
        "daily_compressor_starts",
        "Daily Compressor Starts",
        lambda s: s.compressor_starts,
    ),
    SummaryDescription(
        "daily_mean_compressor_frequency",
        "Daily Mean Compressor Frequency",
        lambda s: s.compressor_frequency_mean,
        UnitOfFrequency.HERTZ,
        SensorDeviceClass.FREQUENCY,
    ),
    SummaryDescription(
        "daily_max_compressor_frequency",
        "Daily Max Compressor Frequency",
        lambda s: s.compressor_frequency_max,
        UnitOfFrequency.HERTZ,
        SensorDeviceClass.FREQUENCY,
    ),
    SummaryDescription(
        "daily_mean_air_inlet_temperature",
        "Daily Mean Air Inlet Temperature",
        lambda s: s.air_inlet_temperature_mean,
        UnitOfTemperature.CELSIUS,
        SensorDeviceClass.TEMPERATURE,
        attributes_fn=lambda s: {
            "min": s.air_inlet_temperature_min,
            "max": s.air_inlet_temperature_max,
        },
    ),
    SummaryDescription(
        "daily_min_water_pressure",
        "Daily Min Water Pressure",
        lambda s: s.water_pressure_min,
        UnitOfPressure.BAR,
        SensorDeviceClass.PRESSURE,
    ),
    SummaryDescription(
        "compressor_operating_hours",
        "Compressor Operating Hours",
        lambda s: s.compressor_operating_hours,
        UnitOfTime.HOURS,
        SensorDeviceClass.DURATION,
        SensorStateClass.TOTAL_INCREASING,
    ),
    SummaryDescription(
        "daily_faults",
        "Daily Faults",
        lambda s: len(s.faults) if s.faults is not None else None,
        attributes_fn=lambda s: {"fault_codes": s.faults},
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
)

SYSTEM_SUMMARIES: tuple[SummaryDescription, ...] = (
    SummaryDescription(
        "daily_heating_energy_efficiency",
        "Daily Heating Energy Efficiency",
        lambda s: s.heating_efficiency,
    ),
    SummaryDescription(
        "daily_domestic_hot_water_energy_efficiency",
        "Daily Domestic Hot Water Energy Efficiency",
        lambda s: s.domestic_hot_water_efficiency,
    ),
)


class DataActSummarySensor(DataActEntity, SensorEntity):
    def __init__(
        self,
        coordinator: DataActCoordinator,
        system_coordinator: SystemCoordinator,
        description: SummaryDescription,
        system_id: str,
        device_uuid: str | None = None,
        ebus_id: str | None = None,
    ) -> None:
        super().__init__(
            coordinator,
            system_coordinator,
            system_id,
            device_uuid=device_uuid,
            ebus_id=ebus_id,
        )
        self.description = description
        self.device_uuid = device_uuid
        self._attr_native_unit_of_measurement = description.unit
        self._attr_device_class = description.device_class
        self._attr_state_class = description.state_class
        self._attr_entity_category = description.entity_category

    @property
    def summary(self) -> DeviceSummary | SystemSummary | None:
        if self.coordinator.data is None:
            return None
        if self.device_uuid is None:
            return next(
                (
                    s
                    for s in self.coordinator.data.system_summaries
                    if s.system_id == self.system_id
                ),
                None,
            )
        return next(
            (
                s
                for s in self.coordinator.data.device_summaries
                if s.device_id == self.device_uuid
            ),
            None,
        )

    @property
    def name(self) -> str:
        return f"{self.name_prefix} {self.description.name}"

    @property
    def unique_id(self) -> str:
        return f"{DOMAIN}_{self.id_infix}_data_act_{self.description.key}"

    @property
    def native_value(self) -> Any:
        summary = self.summary
        return self.description.value_fn(summary) if summary else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        attributes = super().extra_state_attributes or {}
        summary = self.summary
        if summary and self.description.attributes_fn:
            attributes.update(self.description.attributes_fn(summary))
        return attributes


class DataActExportSensor(DataActEntity, SensorEntity):
    """
    End of the newest export's data, to see how old the EU Data Act values are
    """

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def name(self) -> str:
        return f"{self.name_prefix} EU Data Act Export"

    @property
    def unique_id(self) -> str:
        return f"{DOMAIN}_{self.id_infix}_data_act_export"

    @property
    def native_value(self) -> datetime | None:
        return self.coordinator.data.end if self.coordinator.data else None


class DataActLoadLimitationBinarySensor(DataActEntity, BinarySensorEntity):
    """
    Whether the grid operator limited the system's power (§14a EnWG) at any time of the export's day
    """

    @property
    def name(self) -> str:
        return f"{self.name_prefix} Daily Grid Load Limitation"

    @property
    def unique_id(self) -> str:
        return f"{DOMAIN}_{self.id_infix}_data_act_load_limitation"

    @property
    def is_on(self) -> bool | None:
        if self.coordinator.data is None:
            return None
        return next(
            (
                s.load_limitation_active
                for s in self.coordinator.data.system_summaries
                if s.system_id == self.system_id
            ),
            None,
        )


def create_data_act_sensors(
    coordinator: DataActCoordinator, system_coordinator: SystemCoordinator
) -> list[SensorEntity]:
    data = coordinator.data
    if data is None:
        return []
    sensors: list[SensorEntity] = []
    for system_id in data.system_ids:
        if find_system(system_coordinator, system_id) is None:
            continue
        sensors.append(DataActExportSensor(coordinator, system_coordinator, system_id))
        for key in coordinator.energy_meters:
            if key[0] == system_id:
                sensors.append(
                    DataActEnergyMeterSensor(coordinator, system_coordinator, key)
                )
        for system_summary in data.system_summaries:
            if system_summary.system_id != system_id:
                continue
            for description in SYSTEM_SUMMARIES:
                if description.value_fn(system_summary) is not None:
                    sensors.append(
                        DataActSummarySensor(
                            coordinator, system_coordinator, description, system_id
                        )
                    )
        for device_summary in data.device_summaries:
            if device_summary.system_id != system_id:
                continue
            for description in DEVICE_SUMMARIES:
                if description.value_fn(device_summary) is not None:
                    sensors.append(
                        DataActSummarySensor(
                            coordinator,
                            system_coordinator,
                            description,
                            system_id,
                            device_uuid=device_summary.device_id,
                            ebus_id=device_summary.ebus_id,
                        )
                    )
    return sensors


def create_data_act_binary_sensors(
    coordinator: DataActCoordinator, system_coordinator: SystemCoordinator
) -> list[BinarySensorEntity]:
    if coordinator.data is None:
        return []
    return [
        DataActLoadLimitationBinarySensor(coordinator, system_coordinator, s.system_id)
        for s in coordinator.data.system_summaries
        if s.load_limitation_active is not None
        and find_system(system_coordinator, s.system_id) is not None
    ]


@callback
def async_setup_data_act_platform(
    hass: HomeAssistant,
    config: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
    create: Callable[[DataActCoordinator, SystemCoordinator], list[Any]],
) -> None:
    """
    Adds EU Data Act entities now, or after the first export if there's none yet
    """
    entry_data = hass.data[DOMAIN][config.entry_id]
    coordinator: DataActCoordinator | None = entry_data.get("data_act_coordinator")
    if coordinator is None:
        return
    system_coordinator: SystemCoordinator = entry_data["system_coordinator"]
    if coordinator.data is not None:
        async_add_entities(create(coordinator, system_coordinator))
        return

    unsubscribe: CALLBACK_TYPE | None = None

    @callback
    def stop_listening() -> None:
        nonlocal unsubscribe
        if unsubscribe:
            unsubscribe()
            unsubscribe = None

    @callback
    def on_update() -> None:
        if coordinator.data is None:
            return
        stop_listening()
        entities: list[Entity] = create(coordinator, system_coordinator)
        async_add_entities(entities)

    unsubscribe = coordinator.async_add_listener(on_update)
    config.async_on_unload(stop_listening)
