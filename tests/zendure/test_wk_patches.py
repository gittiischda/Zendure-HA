"""Local wk patches on v2: B1 report freshness, last_received, HTTP 200 only; B2 manual_power not restored after a restart; B3 offline only after three failed zenSDK polls, 2 s poll timeout."""

import asyncio
import json
import logging
import time
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from conftest import fake_hass
import custom_components.zendure_ha.migration as migration_module
import custom_components.zendure_ha.zendure.solarflow as zendure_module
from custom_components.zendure_ha.binary_sensor import HaBinarySensor
from custom_components.zendure_ha.const import PANEL_TITLE, DistributionMode
from custom_components.zendure_ha.device import DeviceState, DistributionDevice, ProfileCharge, ProfileDischarge
from custom_components.zendure_ha.distribution import Distribution
from custom_components.zendure_ha.number import HaNumber
from custom_components.zendure_ha.select import HaSelect
from custom_components.zendure_ha.sensor import HaSensor
from custom_components.zendure_ha.switch import HaSwitch
from custom_components.zendure_ha.zendure.device import ConnectionType
from custom_components.zendure_ha.zendure.solarflow import HTTP_TIMEOUT, LAST_RECEIVED_S, POLL_TIMEOUT, ZENSDK_FAIL_POLLS, ZendureSolarFlow

for cls in (HaSensor, HaNumber, HaBinarySensor, HaSelect, HaSwitch):
    cls.add = staticmethod(lambda *a, **k: None)  # no HA platform in tests


class Response:
    def __init__(self, body: str, status: int = 200) -> None:
        self._body = body
        self.status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc) -> bool:
        return False

    async def text(self) -> str:
        return self._body


class Session:
    """A local API that answers with a given status and body, or fails."""

    def __init__(self, report: dict, status: int = 200) -> None:
        self.report = report
        self.status = status
        self.fail = False
        self.timeouts: list[tuple[str, float]] = []  # (method, total seconds) of every call

    def post(self, url: str, data=None, headers=None, timeout=None) -> Response:
        self.timeouts.append(("post", timeout.total))
        return Response("{}")

    def get(self, url: str, headers=None, timeout=None) -> Response:
        self.timeouts.append(("get", timeout.total))
        if self.fail:
            raise TimeoutError("no answer")
        return Response(json.dumps(self.report), self.status)


def make_device() -> ZendureSolarFlow:
    d = ZendureSolarFlow(fake_hass(), None, None, "SF2400_D9", {"prodkey": "gDa3tb", "device_id": "simdev", "sn": "AB3CD9"}, "SF2400 AC", 2400, -2400)
    d.unload()  # the rounds are driven by hand
    for e in d.entities.values():
        if e is not None:
            e.hass = None
    return d


def count_writes(entity) -> list[int]:
    # a running HA for one entity: every state write is counted
    writes = [0]
    entity.hass = SimpleNamespace(loop=SimpleNamespace(is_running=lambda: True))
    entity.schedule_update_ha_state = lambda *a, **k: writes.__setitem__(0, writes[0] + 1)
    return writes


def test_an_unchanged_power_report_is_written_again_but_is_no_change() -> None:
    async def scenario() -> None:
        d = make_device()
        home, soc = d.entities["outputHomePower"], d.entities["electricLevel"]
        w_home, w_soc = count_writes(home), count_writes(soc)
        d.update_properties({"properties": {"outputHomePower": 0, "electricLevel": 50}}, time.time())
        assert (w_home[0], w_soc[0]) == (1, 1)
        # the same values again: the power state is written (last_reported moves), the SoC is not, and neither counts as a change
        assert home.update_value(0) is False
        d.update_properties({"properties": {"outputHomePower": 0, "electricLevel": 50}}, time.time())
        assert (w_home[0], w_soc[0]) == (3, 1)
        for key in ("gridInputPower", "outputPackPower", "packInputPower"):
            w = count_writes(d.entities[key])
            d.update_properties({"properties": {key: 0}}, time.time())
            d.update_properties({"properties": {key: 0}}, time.time())
            assert w[0] == 2, key
        # solarInputPower is created on its first report, with the same freshness
        d.update_properties({"properties": {"solarInputPower": 0}}, time.time())
        w = count_writes(d.entities["solarInputPower"])
        d.update_properties({"properties": {"solarInputPower": 0}}, time.time())
        assert w[0] == 1
        # a restore is no report
        assert home.update_value(0, restore=True) is False and w_home[0] == 3

    asyncio.run(scenario())


