"""Local wk patches on v2: B1 report freshness, last_received, HTTP 200 only; B2 manual_power not restored after a restart; B3 offline only after three failed zenSDK polls, 2 s poll timeout; B4 read mode (allow_control off sends no write)."""

import ast
import asyncio
import json
import logging
import re
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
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
from custom_components.zendure_ha.zendure.device import Command, ConnectionType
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
    no_address_in_zendure_lines(caplog)


IPV4 = re.compile(r"\d+\.\d+\.\d+\.\d+")


def no_address_in_zendure_lines(caplog) -> None:
    # every ZENDURE line names the device by name and MQTT address: no ip of any kind, no serial
    lines = [r.getMessage() for r in caplog.records if "ZENDURE" in r.getMessage()]
    assert lines and not [m for m in lines if IPV4.search(m) or "SN_TEST" in m], lines


@pytest.mark.parametrize(("allow", "sent"), [(False, 0), (True, 1)])
def test_read_mode_gates_the_broker_property_write(caplog, allow, sent) -> None:
    async def scenario() -> list:
        d = control_device(allow)
        d.connection = ConnectionType.LOCAL
        d.properties_write({"minSoc": 150})  # the entity's own check is tested apart: this is the broker gate under it
        return d.mqtt.published

    caplog.set_level(logging.INFO)
    published = asyncio.run(scenario())
    assert [t for t, _ in published] == ["iot/pk_test/dev_test/properties/write"] * sent
    gate_logged(caplog, allow, "mqtt properties/write")


async def drain(d: ZendureSolarFlow) -> None:
    # the device task's part by hand: every queued write over the way the device is on
    while not d.device_queue.empty():
        _, value = d.device_queue.get_nowait()
        await (d.cmd_zensdk(value) if d.connection == ConnectionType.ZENSDK else d.cmd_ble(value))


@pytest.mark.parametrize(("allow", "sent"), [(False, 0), (True, 1)])
def test_read_mode_gates_the_zensdk_property_write(monkeypatch, caplog, allow, sent) -> None:
    async def scenario() -> CountingSession:
        session = CountingSession()
        monkeypatch.setattr(zendure_module, "async_get_clientsession", lambda hass: session)
        d = control_device(allow)
        d.connection = ConnectionType.ZENSDK
        d.properties_write({"minSoc": 150})  # decided here, sent by the device task
        await drain(d)
        await d.cmd_zensdk(None)  # the next poll round
        return session

    caplog.set_level(logging.INFO)
    session = asyncio.run(scenario())
    assert session.posts == ["http://192.0.2.1/properties/write"] * sent
    assert session.gets == ["http://192.0.2.1/properties/report"] * (1 + sent), "the read goes on in read mode"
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
        d.properties_write({"minSoc": 150})
        await drain(d)
        return ble

    caplog.set_level(logging.INFO)
    ble = asyncio.run(scenario())
    assert [m["method"] for m in ble.written] == ["write"] * sent
    gate_logged(caplog, allow, "ble write")


@pytest.mark.parametrize(("allow", "sent"), [(False, 0), (True, 1)])
def test_read_mode_gates_fetch_hems(caplog, allow, sent) -> None:
    async def scenario() -> list:
        d = control_device(True)
        d.connection = ConnectionType.LOCAL
        d.esp_version = 0x3000
        later = []
        d.hass.loop = SimpleNamespace(call_later=lambda delay, fn, *args: later.append((fn, args)))
        d.entity_write(d.entities["minSoc"], 150)
        caplog.clear()
        d.allow_control = allow  # control switched off within the 2 s: the fetch is checked when it goes
        for fn, args in later:
            fn(*args)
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


