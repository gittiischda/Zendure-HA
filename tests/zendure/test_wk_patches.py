"""Local wk patches on v2: B1 report freshness, last_received, HTTP 200 only; B4 read mode (allow_control off sends no write)."""

import ast
import asyncio
import json
import logging
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import fake_hass
import custom_components.zendure_ha.zendure.solarflow as zendure_module
from custom_components.zendure_ha.binary_sensor import HaBinarySensor
from custom_components.zendure_ha.number import HaNumber
from custom_components.zendure_ha.select import HaSelect
from custom_components.zendure_ha.sensor import HaSensor
from custom_components.zendure_ha.switch import HaSwitch
from custom_components.zendure_ha.zendure.device import ConnectionType
from custom_components.zendure_ha.zendure.solarflow import LAST_RECEIVED_S, ZendureSolarFlow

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

    def post(self, url: str, data=None, headers=None, timeout=None) -> Response:
        return Response("{}")

    def get(self, url: str, headers=None, timeout=None) -> Response:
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


# B4 read mode: with allow_control off nothing that writes is sent to a device; reads still pass


class CountingMqtt:
    def __init__(self) -> None:
        self.published: list[tuple[str, dict]] = []

    def publish(self, topic: str, payload: str) -> None:
        self.published.append((topic, json.loads(payload)))


class CountingSession(Session):
    def __init__(self) -> None:
        super().__init__({"properties": {"electricLevel": 55}})
        self.posts: list[str] = []
        self.gets: list[str] = []

    def post(self, url: str, data=None, headers=None, timeout=None) -> Response:
        self.posts.append(url)
        return Response("{}")

    def get(self, url: str, headers=None, timeout=None) -> Response:
        self.gets.append(url)
        return super().get(url, headers, timeout)


class CountingBle:
    is_connected = True

    def __init__(self) -> None:
        self.written: list[dict] = []

    async def write_gatt_char(self, char: str, data: bytes, response: bool = False) -> None:
        self.written.append(json.loads(data))


def control_device(allow: bool) -> ZendureSolarFlow:
    d = ZendureSolarFlow(fake_hass(), None, None, "SF2400_T1", {"prodkey": "pk_test", "device_id": "dev_test", "sn": "SN_TEST", "allow_control": allow}, "SF2400 AC", 2400, -2400)
    d.unload()  # the rounds are driven by hand
    for e in d.entities.values():
        if e is not None:
            e.hass = None
    d.mqtt = CountingMqtt()
    d.ip = "192.0.2.1"
    return d


def gate_logged(caplog, allow: bool, path: str) -> None:
    # one line per send: INFO ZENDURE SEND when allowed, WARNING ZENDURE BLOCKED when not; named by device name and MQTT address, never by serial or ip
    word, level = ("ZENDURE SEND", logging.INFO) if allow else ("ZENDURE BLOCKED", logging.WARNING)
    lines = [r for r in caplog.records if r.getMessage().startswith(word) and path in r.getMessage()]
    assert len(lines) == 1 and lines[0].levelno == level and "dev_test" in lines[0].getMessage(), [r.getMessage() for r in caplog.records]
    assert not any(secret in r.getMessage() for r in caplog.records if "ZENDURE" in r.getMessage() for secret in ("SN_TEST", "192.0.2.1"))


@pytest.mark.parametrize(("allow", "sent"), [(False, 0), (True, 1)])
def test_read_mode_gates_the_broker_property_write(caplog, allow, sent) -> None:
    async def scenario() -> list:
        d = control_device(allow)
        d.connection = ConnectionType.LOCAL
        d.entity_write(d.entities["minSoc"], 150)
        return d.mqtt.published

    caplog.set_level(logging.INFO)
    published = asyncio.run(scenario())
    assert [t for t, _ in published] == ["iot/pk_test/dev_test/properties/write"] * sent
    gate_logged(caplog, allow, "mqtt properties/write")


@pytest.mark.parametrize(("allow", "sent"), [(False, 0), (True, 1)])
def test_read_mode_gates_the_zensdk_property_write(monkeypatch, caplog, allow, sent) -> None:
    async def scenario() -> CountingSession:
        session = CountingSession()
        monkeypatch.setattr(zendure_module, "async_get_clientsession", lambda hass: session)
        d = control_device(allow)
        d.connection = ConnectionType.ZENSDK
        await d.cmd_zensdk({"properties": {"minSoc": 150}})
        return session

    caplog.set_level(logging.INFO)
    session = asyncio.run(scenario())
    assert session.posts == ["http://192.0.2.1/properties/write"] * sent
    assert session.gets == ["http://192.0.2.1/properties/report"], "the read goes on in read mode"
    gate_logged(caplog, allow, "zensdk properties/write")