def test_last_received_counts_only_reports_with_data_and_is_throttled() -> None:
    async def scenario() -> None:
        d = make_device()
        writes = count_writes(d.entities["last_received"])
        t0 = 1_800_000_000.0
        for empty in ({}, {"properties": {}}, {"packData": []}, {"ip": "x"}):
            d.update_properties(empty, t0)
        assert d.entities["last_received"].state is None and writes[0] == 0
        d.update_properties({"properties": {"electricLevel": 50}}, t0)
        assert d.entities["last_received"].state == datetime.fromtimestamp(t0, UTC) and writes[0] == 1
        d.update_properties({"properties": {"electricLevel": 51}}, t0 + LAST_RECEIVED_S - 1)
        assert d.entities["last_received"].state == datetime.fromtimestamp(t0, UTC) and writes[0] == 1
        d.update_properties({"properties": {"electricLevel": 51}}, t0 + LAST_RECEIVED_S)
        assert d.entities["last_received"].state == datetime.fromtimestamp(t0 + LAST_RECEIVED_S, UTC) and writes[0] == 2
        # a clock jump backwards writes at once instead of waiting
        d.update_properties({"properties": {"electricLevel": 51}}, t0 - 100)
        assert d.entities["last_received"].state == datetime.fromtimestamp(t0 - 100, UTC) and writes[0] == 3

    asyncio.run(scenario())


def test_only_http_200_is_a_report(monkeypatch) -> None:
    async def scenario() -> None:
        session = Session({"properties": {"electricLevel": 55}}, status=500)
        monkeypatch.setattr(zendure_module, "async_get_clientsession", lambda hass: session)
        async def ble_down(self, read: bool = True) -> bool:
            return False
        monkeypatch.setattr(ZendureSolarFlow, "_ble_connect", ble_down)
        d = make_device()
        d.ip = "1.2.3.4"
        d.connection = ConnectionType.LOCAL
        await d.cmd_zensdk(None)
        assert d.connection == ConnectionType.LOCAL and d._msg_update == 0.0 and d.entities["electricLevel"].state is None
        d.connection = ConnectionType.OFFLINE
        await d.cmd_recover()
        assert d.connection == ConnectionType.OFFLINE and d._msg_update == 0.0
        session.status = 200
        await d.cmd_recover()
        assert d.connection == ConnectionType.ZENSDK and d._msg_update > 0.0

    asyncio.run(scenario())


def test_a_rewritten_report_does_not_count_energy_twice(monkeypatch) -> None:
    # the kWh integrator runs once per report; the extra state write of a fresh sensor must not add a second integration
    import custom_components.zendure_ha.sensor as sensor_module

    async def scenario() -> list[float]:
        clock = [1000.0]

        def tick() -> float:
            # every reading of the clock moves it on: a second integration of the same report would show in the total
            clock[0] += 1.0
            return clock[0]

        monkeypatch.setattr(sensor_module.time, "monotonic", tick)
        totals = []
        for fresh in (True, False):
            clock[0] = 1000.0
            d = make_device()
            home = d.entities["outputHomePower"]
            home._fresh = fresh
            count_writes(home)
            for watts in (300, 300, 300, 500, 500):
                d.update_properties({"properties": {"outputHomePower": watts}}, time.time())
                clock[0] += 10.0
            totals.append(home._aggr._attr_native_value)
        return totals

    with_patch, without = asyncio.run(scenario())
    assert with_patch == without and with_patch > 0


def test_an_error_page_on_recovery_still_tries_ble(monkeypatch) -> None:
    async def scenario() -> None:
        session = Session({"properties": {"electricLevel": 55}}, status=404)
        monkeypatch.setattr(zendure_module, "async_get_clientsession", lambda hass: session)
        async def ble_up(self, read: bool = True) -> bool:
            return True
        monkeypatch.setattr(ZendureSolarFlow, "_ble_connect", ble_up)
        d = make_device()
        d.ip, d.ble_name, d.connection = "1.2.3.4", "Zen_test", ConnectionType.OFFLINE
        await d.cmd_recover()
        assert d.connection == ConnectionType.BLE and d._msg_update == 0.0

    asyncio.run(scenario())