@pytest.mark.parametrize("allow", [False, True])
def test_provisioning_is_the_users_own_and_sends_also_in_read_mode(monkeypatch, caplog, allow) -> None:
    # the pairing runs only from the dialog when the user enters a network name; a new device starts in read mode, so it is not gated, but every write is logged
    from test_zendure import FakeBle, provision_device

    async def scenario() -> FakeBle:
        d = provision_device(monkeypatch, ble := FakeBle())
        d.allow_control, d.device_key = allow, "dev_test"
        await d.provision("home", "pw")
        return ble

    caplog.set_level(logging.INFO)
    ble = asyncio.run(scenario())
    assert [m.get("method") for m in ble.written if m.get("method") in ("deviceInfo", "token", "station")] == ["deviceInfo", "token", "station"]
    sends = [r.getMessage() for r in caplog.records if r.getMessage().startswith("ZENDURE SEND provision")]
    assert [m.split()[3] for m in sends] == ["deviceInfo", "network", "station"] and all(r.levelno == logging.INFO for r in caplog.records if "ZENDURE" in r.getMessage())
    assert not any("ZENDURE BLOCKED" in r.getMessage() for r in caplog.records)
    no_address_in_zendure_lines(caplog)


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
SEND_CALLS = {"publish", "post", "put", "write", "write_gatt_char", "_ble_command", "_ble_write", "_ble_send", "device_queue.put_nowait"}
GATED = {  # the write paths: each function calls write_allowed or control_allowed before it sends or queues
    ("zendure/solarflow.py", "ZendureSolarFlow.mqtt_publish", "publish"): 1,  # properties/write, function/invoke (setpoints, entity writes, fetchHems); properties/read passes
    ("zendure/solarflow.py", "ZendureSolarFlow._to_own_broker", "post"): 1,  # POST /rpc Mqtt.SetConfig, reboots the device
    ("zendure/solarflow.py", "ZendureSolarFlow.queue_write", "device_queue.put_nowait"): 1,  # the zenSDK / BLE writes: decided when they are made
}
QUEUED = {  # the zenSDK / BLE sends of what queue_write let through: each function calls log_send before it sends
    ("zendure/solarflow.py", "ZendureSolarFlow.cmd_zensdk", "post"): 1,  # POST /properties/write
    ("zendure/solarflow.py", "ZendureSolarFlow.cmd_ble", "_ble_command"): 1,  # BLE method write
}
EXCEPTIONS = {  # writes allowed in read mode: each function calls log_send before it writes
    ("zendure/device.py", "ZendureDevice.provision", "_ble_send"): 2,  # the user's pairing from the dialog: deviceInfo, station
    ("zendure/device.py", "ZendureDevice.provision", "_ble_write"): 1,  # the user's pairing: network and broker
    ("zendure/device.py", "ZendureDevice.provision", "_ble_command"): 1,  # getInfo while it reboots, a read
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


def send_calls() -> tuple[Counter, set, set]:
    # (file, Class.function, call) -> how often it is called there, the functions that call write_allowed and those that call log_send
    root = Path(zendure_module.__file__).resolve().parents[1]
    found: Counter = Counter()
    gated: set = set()
    logged: set = set()
    for path in sorted(root.rglob("*.py")):
        for node, scope in scopes(ast.parse(path.read_text()), []):
            for n in own_nodes(node):
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute):
                    key = (path.relative_to(root).as_posix(), ".".join(scope))
                    name = f"device_queue.{n.func.attr}" if isinstance(n.func.value, ast.Attribute) and n.func.value.attr == "device_queue" else n.func.attr
                    if name in SEND_CALLS:
                        found[(*key, name)] += 1
                    elif n.func.attr in ("write_allowed", "control_allowed"):
                        gated.add(key)
                    elif n.func.attr == "log_send":
                        logged.add(key)
    return found, gated, logged


