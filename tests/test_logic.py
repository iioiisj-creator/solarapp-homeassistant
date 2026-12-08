"""Plain-Python tests of custom_components/solarapp/logic.py (no Home Assistant needed).

Run:  python3 -m unittest discover -s integrations/homeassistant/tests
"""
import importlib.util
import pathlib
import sys
import unittest

_spec = importlib.util.spec_from_file_location(
    "solarapp_logic", pathlib.Path(__file__).parents[1] / "custom_components" / "solarapp" / "logic.py")
logic = importlib.util.module_from_spec(_spec)
sys.modules["solarapp_logic"] = logic
_spec.loader.exec_module(logic)


class Telemetry(unittest.TestCase):
    def test_numbers_and_switches_are_sent_missing_is_left_out(self):
        p = logic.build_payload({
            "sensor.pv_power": "1520.5", "binary_sensor.grid": "on", "switch.x": "off",
            "sensor.soc": "unavailable", "sensor.e": "unknown", "sensor.mode": "Self Use", "sensor.gone": None,
            "sensor.nan": "nan",
        }, "2026-12-04T10:00:00+07:00")
        self.assertEqual(p["ts"], "2026-12-04T10:00:00+07:00")
        self.assertEqual(p["values"], {"sensor.pv_power": 1520.5, "binary_sensor.grid": 1.0, "switch.x": 0.0})

    def test_entities_come_from_solarapp_plus_extras_once(self):
        self.assertEqual(
            logic.entities_to_send(["sensor.a", "Sensor.B"], ["sensor.b", "sensor.c", "", "bad"]),
            ["sensor.a", "sensor.b", "sensor.c"])
        self.assertEqual(logic.entities_to_send(None, None), [])


class Backlog(unittest.TestCase):
    def test_batches_never_split_a_snapshot(self):
        backlog = [{"entity_id": f"sensor.{i % 3}", "ts": f"t{i // 3}", "value": i} for i in range(12)]
        batch = logic.take_batch(backlog, size=7)          # 7 would cut snapshot t2 in half
        self.assertEqual(len(batch), 6)
        self.assertEqual({s["ts"] for s in batch}, {"t0", "t1"})
        self.assertEqual(len(logic.take_batch(backlog, size=100)), 12)

    def test_cap_drops_the_oldest(self):
        b = [{"ts": "a"}] * 3
        dropped = logic.add_to_backlog(b, [{"ts": "b"}] * 3, cap=4)
        self.assertEqual((dropped, len(b), b[-1]["ts"], b[0]["ts"]), (2, 4, "b", "a"))


class Commands(unittest.TestCase):
    def test_number(self):
        plan, err = logic.plan_command({"id": 7, "service": "number.set_value", "entity_id": "number.export_limit", "value": 0})
        self.assertIsNone(err)
        self.assertEqual(plan.calls[0].data, {"value": 0})
        self.assertEqual(plan.expected, "0")
        self.assertTrue(logic.read_back_matches("number", plan.expected, "0.0"))
        self.assertFalse(logic.read_back_matches("number", plan.expected, "5000"))

    def test_select_uses_option(self):
        plan, _ = logic.plan_command({"id": 1, "service": "select.select_option", "entity_id": "select.mode", "value": "General mode"})
        self.assertEqual(plan.calls[0].data, {"option": "General mode"})
        self.assertTrue(logic.read_back_matches("select", plan.expected, "General mode"))

    def test_turn_on_off_has_no_data_and_expects_the_state(self):
        plan, _ = logic.plan_command({"id": 2, "service": "switch.turn_off", "entity_id": "switch.inverter", "value": None})
        self.assertEqual((plan.calls[0].service, plan.calls[0].data, plan.expected), ("turn_off", {}, "off"))
        self.assertTrue(logic.read_back_matches("switch", "off", "off"))

    def test_time_window_sets_start_and_end(self):
        plan, _ = logic.plan_command({"id": 3, "service": "time.set_value", "entity_id": "time.start, time.end", "value": "23:00-05:30"})
        self.assertEqual([(c.entity_id, c.data) for c in plan.calls],
                         [("time.start", {"time": "23:00"}), ("time.end", {"time": "05:30"})])
        self.assertTrue(logic.read_back_matches("time", plan.expected, "23:00:00"))
        _, err = logic.plan_command({"id": 4, "service": "time.set_value", "entity_id": "time.start", "value": "off"})
        self.assertIsNotNone(err)

    def test_numeric_tolerance_is_one_percent_or_0_01(self):
        self.assertTrue(logic.read_back_matches("number", "5000", "5040"))
        self.assertFalse(logic.read_back_matches("number", "5000", "5100"))
        self.assertTrue(logic.read_back_matches("number", "0.5", "0.505"))

    def test_bad_commands_say_why(self):
        for cmd in ({}, {"id": 1, "service": "bad", "entity_id": "x.y"}, {"id": 1, "service": "number.set_value", "entity_id": ""}):
            plan, err = logic.plan_command(cmd)
            self.assertIsNone(plan)
            self.assertTrue(err)

    def test_result_body(self):
        self.assertEqual(logic.result_body(True, "ok", "0"), {"success": True, "message": "ok", "read_back": "0"})
        self.assertEqual(len(logic.result_body(False, "x" * 2000, None)["message"]), 900)