@pytest.mark.parametrize(("allow", "sent"), [(False, 0), (True, 1)])
def test_read_mode_gates_the_ble_write(monkeypatch, caplog, allow, sent) -> None:
    async def scenario() -> CountingBle:
        async def ble_up(self, read: bool = True) -> bool:
            return True
        monkeypatch.setattr(ZendureSolarFlow, "_ble_connect", ble_up)
        d = control_device(allow)
        d.connection = ConnectionType.BLE
        d._ble_client = ble = CountingBle()
        await d.cmd_ble({"properties": {"minSoc": 150}})
        return ble

    caplog.set_level(logging.INFO)
    ble = asyncio.run(scenario())
    assert [m["method"] for m in ble.written] == ["write"] * sent
    gate_logged(caplog, allow, "ble write")


@pytest.mark.parametrize(("allow", "sent"), [(False, 0), (True, 1)])
def test_read_mode_gates_fetch_hems(caplog, allow, sent) -> None:
    async def scenario() -> list:
        d = control_device(allow)
        d.connection = ConnectionType.LOCAL
        d.esp_version = 0x3000
        d.hass.loop = SimpleNamespace(call_later=lambda delay, fn, *args: fn(*args))  # the 2 s later at once
        d.entity_write(d.entities["minSoc"], 150)
        return d.mqtt.published

    caplog.set_level(logging.INFO)
    published = asyncio.run(scenario())
    assert [c["function"] for t, c in published if t.endswith("/function/invoke")] == ["fetchHems"] * sent
    gate_logged(caplog, allow, "mqtt function/invoke")


@pytest.mark.parametrize(("allow", "sent"), [(False, 0), (True, 1)])
def test_read_mode_gates_the_move_to_the_own_broker(caplog, allow, sent) -> None:
    async def scenario() -> CountingSession:
        driver = SimpleNamespace(broker=SimpleNamespace(server=object()), broker_host="192.0.2.2", devices={})
        d = control_device(allow)
        d.driver, d.mqtt, d.esp_version = driver, None, 0x3000
        session = CountingSession()
        for _ in range(3):  # once per run, also the warning
            await d._to_own_broker(session)
        return session

    caplog.set_level(logging.INFO)
    session = asyncio.run(scenario())
    assert session.posts == ["http://192.0.2.1/rpc"] * sent
    gate_logged(caplog, allow, "zensdk rpc Mqtt.SetConfig")


@pytest.mark.parametrize(("allow", "sent"), [(False, 0), (True, 1)])
def test_read_mode_gates_the_ble_provisioning(monkeypatch, caplog, allow, sent) -> None:
    from test_zendure import FakeBle, ProvisionError, provision_device

    async def scenario() -> FakeBle:
        d = provision_device(monkeypatch, ble := FakeBle())
        d.allow_control, d.device_key = allow, "dev_test"
        if allow:
            await d.provision("home", "pw")
        else:
            with pytest.raises(ProvisionError, match="allow_control is off"):
                await d.provision("home", "pw")
        return ble

    caplog.set_level(logging.INFO)
    ble = asyncio.run(scenario())
    assert [m.get("method") for m in ble.written].count("deviceInfo") == sent and [m.get("method") for m in ble.written].count("token") == sent
    assert any(r.getMessage().startswith("ZENDURE SEND" if allow else "ZENDURE BLOCKED") and "ble provision" in r.getMessage() for r in caplog.records)


def test_a_new_device_starts_in_read_mode() -> None:
    from custom_components.zendure_ha.device import DistributionDevice

    async def scenario() -> tuple[bool, bool]:
        d = make_device()  # no allow_control stored
        return d.allow_control, control_device(True).allow_control

    assert asyncio.run(scenario()) == (False, True) and DistributionDevice.allow_control is False, "off unless stored: a stored value stays as it is"


def test_read_mode_lets_reads_pass(caplog) -> None:
    async def scenario() -> list:
        d = control_device(False)
        d.mqtt_publish("properties/read", {"properties": ["getAll"]})
        return d.mqtt.published

    caplog.set_level(logging.INFO)
    assert [t for t, _ in asyncio.run(scenario())] == ["iot/pk_test/dev_test/properties/read"]
    assert not any("ZENDURE" in r.getMessage() for r in caplog.records), "a read is no write: neither sent nor blocked in the log"


def test_an_ace_bound_to_a_hub_writes_with_the_hubs_allow_control() -> None:
    async def scenario() -> list[int]:
        counts = []
        for hub_allows in (False, True):
            ace = control_device(False)
            ace.driver = SimpleNamespace(devices={"hub": SimpleNamespace(ace=ace, allow_control=hub_allows)})
            ace.mqtt_power(-300)
            counts.append(len(ace.mqtt.published))
        return counts

    assert asyncio.run(scenario()) == [0, 1]


def test_switching_control_off_sends_0_w_once_then_nothing() -> None:
    from test_coordinator import _coord, _sub

    async def run() -> list[str]:
        coord, entry = _coord(_sub("01Z", "zendure", "SF800_88", product="solarFlow800", sn="SN_TEST", device_id="dev_test", prodkey="pk_test", allow_control=True))
        coord.sync_devices()
        device = coord.zendure.devices["SN_TEST"]
        device.mqtt, device.connection = CountingMqtt(), ConnectionType.LOCAL
        coord.hass.config_entries.async_update_subentry(entry, entry.subentries["01Z"], data={**entry.subentries["01Z"].data, "allow_control": False})
        coord.sync_devices()
        assert device.allow_control is False and device not in coord.distribution.devices
        device.entity_write(device.entities["minSoc"], 150)
        device.unload()
        return [c["properties"] for _, c in device.mqtt.published]

    assert asyncio.run(run()) == [{"acMode": 2, "outputLimit": 0, "inputLimit": 0}], "the last 0 W still goes out, the write after it does not"