def test_every_send_call_is_gated_or_a_listed_read() -> None:
    found, gated, logged = send_calls()
    lists = (GATED, QUEUED, ALLOWED, EXCEPTIONS)
    assert dict(found) == {k: v for listed in lists for k, v in listed.items()}, "a send call was added, moved or removed: gate it with write_allowed or list it as a read with its reason"
    assert sum(len(listed) for listed in lists) == len(set().union(*lists)), "a call in two lists"
    assert {key[:2] for key in GATED} <= gated, "a write path lost its write_allowed gate"
    assert {key[:2] for key in (*QUEUED, *EXCEPTIONS)} <= logged, "a queued send or an exception lost its ZENDURE SEND log"


# B4 follow-up: the default off on every way a device comes in, and a blocked write leaves the entity as it was


def test_a_discovered_device_starts_in_read_mode() -> None:
    from custom_components.zendure_ha.distribution import Distribution
    from custom_components.zendure_ha.zendure.driver import ZendureDriver

    async def scenario() -> list[dict]:
        hass = fake_hass()
        driver = ZendureDriver(hass, "entry", [], Distribution(hass, "entry"))
        found: list[dict] = []
        driver.on_discovered = found.append
        driver.discover("SN_TEST", "solarFlow2400AC", "dev_test", "pk_test")  # mDNS, cloud and BLE call it like this
        driver.discover("SN_TEST2", "solarFlow2400AC", "dev_test2", "pk_test", allow_control=False)  # a newcomer on the own broker
        return found

    found = asyncio.run(scenario())
    assert found[0]["allow_control"] is False and found[1]["allow_control"] is False, "discovery stores read mode, never True"
    assert control_device_from(found[0]).allow_control is False


def control_device_from(data: dict) -> ZendureSolarFlow:
    async def build() -> ZendureSolarFlow:
        d = ZendureSolarFlow(fake_hass(), None, None, "SF2400_T1", dict(data), "SF2400 AC", 2400, -2400)
        d.unload()
        return d

    return asyncio.run(build())


def test_a_device_added_in_the_dialog_starts_in_read_mode() -> None:
    import custom_components.zendure_ha.config_flow as flow

    device_flow = flow.DeviceSubentryFlow()
    device_flow._get_entry = lambda: SimpleNamespace(entry_id="entry", subentries={})
    device_flow.async_create_entry = lambda title, data: data
    data = asyncio.run(device_flow.async_step_user({"sn": "SN_TEST", "product": "solarFlow2400AC"}))
    assert "allow_control" not in data and control_device_from(data).allow_control is False


def test_a_migrated_device_starts_in_read_mode(monkeypatch) -> None:
    import custom_components.zendure_ha.migration as migration_module

    old = SimpleNamespace(id="d1", via_device_id=None, model_id="pk_test", model="SolarFlow 2400 AC", name="old", serial_number="SN_TEST", hw_version="dev_test", identifiers={("zendure_ha", "dev_test"), ("zendure_ha", "SN_TEST")}, connections=set())
    registry = SimpleNamespace(async_update_device=lambda *a, **k: None, async_get_device=lambda **k: None)
    monkeypatch.setattr(migration_module.dr, "async_entries_for_config_entry", lambda reg, entry_id: [old], raising=False)
    monkeypatch.setattr(migration_module.dr, "async_get", lambda hass: registry, raising=False)
    m = migration_module.Migration.__new__(migration_module.Migration)
    m.hass, m.entry, m.devices = SimpleNamespace(config_entries=SimpleNamespace(async_entries=lambda domain: [])), SimpleNamespace(entry_id="entry"), registry
    m.rename_entities = lambda *a: None
    (sub,) = m.migrate_devices()
    assert "allow_control" not in sub.data and control_device_from(dict(sub.data)).allow_control is False