if __name__ == "__main__":
    unittest.main()


class OptionsTickList(unittest.TestCase):
    def _infos(self):
        E = logic.EntityInfo
        return [
            E("sensor.pv_power", "PV Power", "1520", "power", "W", device_id="inv"),
            E("sensor.p100_battery_charge_energy", "P100 Battery Charge Energy", "12.3", "energy", "kWh", device_id="inv"),
            E("sensor.inv_temp", "Inverter temp", "41", "temperature", "°C", device_id="inv"),
            E("sensor.garden_lux", "Garden", "5300", "illuminance", "lx", device_id="zigbee1"),
            E("sensor.bedroom_temp", "Bedroom", "26", "temperature", "°C", device_id="zigbee2"),
            E("sensor.kettle_plug_power", "Kettle plug", "0", "power", "W", device_id="plug"),
            E("sensor.grid_voltage", "Grid voltage", "unavailable", "voltage", "V", device_id="meter"),
            E("sensor.cpu_load", "CPU", "12", None, "%"),
            E("sensor.solarapp_status", "SolarApp status", "ok", None, None, platform="solarapp"),
        ]

    def test_lists_energy_and_light_sensors_and_suggests_the_relevant_ones(self):
        c = logic.entity_candidates(self._infos(), ["sensor.pv_power"], "solarapp")
        ids = [x.entity_id for x in c]
        self.assertNotIn("sensor.pv_power", ids)            # already mapped in SolarApp
        self.assertNotIn("sensor.cpu_load", ids)            # not an energy reading
        self.assertNotIn("sensor.solarapp_status", ids)     # our own sensor
        suggested = {x.entity_id for x in c if x.suggested}
        self.assertEqual(suggested, {
            "sensor.p100_battery_charge_energy",            # same device as a mapped entity
            "sensor.inv_temp",                              # same device
            "sensor.garden_lux",                            # light sensor
        })
        self.assertIn("sensor.bedroom_temp", ids)           # listed, not suggested
        self.assertIn("sensor.grid_voltage", ids)           # listed; unavailable so not suggested
        self.assertTrue(all(x.suggested for x in c[:3]))    # suggested first
        lux = next(x for x in c if x.entity_id == "sensor.garden_lux")
        self.assertEqual(lux.label, "⭐ Garden · 5300 lx (sensor.garden_lux)")

    def test_quick_actions(self):
        c = logic.entity_candidates(self._infos(), ["sensor.pv_power"], "solarapp")
        picked = logic.quick_pick("suggested", ["sensor.bedroom_temp"], c)
        self.assertEqual(picked[0], "sensor.bedroom_temp")   # keeps what was ticked
        self.assertEqual(set(picked), {"sensor.bedroom_temp", "sensor.p100_battery_charge_energy",
                                       "sensor.inv_temp", "sensor.garden_lux"})
        self.assertEqual(len(logic.quick_pick("all", [], c)), len(c))
        self.assertEqual(logic.quick_pick("none", picked, c), [])
        self.assertEqual(logic.quick_pick("keep", picked, c), picked)


class Platforms(unittest.TestCase):
    def test_platforms_go_along_only_for_values_sent(self):
        p = logic.build_payload({"sensor.a": "1", "sensor.b": "unavailable"}, "2026-12-08T10:00:00+07:00",
                                platforms={"sensor.a": "modbus", "sensor.b": "template"})
        self.assertEqual(p["platforms"], {"sensor.a": "modbus"})
        self.assertNotIn("platforms", logic.build_payload({"sensor.a": "1"}, "2026-12-08T10:00:00+07:00"))


class NotSuggested(unittest.TestCase):
    def test_calculated_and_forecast_sensors_are_listed_but_not_suggested(self):
        E = logic.EntityInfo
        c = logic.entity_candidates([
            E("sensor.p100_023_pv_power", "PV", "1.2", "power", "kW", platform="modbus"),
            E("sensor.p100_pv_energy_monthly", "PV month", "300", "energy", "kWh", platform="utility_meter"),
            E("sensor.p100_023_pv_energy", "PV energy", "12", "energy", "kWh", platform="integration"),
            E("sensor.resort_energy_production_today", "Forecast", "40", "energy", "kWh", platform="open_meteo_solar_forecast"),
        ], [], "solarapp")
        self.assertEqual({x.entity_id for x in c if x.suggested}, {"sensor.p100_023_pv_power"})
        self.assertEqual(len(c), 4)