def zensdk_device(monkeypatch, session: Session) -> ZendureSolarFlow:
    monkeypatch.setattr(zendure_module, "async_get_clientsession", lambda hass: session)
    d = make_device()
    d.ip, d.connection = "1.2.3.4", ConnectionType.ZENSDK
    return d


def test_zensdk_goes_offline_only_after_three_failed_polls_in_a_row(monkeypatch, caplog) -> None:
    async def scenario() -> None:
        session = Session({"properties": {"electricLevel": 55}})
        d = zensdk_device(monkeypatch, session)
        assert ZENSDK_FAIL_POLLS == 3
        caplog.set_level(logging.DEBUG, logger=zendure_module._LOGGER.name)
        session.fail = True
        # one and two failures: still on zenSDK, each only a DEBUG line with the count
        for n in (1, 2):
            await d.cmd_zensdk(None)
            assert d.connection == ConnectionType.ZENSDK and d._zensdk_failed == n
        assert [(r.levelno, f"({n} of 3" in r.getMessage()) for r, n in zip(caplog.records, (1, 2))] == [(logging.DEBUG, True)] * 2
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
        # the third in a row: offline, with the WARNING
        await d.cmd_zensdk(None)
        assert d.connection == ConnectionType.OFFLINE and d._zensdk_failed == 0
        warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
        assert len(warnings) == 1 and warnings[0].startswith(f"ZENSDK failed for {d.device_id}")

    asyncio.run(scenario())


def test_a_poll_with_data_resets_the_count(monkeypatch) -> None:
    async def scenario() -> None:
        session = Session({"properties": {"electricLevel": 55}})
        d = zensdk_device(monkeypatch, session)
        session.fail = True
        for _ in range(ZENSDK_FAIL_POLLS - 1):
            await d.cmd_zensdk(None)
        assert d.connection == ConnectionType.ZENSDK and d._zensdk_failed == 2
        session.fail = False
        await d.cmd_zensdk(None)
        assert d.connection == ConnectionType.ZENSDK and d._zensdk_failed == 0
        session.fail = True
        for _ in range(ZENSDK_FAIL_POLLS - 1):
            await d.cmd_zensdk(None)
            assert d.connection == ConnectionType.ZENSDK
        await d.cmd_zensdk(None)
        assert d.connection == ConnectionType.OFFLINE

    asyncio.run(scenario())


def test_an_error_page_counts_as_a_failed_poll(monkeypatch) -> None:
    async def scenario() -> None:
        session = Session({"properties": {"electricLevel": 55}}, status=503)
        d = zensdk_device(monkeypatch, session)
        for n in range(1, ZENSDK_FAIL_POLLS):
            await d.cmd_zensdk(None)
            assert d.connection == ConnectionType.ZENSDK and d._zensdk_failed == n
        await d.cmd_zensdk(None)
        assert d.connection == ConnectionType.OFFLINE and d._msg_update == 0.0

    asyncio.run(scenario())


def test_a_recovery_starts_with_a_full_count(monkeypatch) -> None:
    # STREAM_TIMEOUT can take it offline with failures still counted: back on zenSDK it gets all three again
    async def scenario() -> None:
        session = Session({"properties": {"electricLevel": 55}})
        d = zensdk_device(monkeypatch, session)
        d._zensdk_failed, d.connection = ZENSDK_FAIL_POLLS - 1, ConnectionType.OFFLINE
        await d.cmd_recover()
        assert d.connection == ConnectionType.ZENSDK and d._zensdk_failed == 0
        session.fail = True
        await d.cmd_zensdk(None)
        assert d.connection == ConnectionType.ZENSDK

    asyncio.run(scenario())


def test_the_report_poll_waits_2_s_and_writes_keep_1_s(monkeypatch) -> None:
    async def scenario() -> None:
        session = Session({"properties": {"electricLevel": 55}})
        d = zensdk_device(monkeypatch, session)
        assert POLL_TIMEOUT.total == 2 and HTTP_TIMEOUT.total == 1
        await d.cmd_zensdk({"properties": {"outputLimit": 0}})
        d.connection = ConnectionType.OFFLINE
        await d.cmd_recover()
        assert session.timeouts == [("post", 1), ("get", 2), ("get", 2)]

    asyncio.run(scenario())