def test_a_stored_allow_control_stays_on_through_the_coordinator() -> None:
    from test_coordinator import _coord, _sub

    async def run() -> None:
        coord, entry = _coord(_sub("01Z", "zendure", "SF800_88", product="solarFlow800", sn="SN_TEST", device_id="dev_test", prodkey="pk_test", allow_control=True))
        coord.sync_devices()
        device = coord.zendure.devices["SN_TEST"]
        coord.hass.config_entries.async_update_subentry(entry, entry.subentries["01Z"], data={**entry.subentries["01Z"].data, "ip": ""})  # an update that does not touch it
        coord.sync_devices()
        assert entry.subentries["01Z"].data["allow_control"] is True and device.allow_control is True and device in coord.distribution.devices
        device.unload()

    asyncio.run(run())


def entity_device(allow: bool) -> ZendureSolarFlow:
    d = control_device(allow)
    d.connection = ConnectionType.LOCAL
    d.update_properties({"properties": {"autoHeat": 0, "autoRecover": 0}}, time.time())  # select and switch come with the first report
    return d


@pytest.mark.parametrize(("allow", "sent"), [(False, 0), (True, 1)])
def test_a_blocked_number_keeps_its_value(allow, sent) -> None:
    async def scenario() -> tuple:
        d = entity_device(allow)
        number = d.entities["minSoc"]
        before = number._attr_native_value
        await number.async_set_native_value(20)
        return before, number._attr_native_value, len(d.mqtt.published)

    before, after, published = asyncio.run(scenario())
    assert (after == before, published) == ((not allow), sent) and (allow is False or after == 20)


@pytest.mark.parametrize(("allow", "sent"), [(False, 0), (True, 1)])
def test_a_blocked_select_keeps_its_option(allow, sent) -> None:
    async def scenario() -> tuple:
        d = entity_device(allow)
        select = d.entities["autoHeat"]
        await select.async_select_option("on")
        return select._attr_current_option, select.value, len(d.mqtt.published)

    assert asyncio.run(scenario()) == (("on", 1, 1) if allow else ("off", 0, 0))


@pytest.mark.parametrize(("allow", "sent"), [(False, 0), (True, 1)])
def test_a_blocked_switch_keeps_its_state(allow, sent) -> None:
    async def scenario() -> tuple:
        d = entity_device(allow)
        switch = d.entities["autoRecover"]
        await switch.async_turn_on()
        return switch._attr_is_on, len(d.mqtt.published)

    assert asyncio.run(scenario()) == (allow, sent)


# B4 second follow-up: zenSDK and BLE decide when a write is made, the move to the own broker after a blocked run, the dialog default


@pytest.mark.parametrize("connection", [ConnectionType.ZENSDK, ConnectionType.BLE])
def test_switching_control_off_on_zensdk_and_ble_sends_the_last_0_w(monkeypatch, caplog, connection) -> None:
    from test_coordinator import _coord, _sub

    async def run() -> tuple:
        session, ble = CountingSession(), CountingBle()
        monkeypatch.setattr(zendure_module, "async_get_clientsession", lambda hass: session)
        async def ble_up(self, read: bool = True) -> bool:
            return True
        monkeypatch.setattr(ZendureSolarFlow, "_ble_connect", ble_up)
        coord, entry = _coord(_sub("01Z", "zendure", "SF800_88", product="solarFlow800", sn="SN_TEST", device_id="dev_test", prodkey="pk_test", allow_control=True))
        coord.sync_devices()
        device = coord.zendure.devices["SN_TEST"]
        device.unload()  # the device task by hand
        device.connection, device.ip, device._ble_client, device.hems_state = connection, "192.0.2.1", ble, True
        coord.hass.config_entries.async_update_subentry(entry, entry.subentries["01Z"], data={**entry.subentries["01Z"].data, "allow_control": False})
        coord.sync_devices()  # power_off queues the 0 W and hemsState 0 while still allowed, then the flag drops
        assert device.allow_control is False
        await drain(device)
        device.entity_write(device.entities["minSoc"], 150)  # after: blocked, not even queued
        await drain(device)
        return session.posts, [m["properties"] for m in ble.written]

    caplog.set_level(logging.INFO)
    posts, written = asyncio.run(run())
    if connection == ConnectionType.ZENSDK:
        assert posts == ["http://192.0.2.1/properties/write"] * 2 and written == []
    else:
        assert posts == [] and written == [{"acMode": 2, "outputLimit": 0, "inputLimit": 0}, {"hemsState": 0}]
    sends = [r.getMessage() for r in caplog.records if r.getMessage().startswith("ZENDURE SEND")]
    blocked = [r.getMessage() for r in caplog.records if r.getMessage().startswith("ZENDURE BLOCKED")]
    assert len(sends) == 2 and len(blocked) == 1 and "entity minSoc" in blocked[0], (sends, blocked)  # once each, where it is decided or sent
    no_address_in_zendure_lines(caplog)


