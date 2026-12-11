"""Run with python -m unittest discover -s tests -p test_vaillant_energy.py."""

import ast
import importlib.util
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
import sys
import types
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo


COMPONENT = Path(os.environ.get(
    "MYPYLLANT_TEST_DIR", Path(__file__).parents[1] / "custom_components/mypyllant",
))
spec = importlib.util.spec_from_file_location("vaillant_energy", COMPONENT / "energy.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
summarize = module.electrical_energy_summary
WARSAW = ZoneInfo("Europe/Warsaw")
NOW = datetime(2026, 11, 6, 14, 30, tzinfo=UTC)


def load_efficiency_sensor():
    """Exercise the real sensor class and its energy import with minimal HA bases."""
    source = COMPONENT / "sensor.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    imports = [n for n in tree.body if isinstance(n, ast.ImportFrom)
               and n.level == 1 and n.module == "energy"]
    if not imports:
        raise AssertionError("EfficiencySensor lost the local electrical telemetry import")
    sensor = next(n for n in tree.body if isinstance(n, ast.ClassDef)
                  and n.name == "EfficiencySensor")

    class CoordinatorEntity:
        def __init__(self, coordinator):
            self.coordinator = coordinator

    package = types.ModuleType("vaillant_energy_contract")
    package.__path__ = []
    namespace = dict(
        __name__=package.__name__ + ".sensor", __package__=package.__name__,
        CoordinatorEntity=CoordinatorEntity, SensorEntity=type("SensorEntity", (), {}),
        SensorStateClass=NS(MEASUREMENT="measurement"), DOMAIN="mypyllant",
    )
    selected = ast.Module(body=[ast.ImportFrom(module="__future__", level=0,
        names=[ast.alias(name="annotations")]), *imports, sensor], type_ignores=[])
    with patch.dict(sys.modules, {package.__name__: package,
                                 package.__name__ + ".energy": module}):
        exec(compile(ast.fix_missing_locations(selected), str(source), "exec"), namespace)
    return namespace["EfficiencySensor"]


def stream(device, values, mode="HEATING", energy_type="CONSUMED_ELECTRICAL_ENERGY"):
    return NS(device=NS(device_uuid=device), operation_mode=mode, energy_type=energy_type,
              data=[NS(start_date=start, value=value) for start, value in values])


def hour(hour, day=6):
    return datetime(2026, 11, day, hour, tzinfo=UTC)


class ElectricalEnergyTests(unittest.TestCase):
    def summary(self, streams, now=NOW):
        return summarize(streams, {"outdoor", "indoor"}, "HEATING", WARSAW, now)

    def example(self):
        return [stream("outdoor", [(hour(12), 100), (hour(13), 500)]),
                stream("indoor", [(hour(12), 20), (hour(13), 30)])]

    def test_daily_energy_and_latest_completed_hour(self):
        result = self.summary(self.example())
        self.assertEqual(result["energy_today_kwh"], .65)
        self.assertEqual(result["power_kw"], .53)
        self.assertEqual(result["period_start"], hour(13).isoformat())
        self.assertEqual(result["period_end"], hour(14).isoformat())

    def test_device_and_stream_reordering_does_not_change_result(self):
        inputs = self.example()
        expected = self.summary(inputs)
        for item in inputs:
            item.data.reverse()
        self.assertEqual(self.summary(list(reversed(inputs))), expected)

    def test_other_modes_and_environmental_heat_do_not_count_as_electricity(self):
        inputs = self.example() + [stream("outdoor", [(hour(13), 99999)], "DOMESTIC_HOT_WATER"),
                                  stream("indoor", [(hour(13), 99999)], energy_type="EARNED_ENVIRONMENT_ENERGY")]
        self.assertEqual(self.summary(inputs)["power_kw"], .53)

    def test_true_zero_remains_available(self):
        result = self.summary([stream(d, [(hour(13), 0)]) for d in ["indoor", "outdoor"]])
        self.assertEqual(result["energy_today_kwh"], 0)
        self.assertEqual(result["power_kw"], 0)
        self.assertIsNotNone(result["period_end"])

    def test_missing_device_is_unknown_instead_of_partial_total(self):
        result = self.summary(self.example()[:1])
        self.assertIsNone(result["energy_today_kwh"])
        self.assertIsNone(result["power_kw"])

    def test_missing_values_are_not_zero(self):
        result = self.summary([stream(d, [(hour(13), None)]) for d in ["indoor", "outdoor"]])
        self.assertIsNone(result["energy_today_kwh"])
        self.assertIsNone(result["power_kw"])

    def test_empty_cloud_response_is_unknown(self):
        self.assertIsNone(self.summary([])["power_kw"])
        self.assertIsNone(self.summary([stream(d, []) for d in ["indoor", "outdoor"]])["energy_today_kwh"])

    def test_partial_hour_does_not_inflate_power(self):
        inputs = self.example()
        inputs[0].data.append(NS(start_date=hour(14), value=2000))
        self.assertEqual(self.summary(inputs)["power_kw"], .53)

    def test_future_readings_do_not_count(self):
        inputs = self.example()
        inputs[0].data.append(NS(start_date=hour(15), value=99999))
        self.assertEqual(self.summary(inputs)["energy_today_kwh"], .65)

    def test_power_requires_the_same_hour_for_both_devices(self):
        inputs = self.example()
        inputs[1].data.pop()
        result = self.summary(inputs)
        self.assertEqual(result["power_kw"], .12)
        self.assertEqual(result["period_start"], hour(12).isoformat())

    def test_midnight_waits_for_new_day_data(self):
        result = self.summary(self.example(), now=datetime(2026, 11, 6, 23, 1, tzinfo=UTC))
        self.assertIsNone(result["energy_today_kwh"])
        self.assertEqual(result["power_kw"], .53)

    def test_identical_duplicate_buckets_are_not_double_counted(self):
        inputs = self.example()
        inputs[0].data.append(inputs[0].data[-1])
        self.assertEqual(self.summary(inputs)["energy_today_kwh"], .65)

    def test_ambiguous_duplicate_stream_is_unknown(self):
        inputs = self.example()
        inputs.append(inputs[0])
        self.assertIsNone(self.summary(inputs)["power_kw"])

    def test_conflicting_bucket_revisions_are_unknown(self):
        inputs = self.example()
        inputs[0].data.append(NS(start_date=hour(13), value=501))
        self.assertIsNone(self.summary(inputs)["power_kw"])

    def test_invalid_energy_is_unknown(self):
        for invalid in [-1, float("nan"), float("inf")]:
            with self.subTest(value=invalid):
                inputs = self.example()
                inputs[0].data[0].value = invalid
                self.assertIsNone(self.summary(inputs)["energy_today_kwh"])

    def test_naive_timestamps_are_unknown(self):
        inputs = self.example()
        inputs[0].data[0].start_date = datetime(2026, 11, 6, 12)
        self.assertIsNone(self.summary(inputs)["power_kw"])

    def test_dst_repeated_local_hour_is_two_real_hours(self):
        start = datetime(2026, 10, 25, 0, tzinfo=UTC)
        values = [(start, 100), (start + timedelta(hours=1), 200)]
        inputs = [stream("outdoor", values), stream("indoor", [(s, 0) for s, _ in values])]
        result = self.summary(inputs, now=start + timedelta(hours=2))
        self.assertEqual(result["energy_today_kwh"], .3)
        self.assertEqual(result["power_kw"], .2)
        self.assertEqual(result["period_start"], (start + timedelta(hours=1)).isoformat())

    def test_dst_spring_hour_uses_elapsed_time(self):
        start = datetime(2026, 3, 29, 0, tzinfo=UTC)
        inputs = [stream("outdoor", [(start, 700)]), stream("indoor", [(start, 0)])]
        result = self.summary(inputs, now=start + timedelta(hours=1))
        self.assertEqual(result["power_kw"], .7)
        self.assertEqual(result["period_end"], (start + timedelta(hours=1)).isoformat())


class EfficiencySensorContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sensor_class = load_efficiency_sensor()

    def setUp(self):
        class FrozenDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return NOW.astimezone(tz)

        self.addCleanup(patch.stopall)
        patch.object(module, "datetime", FrozenDatetime).start()
        self.system = NS(id="home", timezone=WARSAW,
                         devices=[NS(device_uuid=d) for d in ("outdoor", "indoor")])
        self.rows = [[stream("outdoor", [(hour(13), 500)]),
                      stream("outdoor", [(hour(13), 70)], "DOMESTIC_HOT_WATER")],
                     [stream("indoor", [(hour(13), 30)]),
                      stream("indoor", [(hour(13), 30)], "DOMESTIC_HOT_WATER")]]
        self.coordinator = NS(data={"home": {"home_name": "Home", "devices_data": self.rows}},
                              hass_data={"system_coordinator": NS(data=[self.system])})

    def attributes(self, de_index=None):
        return self.sensor_class("home", de_index, self.coordinator).extra_state_attributes

    def test_sensor_publishes_both_modes_used_by_ha_templates(self):
        attrs = self.attributes()
        self.assertEqual(attrs["electrical_heating_energy_today_kwh"], .53)
        self.assertEqual(attrs["electrical_heating_power_kw"], .53)
        self.assertEqual(attrs["electrical_domestic_hot_water_energy_today_kwh"], .1)
        self.assertEqual(attrs["electrical_domestic_hot_water_power_kw"], .1)
        for mode in ("heating", "domestic_hot_water"):
            self.assertEqual(attrs[f"electrical_{mode}_period_start"], hour(13).isoformat())
            self.assertEqual(attrs[f"electrical_{mode}_period_end"], hour(14).isoformat())

    def test_sensor_uses_device_ids_after_api_device_reordering(self):
        expected = self.attributes()
        self.rows.reverse()
        self.system.devices.reverse()
        self.coordinator.hass_data["system_coordinator"].data.insert(
            0, NS(id="another-home", timezone=WARSAW, devices=[]))
        self.assertEqual(self.attributes(), expected)

    def test_missing_device_does_not_publish_partial_totals(self):
        self.rows.pop()
        self.assertTrue(all(v is None for v in self.attributes().values()))

    def test_sensor_preserves_real_zero(self):
        for row in self.rows:
            for item in row:
                item.data[0].value = 0
        attrs = self.attributes()
        self.assertEqual(attrs["electrical_heating_power_kw"], 0)
        self.assertEqual(attrs["electrical_domestic_hot_water_energy_today_kwh"], 0)
        self.assertIsNotNone(attrs["electrical_heating_period_end"])

    def test_device_sensor_does_not_repeat_whole_system_totals(self):
        self.assertIsNone(self.attributes(de_index=0))

    def test_existing_system_and_device_identity_stays_the_same(self):
        system = self.sensor_class("home", None, self.coordinator)
        device = self.sensor_class("home", 0, self.coordinator)
        self.assertEqual(system.unique_id, "mypyllant_home_heating_energy_efficiency")
        self.assertEqual(device.unique_id, "mypyllant_home_device_outdoor_heating_energy_efficiency")
        self.assertEqual(system.name, "Home Heating Energy Efficiency")

    def test_missing_system_does_not_publish_stale_totals(self):
        self.coordinator.hass_data["system_coordinator"].data = []
        self.assertIsNone(self.attributes())


if __name__ == "__main__":
    unittest.main()