# every call that sends to a device or a broker, by file, function and call; a new one is red until it is classified here
SEND_CALLS = {"publish", "post", "put", "write", "write_gatt_char", "_ble_command", "_ble_write", "_ble_send"}
GATED = {  # the write paths: each function calls write_allowed before it sends
    ("zendure/solarflow.py", "ZendureSolarFlow.mqtt_publish", "publish"): 1,  # properties/write, function/invoke (setpoints, entity writes, fetchHems); properties/read passes
    ("zendure/solarflow.py", "ZendureSolarFlow.cmd_zensdk", "post"): 1,  # POST /properties/write
    ("zendure/solarflow.py", "ZendureSolarFlow._to_own_broker", "post"): 1,  # POST /rpc Mqtt.SetConfig, reboots the device
    ("zendure/solarflow.py", "ZendureSolarFlow.cmd_ble", "_ble_command"): 1,  # BLE method write
    ("zendure/device.py", "ZendureDevice.provision", "_ble_send"): 2,  # deviceInfo, station
    ("zendure/device.py", "ZendureDevice.provision", "_ble_write"): 1,  # network and broker
    ("zendure/device.py", "ZendureDevice.provision", "_ble_command"): 1,  # getInfo while it reboots, after the gate
}
ALLOWED = {  # reads, protocol replies and the transports under the gated paths
    ("zendure/device.py", "ZendureDevice._ble_connect", "_ble_command"): 1,  # BLE read getAll
    ("zendure/device.py", "ZendureDevice._ble_on_notify", "write_gatt_char"): 1,  # BLESPP_OK handshake ack
    ("zendure/device.py", "ZendureDevice._ble_command", "_ble_write"): 1,  # transport: callers are gated or read
    ("zendure/device.py", "ZendureDevice._ble_write", "write_gatt_char"): 1,  # transport: callers are gated or read
    ("zendure/device.py", "ZendureDevice._ble_send", "_ble_command"): 1,  # transport: only provision calls it
    ("zendure/driver.py", "ZendureDriver.connect", "post"): 1,  # cloud API deviceList, not a device
    ("zendure/driver.py", "ZendureDriver.probe_ble", "write_gatt_char"): 1,  # BLESPP_OK handshake ack on discovery
    ("zendure/driver.py", "ZendureDriver._on_mqtt_connect", "publish"): 1,  # properties/read getAll
    ("zendure/driver.py", "ZendureDriver._on_device_message", "publish"): 1,  # time-sync reply
    ("zendure/driver.py", "ZendureDriver._register_reply", "publish"): 1,  # register reply on the own broker
    ("zendure/broker.py", "ZendureBroker._packet", "publish"): 1,  # properties/read getAll on subscribe
    ("zendure/broker.py", "ZendureBroker._packet", "write"): 6,  # MQTT protocol acks (CONNACK, PUBACK/PUBREC, PUBCOMP, SUBACK, UNSUBACK, PINGRESP)
    ("zendure/broker.py", "Connection.publish", "write"): 1,  # transport of the own broker: callers are mqtt_publish or listed here
}


def own_nodes(node):
    # the nodes of one function body, without the functions and classes nested in it
    for child in ast.iter_child_nodes(node):
        if not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            yield child
            yield from own_nodes(child)


def scopes(node, scope: list[str]):
    # the module, then every class and function in it with its dotted name
    yield node, scope
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            yield from scopes(child, [*scope, child.name])
        elif not isinstance(child, ast.Lambda):
            for inner, name in scopes(child, scope):
                if inner is not child:
                    yield inner, name


def send_calls() -> tuple[Counter, set]:
    # (file, Class.function, call) -> how often it is called there, and the functions that call write_allowed
    root = Path(zendure_module.__file__).resolve().parents[1]
    found: Counter = Counter()
    gated: set = set()
    for path in sorted(root.rglob("*.py")):
        for node, scope in scopes(ast.parse(path.read_text()), []):
            for n in own_nodes(node):
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute):
                    key = (path.relative_to(root).as_posix(), ".".join(scope))
                    if n.func.attr in SEND_CALLS:
                        found[(*key, n.func.attr)] += 1
                    elif n.func.attr == "write_allowed":
                        gated.add(key)
    return found, gated


def test_every_send_call_is_gated_or_a_listed_read() -> None:
    found, gated = send_calls()
    assert dict(found) == {**GATED, **ALLOWED}, "a send call was added, moved or removed: gate it with write_allowed or list it as a read with its reason"
    assert not set(GATED) & set(ALLOWED)
    assert {key[:2] for key in GATED} <= gated, "a write path lost its write_allowed gate"