def test_a_write_made_while_blocked_is_never_sent(monkeypatch) -> None:
    # decided when it is made: switched on before the device task runs, the blocked write still does not go
    async def scenario() -> list:
        session = CountingSession()
        monkeypatch.setattr(zendure_module, "async_get_clientsession", lambda hass: session)
        d = control_device(False)
        d.connection = ConnectionType.ZENSDK
        d.properties_write({"minSoc": 150})
        d.allow_control = True
        await drain(d)
        return session.posts

    assert asyncio.run(scenario()) == []


def test_the_move_to_the_own_broker_comes_once_control_is_on(caplog) -> None:
    async def scenario() -> list:
        driver = SimpleNamespace(broker=SimpleNamespace(server=object()), broker_host="192.0.2.2", devices={})
        d = control_device(False)
        d.driver, d.mqtt, d.esp_version = driver, None, 0x3000
        session = CountingSession()
        for _ in range(3):
            await d._to_own_broker(session)
        assert session.posts == [] and sum("ZENDURE BLOCKED" in r.getMessage() for r in caplog.records) == 1, "one warning over several polls"
        d.allow_control = True
        for _ in range(3):
            await d._to_own_broker(session)
        return session.posts

    caplog.set_level(logging.INFO)
    assert asyncio.run(scenario()) == ["http://192.0.2.1/rpc"], "switched on later, moved once"


def test_a_subentry_without_the_key_leaves_the_fleet() -> None:
    # coordinator.py: a subentry whose data lost the key (written without it) counts as off
    from test_coordinator import _coord, _sub

    async def run() -> None:
        coord, entry = _coord(_sub("01Z", "zendure", "SF800_88", product="solarFlow800", sn="SN_TEST", device_id="dev_test", prodkey="pk_test", allow_control=True))
        coord.sync_devices()
        device = coord.zendure.devices["SN_TEST"]
        assert device in coord.distribution.devices
        coord.hass.config_entries.async_update_subentry(entry, entry.subentries["01Z"], data={k: v for k, v in entry.subentries["01Z"].data.items() if k != "allow_control"})
        coord.sync_devices()
        assert device.allow_control is False and device not in coord.distribution.devices
        device.unload()

    asyncio.run(run())


@pytest.mark.parametrize(("stored", "shown"), [(None, False), (True, True), (False, False)])
def test_the_reconfigure_form_shows_allow_control_off_unless_stored(stored, shown) -> None:
    import custom_components.zendure_ha.config_flow as flow

    data = {"product": "solarFlow800Pro", "sn": "SN_TEST", "ip": "", "blemac": "", **({} if stored is None else {"allow_control": stored})}
    sub = SimpleNamespace(data=data, title="SF800Pro_ST")
    device_flow = flow.DeviceSubentryFlow()
    device_flow.hass = SimpleNamespace(data={})
    device_flow._get_reconfigure_subentry = lambda: sub
    device_flow._get_entry = lambda: SimpleNamespace(entry_id="entry")
    device_flow.add_suggested_values_to_schema = lambda schema, suggested: suggested
    device_flow.async_show_form = lambda **kwargs: kwargs
    assert device_flow.reconfigure_form({})["data_schema"]["allow_control"] is shown


