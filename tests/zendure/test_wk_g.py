"""Local wk patch G on v2: soc_status and ac_mode kept from 1.x."""

import asyncio
import json
import time

from conftest import fake_hass
import custom_components.zendure_ha.migration as migration_module
from custom_components.zendure_ha.binary_sensor import HaBinarySensor
from custom_components.zendure_ha.device import DeviceState
from custom_components.zendure_ha.number import HaNumber
from custom_components.zendure_ha.select import HaSelect
from custom_components.zendure_ha.sensor import HaSensor
from custom_components.zendure_ha.switch import HaSwitch
from custom_components.zendure_ha.zendure.device import ConnectionType
from custom_components.zendure_ha.zendure.solarflow import ZendureSolarFlow

for cls in (HaSensor, HaNumber, HaBinarySensor, HaSelect, HaSwitch):
    cls.add = staticmethod(lambda *a, **k: None)  # no HA platform in tests


class FakeMqtt:
    def __init__(self) -> None:
        self.published: list[tuple[str, dict]] = []

    def publish(self, topic: str, payload: str) -> None:
        self.published.append((topic, json.loads(payload)))


def make_device() -> ZendureSolarFlow:
    d = ZendureSolarFlow(fake_hass(), None, None, "SF2400_D9", {"prodkey": "gDa3tb", "device_id": "simdev", "sn": "AB3CD9"}, "SF2400 AC", 2400, -2400)
    d.unload()  # the rounds are driven by hand
    for e in d.entities.values():
        if e is not None:
            e.hass = None
    d.mqtt = FakeMqtt()
    return d


def test_soc_status_is_a_plain_sensor_from_the_report() -> None:
    async def scenario() -> None:
        d = make_device()
        d.update_properties({"properties": {"socStatus": 1}}, time.time())
        e = d.entities["socStatus"]
        assert isinstance(e, HaSensor) and e is d.entities["soc_status"] and e.state == 1
        assert e.entity_description.entity_category is None  # not filed as diagnostic: the calibration checks read it
        d.update_properties({"properties": {"socStatus": 0}}, time.time())
        assert e.state == 0

    asyncio.run(scenario())


def test_ac_mode_is_a_select_with_the_1x_options_and_writes_once() -> None:
    async def scenario() -> None:
        d = make_device()
        d.connection = ConnectionType.LOCAL
        d.update_properties({"properties": {"acMode": 2}}, time.time())
        e = d.entities["acMode"]
        assert isinstance(e, HaSelect) and e._attr_current_option == "output" and e._attr_options == ["input", "output"]
        d.mqtt.published.clear()
        await e.async_select_option("input")
        writes = [p for t, p in d.mqtt.published if t.endswith("properties/write")]
        assert len(writes) == 1 and writes[0]["properties"] == {"acMode": 1}

    asyncio.run(scenario())


def test_the_migration_keeps_the_three_entities() -> None:
    for key in ("soc_status", "ac_mode"):
        assert migration_module.DEVICE_KEYS[key] == key
    assert migration_module.DEVICE_KEYS["next_calibration"] is None  # no successor in the integration: see the HA template sensor proposal