# B2: manual_power is not restored after a restart, it starts at 0 (owner decision 16.11.2026)
class Unit(DistributionDevice):
    # a device under our control that takes every command as its setpoint
    def __init__(self) -> None:
        super().__init__(fake_hass(), "unit", [ProfileDischarge(2400), ProfileCharge(-2400)])
        self.soc, self.kwh, self.state = 60.0, 10.0, DeviceState.ACTIVE

    def power(self, watts: int, mode: DistributionMode) -> int:
        self.power_setpoint = max(-2400, min(2400, int(watts)))
        return self.power_actual


def fresh_distribution() -> Distribution:
    dist = Distribution(fake_hass(), "entry")
    for e in dist.entities.values():
        if e is not None:
            e.hass = None
    return dist


def first_cycle(dist: Distribution, cycles: int = 1) -> int:
    # the first distribution cycles after the start, in the mode the store gave back, with one device that follows its setpoint and a quiet house
    unit = Unit()
    dist.devices, dist.wear_date = [unit], float("inf")
    for now in range(1001, 1001 + cycles):
        asyncio.run(dist._process_p1(-unit.power_actual, [0.0, 0.0, 0.0, 0.0], float(now)))
        unit.power_actual = unit.power_setpoint
    return unit.power_setpoint


@pytest.mark.parametrize("watts", [500, -500])
def test_a_stored_manual_power_is_not_restored_and_the_first_manual_cycle_sends_zero(watts) -> None:
    # the Store section as a v2 build that still kept the knob wrote it before the restart (HA states: option, number, on/off)
    names = {k: e.internal_integration_suggested_object_id for k, e in fresh_distribution().entities.items() if e is not None}
    store = {names["mode"]: "manual", names["manual_power"]: float(watts), names["setpoint_correction"]: 30.0, names["allow_export"]: "off"}

    after = fresh_distribution()
    after.device_load(store)
    manual = after.entities["manual_power"]
    assert manual._attr_native_value == 0 and after.manual_power == 0, "manual_power must start at 0 after a restart"
    # the other knobs come back as in v2
    assert after.mode == DistributionMode.MANUAL and after.setpoint_correction == 30 and after.allow_export is False
    assert first_cycle(after) == 0, "the first manual cycle after a restart sends 0 W"


def test_the_migration_from_1x_does_not_carry_manual_power(monkeypatch) -> None:
    stored = {"number.zendure_manager_manual_power": "500.0", "select.zendure_manager_operation": "manual"}
    entries = [SimpleNamespace(platform="zendure_ha", translation_key=k, entity_id=eid, unique_id=f"old_{k}", domain=eid.split(".")[0]) for k, eid in (("manual_power", "number.zendure_manager_manual_power"), ("operation", "select.zendure_manager_operation"))]
    monkeypatch.setattr(migration_module.er, "async_entries_for_device", lambda registry, device_id, include_disabled_entities=False: entries)
    mig = object.__new__(migration_module.Migration)
    mig.entities = SimpleNamespace(async_get=lambda eid: None, async_update_entity=lambda eid, **kw: None)
    mig.stored_state = lambda eid: SimpleNamespace(state=SimpleNamespace(state=stored[eid])) if eid in stored else None
    mig.store, mig.changes = {}, []
    mig.rename_entities(SimpleNamespace(id="manager"), PANEL_TITLE, PANEL_TITLE, migration_module.MANAGER_KEYS)
    section = mig.store[PANEL_TITLE]
    dist = fresh_distribution()
    assert dist.entities["mode"].internal_integration_suggested_object_id in section, "the mode still moves into the Store"
    assert dist.entities["manual_power"].internal_integration_suggested_object_id not in section, "the migration must not carry manual_power"
    dist.device_load(section)
    assert dist.manual_power == 0 and first_cycle(dist) == 0


def test_manual_power_set_after_the_start_is_the_setpoint() -> None:
    dist = fresh_distribution()
    dist.device_load({dist.entities["mode"].internal_integration_suggested_object_id: "manual"})
    assert dist.mode == DistributionMode.MANUAL and dist.manual_power == 0
    asyncio.run(dist.entities["manual_power"].async_set_native_value(500))
    assert dist.manual_power == 500 and dist.entities["manual_power"]._attr_native_value == 500
    assert 450 <= first_cycle(dist, 10) <= 500, "the knob set after the start drives the fleet as before"