# B4 finding 4: a write taken off the queue and put back after a recovery is decided again; switching off reaches an offline device


class BodySession(CountingSession):
    def __init__(self) -> None:
        super().__init__()
        self.bodies: list[dict] = []

    def post(self, url: str, data=None, headers=None, timeout=None) -> Response:
        self.bodies.append({k: v for k, v in json.loads(data)["properties"].items()})
        return super().post(url, data, headers, timeout)


@pytest.mark.parametrize("connection", [ConnectionType.ZENSDK, ConnectionType.BLE])
def test_switching_off_during_a_recovery_sends_the_0_w_and_not_the_old_setpoint(monkeypatch, connection) -> None:
    from test_coordinator import _coord, _sub

    async def run() -> list[dict]:
        session, ble = BodySession(), CountingBle()
        monkeypatch.setattr(zendure_module, "async_get_clientsession", lambda hass: session)
        async def ble_up(self, read: bool = True) -> bool:
            return True
        monkeypatch.setattr(ZendureSolarFlow, "_ble_connect", ble_up)
        coord, entry = _coord(_sub("01Z", "zendure", "SF800_88", product="solarFlow800", sn="SN_TEST", device_id="dev_test", prodkey="pk_test", allow_control=True))
        coord.sync_devices()
        device = coord.zendure.devices["SN_TEST"]
        device.ip, device._ble_client, device.hems_state = "192.0.2.1", ble, True

        async def recover() -> None:
            # while the device is being recovered, the user switches control off; then it is back
            coord.hass.config_entries.async_update_subentry(entry, entry.subentries["01Z"], data={**entry.subentries["01Z"].data, "allow_control": False})
            coord.sync_devices()
            device.connection, device._msg_update = connection, time.time()

        device.cmd_recover = recover
        device.connection, device._msg_update = connection, 0.0  # stale: the task marks it offline when it takes the next command
        device.queue_write(Command.POWER, zendure_module._limits(500))  # the setpoint, made while allowed
        for _ in range(200):
            await asyncio.sleep(0.01)
            if device.device_queue.empty() and device.allow_control is False and (session.bodies or ble.written):
                break
        await asyncio.sleep(0.05)
        device._ble_client = None  # nothing to disconnect in the test
        device.unload()
        return session.bodies if connection == ConnectionType.ZENSDK else [m["properties"] for m in ble.written]

    assert asyncio.run(run()) == [{"acMode": 2, "outputLimit": 0, "inputLimit": 0}, {"hemsState": 0}], "the 0 W and hemsState 0 after the recovery, never the old 500 W"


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


# B4 with B4a: read_only stays the hard outer gate; allowed by allow_control, a write it stops logs ZENDURE READ ONLY and never ZENDURE SEND


@pytest.mark.parametrize("connection", [ConnectionType.LOCAL, ConnectionType.ZENSDK, ConnectionType.BLE])
def test_read_only_stops_an_allowed_write_without_a_send_line(monkeypatch, caplog, connection) -> None:
    async def scenario() -> tuple:
        session, ble = CountingSession(), CountingBle()
        monkeypatch.setattr(zendure_module, "async_get_clientsession", lambda hass: session)
        async def ble_up(self, read: bool = True) -> bool:
            return True
        monkeypatch.setattr(ZendureSolarFlow, "_ble_connect", ble_up)
        d = control_device(True)
        d.driver = SimpleNamespace(read_only=True, devices={})
        d.connection, d._ble_client = connection, ble
        d.properties_write({"minSoc": 150})
        await drain(d)
        return d.mqtt.published, session.posts, ble.written

    caplog.set_level(logging.INFO)
    assert asyncio.run(scenario()) == ([], [], [])
    lines = [r.getMessage() for r in caplog.records if "ZENDURE" in r.getMessage()]
    assert len(lines) == 1 and lines[0].startswith("ZENDURE READ ONLY"), lines
