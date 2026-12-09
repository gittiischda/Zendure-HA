"""Local wk patch B4a on v2: the entry's read_only setting; one gate (zendure/device.py transmit) every send to a device passes."""

import ast
import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import fake_hass
import custom_components.zendure_ha.config_flow as flow
import custom_components.zendure_ha.zendure.device as device_module
import custom_components.zendure_ha.zendure.solarflow as zendure_module
from custom_components.zendure_ha.binary_sensor import HaBinarySensor
from custom_components.zendure_ha.config import Config
from custom_components.zendure_ha.coordinator import Coordinator
from custom_components.zendure_ha.distribution import Distribution
from custom_components.zendure_ha.number import HaNumber
from custom_components.zendure_ha.select import HaSelect
from custom_components.zendure_ha.sensor import HaSensor
from custom_components.zendure_ha.switch import HaSwitch
from custom_components.zendure_ha.zendure.broker import Connection, ZendureBroker, packet, text
from custom_components.zendure_ha.zendure.device import ConnectionType, transmit
from custom_components.zendure_ha.zendure.driver import ZendureDriver
from custom_components.zendure_ha.zendure.solarflow import ZendureHyper, ZendureSolarFlow

for cls in (HaSensor, HaNumber, HaBinarySensor, HaSelect, HaSwitch):
    cls.add = staticmethod(lambda *a, **k: None)  # no HA platform in tests

PACKAGE = Path(__file__).resolve().parents[2] / "custom_components" / "zendure_ha"
IP = "192.0.2.10"
LOGGER = "custom_components.zendure_ha.zendure.device"


def warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING and "ZENDURE READ ONLY" in r.getMessage()]


class FakeMqtt:
    def __init__(self) -> None:
        self.published: list[tuple[str, str]] = []
        self.subscribed: list[str] = []

    def publish(self, topic: str, payload: str) -> None:
        self.published.append((topic, payload))

    def subscribe(self, topic: str) -> None:
        self.subscribed.append(topic)


class Response:
    status = 200

    def __init__(self, body: str) -> None:
        self._body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc) -> bool:
        return False

    async def text(self) -> str:
        return self._body


class Session:
    def __init__(self, report: dict | None = None) -> None:
        self.report = report or {}
        self.posts: list[str] = []
        self.gets: list[str] = []

    def post(self, url: str, data=None, headers=None, timeout=None) -> Response:
        self.posts.append(url)
        return Response("{}")

    def get(self, url: str, headers=None, timeout=None) -> Response:
        self.gets.append(url)
        return Response(json.dumps(self.report))


class FakeBle:
    def __init__(self) -> None:
        self.is_connected = True
        self.written: list[dict] = []
        self.notify = None

    async def start_notify(self, char: str, callback) -> None:
        self.notify = callback
        callback(None, bytearray(b'{"method": "BLESPP"}'))

    async def write_gatt_char(self, char: str, data: bytes, response: bool = False) -> None:
        self.written.append(message := json.loads(data))
        if message.get("method") == "deviceInfo":
            self.notify(None, bytearray(b'{"messageId": 101, "deviceId": "simdev"}'))

    async def disconnect(self) -> None:
        self.is_connected = False


def make_device(read_only: bool, **driver) -> ZendureSolarFlow:
    # built without a driver (no registry), then given one that only carries what the tested path reads
    d = ZendureSolarFlow(fake_hass(), None, None, "SF2400_D9", {"prodkey": "gDa3tb", "device_id": "simdev", "sn": "AB3CD9", "allow_control": True}, "SF2400 AC", 2400, -2400)  # control on: B4's allow_control is off by default, these tests are about read_only
    d.unload()  # the rounds are driven by hand
    for e in d.entities.values():
        if e is not None:
            e.hass = None
    d.driver = SimpleNamespace(read_only=read_only, **driver)
    d.mqtt = FakeMqtt()
    d.soc = 50.0
    return d


def make_driver(read_only: bool) -> ZendureDriver:
    hass = fake_hass()
    driver = ZendureDriver(hass, "entry", [], Distribution(hass, "entry"))
    driver.read_only = read_only
    driver.devices["AB3CD9"] = SimpleNamespace(device_key="simdev", prodkey="gDa3tb", connection=0, mqtt=None, ip=IP)
    return driver


# --- the setting ---


def test_read_only_is_an_expert_setting_of_the_entry_default_off() -> None:
    field = next(f for f in ZendureDriver.CONFIG if f.id == "read_only")
    assert field.cast is bool and field.expert and field.section_key == "expert" and not field.required and field.selector == {"boolean": {}}
    hass = fake_hass()
    driver = ZendureDriver(hass, "entry", [], Distribution(hass, "entry"))
    assert driver.read_only is False, "off unless the entry says so"
    settings = Config()
    settings.payload = {"zendure": {"apptoken": "", "read_only": True}}
    settings.deserialize(driver, ZendureDriver.CONFIG)
    assert driver.read_only is True, "read from the entry data like mqtt_log"


class Entry:
    # the config entry as the coordinator sees it: the stored data, its subentries, the update hooks
    def __init__(self, data: dict) -> None:
        self.entry_id = "entry"
        self.data = data
        self.subentries: dict = {}

    def add_update_listener(self, fn):
        return lambda: None

    def async_on_unload(self, fn) -> None:
        pass


def set_up(entry: Entry) -> Coordinator:
    # what a setup of the entry, also the one after a restart, does with the settings: a new coordinator, the stored data applied
    hass = fake_hass()
    hass.config_entries = SimpleNamespace(async_add_subentry=lambda e, sub: e.subentries.__setitem__(sub.subentry_id, sub) or True, async_entries=lambda domain=None: [])
    coord = Coordinator(hass, entry)
    coord.apply_settings()
    return coord


def command_sent(driver: ZendureDriver) -> int:
    # one property write of a device on this driver over the broker: how many reached the client
    async def scenario() -> int:
        d = make_device(False)
        d.driver, d.connection = driver, ConnectionType.LOCAL
        d.properties_write({"acMode": 1})
        return len(d.mqtt.published)

    return asyncio.run(scenario())


def test_a_new_setup_without_a_value_is_not_read_only(caplog) -> None:
    caplog.set_level(logging.WARNING, logger=LOGGER)
    # the settings form of a new entry: the defaults, read_only not touched
    data = flow.settings({"max_kw": 17.0, "apptoken": "", "expert": dict(flow.DEFAULTS["zendure"])}, {})
    assert "read_only" not in data["zendure"]
    coord = set_up(Entry(data))
    assert coord.zendure.read_only is False
    assert command_sent(coord.zendure) == 1 and warnings(caplog) == [], "nothing blocked"


def test_a_stored_read_only_survives_a_restart(caplog) -> None:
    caplog.set_level(logging.WARNING, logger=LOGGER)
    # switched on in the form, stored in the entry data
    data = flow.settings({"max_kw": 17.0, "apptoken": "", "expert": {**flow.DEFAULTS["zendure"], "read_only": True}}, {})
    assert data["zendure"]["read_only"] is True
    entry = Entry(data)
    for _ in range(2):  # the setup, then the setup after a restart from the same stored data
        coord = set_up(entry)
        assert coord.zendure.read_only is True
        assert command_sent(coord.zendure) == 0
    assert warnings(caplog) == ["ZENDURE READ ONLY iot/gDa3tb/simdev/properties/write to SF2400_D9: not sent"] * 2


def test_read_only_has_a_translation_everywhere() -> None:
    for path in [PACKAGE / "strings.json", *sorted((PACKAGE / "translations").glob("*.json"))]:
        config = json.loads(path.read_text(encoding="utf-8"))["config"]["step"]
        for step in ("user", "reconfigure"):
            expert = config[step]["sections"]["expert"]
            assert expert["data"]["read_only"] and expert["data_description"]["read_only"], (path.name, step)


def test_the_gate_lets_everything_through_when_off_and_only_reads_when_on(caplog) -> None:
    caplog.set_level(logging.WARNING, logger=LOGGER)
    for driver in (None, SimpleNamespace(), SimpleNamespace(read_only=False), SimpleNamespace(read_only="yes")):
        assert transmit(driver, "iot/pk/dev/properties/write", "x"), "only a real True blocks"
    on = SimpleNamespace(read_only=True)
    for path in ("iot/pk/dev/properties/read", "BLE read", "BLE BLESPP_OK"):
        assert transmit(on, path, "x")
    assert warnings(caplog) == []
    for path in ("iot/pk/dev/properties/write", "iot/pk/dev/function/invoke", "iot/pk/dev/time-sync/reply", "iot/pk/dev/register/replay", "POST /properties/write", "POST /rpc Mqtt.SetConfig", "BLE write", "BLE token", "BLE provision"):
        assert not transmit(on, path, "x")
    assert warnings(caplog)[0] == "ZENDURE READ ONLY iot/pk/dev/properties/write to x: not sent" and len(warnings(caplog)) == 9


# --- MQTT: device commands (cloud broker, configured or own broker) ---


@pytest.mark.parametrize("read_only, sent", [(True, 0), (False, 1)])
def test_mqtt_command(caplog, read_only: bool, sent: int) -> None:
    caplog.set_level(logging.WARNING, logger=LOGGER)

    async def scenario() -> ZendureSolarFlow:
        d = make_device(read_only)
        d.connection = ConnectionType.LOCAL
        d.properties_write({"acMode": 1})
        return d

    d = asyncio.run(scenario())
    assert len(d.mqtt.published) == sent
    assert warnings(caplog) == (["ZENDURE READ ONLY iot/gDa3tb/simdev/properties/write to SF2400_D9: not sent"] if read_only else [])


@pytest.mark.parametrize("read_only, sent", [(True, 0), (False, 1)])
def test_hyper_auto_model_reset_respects_read_only(caplog, read_only: bool, sent: int) -> None:
    caplog.set_level(logging.WARNING, logger=LOGGER)

    async def scenario() -> ZendureHyper:
        d = ZendureHyper(fake_hass(), None, None, "Hyper2000_D9", {"prodkey": "gDa3tb", "device_id": "simdev", "sn": "AB3CD9", "allow_control": True}, "Hyper 2000", 1200, -1200)
        d.unload()
        for e in d.entities.values():
            if e is not None:
                e.hass = None
        d.driver = SimpleNamespace(read_only=read_only)
        d.mqtt = FakeMqtt()
        d.connection = ConnectionType.LOCAL
        d.update_properties({"properties": {"autoModel": 8}}, 1.0)
        return d

    d = asyncio.run(scenario())
    assert len(d.mqtt.published) == sent
    assert warnings(caplog) == (["ZENDURE READ ONLY iot/gDa3tb/simdev/properties/write to Hyper2000_D9: not sent"] if read_only else [])


@pytest.mark.parametrize("read_only, sent", [(True, 0), (False, 1)])
def test_mqtt_time_sync_reply(caplog, read_only: bool, sent: int) -> None:
    caplog.set_level(logging.WARNING, logger=LOGGER)
    driver, client = make_driver(read_only), FakeMqtt()
    driver._on_device_message(client, ConnectionType.CLOUD, "/gDa3tb/simdev/time-sync", "gDa3tb", "simdev", "time-sync", {"messageId": 1})
    assert [t for t, _ in client.published] == ["iot/gDa3tb/simdev/time-sync/reply"] * sent
    assert len(warnings(caplog)) == 1 - sent


@pytest.mark.parametrize("read_only, sent", [(True, 0), (False, 1)])
def test_mqtt_register_reply_and_its_extras(caplog, read_only: bool, sent: int) -> None:
    caplog.set_level(logging.WARNING, logger=LOGGER)
    driver, client, extras = make_driver(read_only), FakeMqtt(), []
    driver.on_register = lambda drv, cl, topic: extras.append(topic)
    driver._on_device_message(client, ConnectionType.LOCAL, "/gDa3tb/simdev/register", "gDa3tb", "simdev", "register", {"params": {"token": "t", "deviceSn": "AB3CD9"}})
    assert [t for t, _ in client.published] == ["iot/gDa3tb/simdev/register/replay"] * sent
    assert extras == ["/gDa3tb/simdev/register"] * sent, "the extras publish after the reply: no reply, no extras"
    assert warnings(caplog) == (["ZENDURE READ ONLY iot/gDa3tb/simdev/register/replay to simdev: not sent"] if read_only else [])


def test_mqtt_reporting_kick_still_goes_out_when_on(caplog) -> None:
    caplog.set_level(logging.WARNING, logger=LOGGER)
    driver, client = make_driver(True), FakeMqtt()
    driver._on_mqtt_connect(client, ConnectionType.CLOUD, None, 0, None)
    assert client.published == [("iot/gDa3tb/simdev/properties/read", json.dumps({"properties": ["getAll"]}))]
    assert warnings(caplog) == []


# --- the own broker: protocol acks and the reporting kick go out, a reply to the device does not ---


class FakeWriter:
    def __init__(self) -> None:
        self.written: list[bytes] = []

    def write(self, data: bytes) -> None:
        self.written.append(data)

    def is_closing(self) -> bool:
        return False


@pytest.mark.parametrize("read_only", [True, False])
def test_own_broker(caplog, read_only: bool) -> None:
    caplog.set_level(logging.WARNING, logger=LOGGER)

    async def scenario() -> list[bytes]:
        driver = make_driver(read_only)
        broker, writer = ZendureBroker(driver), FakeWriter()
        conn, reader = Connection(writer, IP, {"simdev"}), asyncio.StreamReader()
        reader.feed_data(packet(0x82, b"\0\x01" + text("iot/gDa3tb/simdev/#") + b"\x01"))
        reader.feed_data(packet(0x30, text("/gDa3tb/simdev/time-sync") + b'{"messageId": 2}'))
        assert await broker._packet(conn, reader) and await broker._packet(conn, reader)
        return writer.written

    written = asyncio.run(scenario())
    assert written[0] == packet(0x90, b"\0\x01\0"), "SUBACK"
    assert b"properties/read" in written[1], "the reporting kick"
    assert len(written) == (2 if read_only else 3) and (read_only or b"time-sync/reply" in written[2])
    assert len(warnings(caplog)) == int(read_only)


# --- zenSDK HTTP: the property write, and Mqtt.SetConfig ---


@pytest.mark.parametrize("read_only, sent", [(True, 0), (False, 1)])
def test_zensdk_write_blocked_report_read(monkeypatch, caplog, read_only: bool, sent: int) -> None:
    caplog.set_level(logging.WARNING, logger=LOGGER)
    session = Session({"properties": {"electricLevel": 55}})
    monkeypatch.setattr(zendure_module, "async_get_clientsession", lambda hass: session)

    async def scenario() -> ZendureSolarFlow:
        d = make_device(read_only)
        d.ip, d.mqtt = IP, None
        await d.cmd_zensdk({"properties": {"acMode": 1}})
        return d

    d = asyncio.run(scenario())
    assert session.posts == [f"http://{IP}/properties/write"] * sent
    assert session.gets == [f"http://{IP}/properties/report"], "the report is read either way"
    assert d.soc == 55 and d.connection == ConnectionType.ZENSDK
    assert warnings(caplog) == (["ZENDURE READ ONLY POST /properties/write to SF2400_D9: not sent"] if read_only else [])


@pytest.mark.parametrize("read_only, sent", [(True, 0), (False, 1)])
def test_zensdk_set_config(caplog, read_only: bool, sent: int) -> None:
    caplog.set_level(logging.WARNING, logger=LOGGER)

    async def scenario() -> Session:
        d = make_device(read_only, broker=SimpleNamespace(server=object()), broker_host="192.0.2.1")
        d.ip, d.mqtt, d.esp_version = IP, None, 0x3015
        session = Session()
        await d._to_own_broker(session)
        await d._to_own_broker(session)  # once per run, also the warning
        return session

    assert asyncio.run(scenario()).posts == [f"http://{IP}/rpc"] * sent
    assert len(warnings(caplog)) == 1 - sent


# --- BLE: commands, the reporting read, the greeting ack, provisioning ---


@pytest.mark.parametrize("read_only, sent", [(True, 0), (False, 1)])
def test_ble_command(caplog, read_only: bool, sent: int) -> None:
    caplog.set_level(logging.WARNING, logger=LOGGER)

    async def scenario() -> tuple[bool, FakeBle]:
        d = make_device(read_only)
        d._ble_client = ble = FakeBle()
        return await d._ble_command({"properties": {"acMode": 1}}, "write"), ble

    ok, ble = asyncio.run(scenario())
    assert len(ble.written) == sent and ok is bool(sent)
    assert warnings(caplog) == (["ZENDURE READ ONLY BLE write to SF2400_D9: not sent"] if read_only else [])


def test_ble_reads_and_the_greeting_ack_still_go_out_when_on(caplog) -> None:
    caplog.set_level(logging.WARNING, logger=LOGGER)

    async def scenario() -> FakeBle:
        d = make_device(True)
        d._ble_client = ble = FakeBle()
        assert await d._ble_command({"properties": ["getAll"], "method": "read"})
        d._ble_on_notify(None, bytearray(b'{"method": "BLESPP"}'))
        await asyncio.sleep(0)  # the ack is its own task
        return ble

    ble = asyncio.run(scenario())
    assert [m["method"] for m in ble.written] == ["read", "BLESPP_OK"]
    assert warnings(caplog) == []


class ProvisionError(Exception):
    pass


@pytest.mark.parametrize("read_only", [True, False])
def test_ble_provisioning(monkeypatch, caplog, read_only: bool) -> None:
    caplog.set_level(logging.WARNING, logger=LOGGER)
    for name in ("PROVISION_STEP_S", "PROVISION_SWITCH_S", "PROVISION_POLL_S", "BLE_RETRY_S"):
        monkeypatch.setattr(device_module, name, 0)
    monkeypatch.setattr(device_module, "PROVISION_DEADLINE_S", 0.2)
    monkeypatch.setattr(device_module, "HomeAssistantError", ProvisionError)
    monkeypatch.setattr(device_module.bluetooth, "async_ble_device_from_address", lambda hass, address, connectable: object(), raising=False)
    ble, connects = FakeBle(), []

    async def connect(client_class, device, name):
        connects.append(name)
        return ble

    monkeypatch.setattr(device_module, "establish_connection", connect)

    async def scenario() -> None:
        d = make_device(read_only, broker_host="192.0.2.1", broker=SimpleNamespace(server=None))
        d.hass.async_create_task = lambda coro: asyncio.get_running_loop().create_task(coro)
        d.blemac = "AA:BB:CC:DD:EE:FF"
        if read_only:
            with pytest.raises(ProvisionError, match="read only"):
                await d.provision("home", "pw")
        else:
            await d.provision("home", "pw")

    asyncio.run(scenario())
    if read_only:
        assert connects == [] and ble.written == []
        assert warnings(caplog) == ["ZENDURE READ ONLY BLE provision to SF2400_D9: not sent"]
    else:
        assert [m.get("method") for m in ble.written].count("token") == 1, "the network message, as before"
        assert warnings(caplog) == []


# --- every send primitive in the package sits behind the gate ---

SEND = {"publish", "post", "put", "patch", "request", "write_gatt_char", "write_gatt_descriptor"}
# (file, function, primitive): why this send may skip the gate
ALLOWED = {
    ("zendure/driver.py", "connect", "post"): "the Zendure cloud API: the account's device list, a read that reaches no device",
    ("zendure/broker.py", "publish", "write"): "Connection.publish is the own broker's publish primitive; every caller of .publish( is checked",
    ("zendure/broker.py", "_packet", "write"): "the MQTT 3.1.1 acks (CONNACK, PUBACK/PUBREC, PUBCOMP, SUBACK, UNSUBACK, PINGRESP): without them a device cannot stay on the own broker and report; no application data",
}
# the send sites the gate guards today; the scan must find them, or it proves nothing
INVENTORY = {
    ("zendure/solarflow.py", "mqtt_publish", "publish"),  # every device command over MQTT: properties/write, function/invoke
    ("zendure/solarflow.py", "cmd_zensdk", "post"),  # POST /properties/write
    ("zendure/solarflow.py", "_to_own_broker", "post"),  # POST /rpc Mqtt.SetConfig
    ("zendure/device.py", "_ble_write", "write_gatt_char"),  # every BLE command, provisioning and the reporting read
    ("zendure/device.py", "_ble_on_notify", "write_gatt_char"),  # the BLESPP_OK ack (a read, passes)
    ("zendure/driver.py", "probe_ble", "write_gatt_char"),  # the BLESPP_OK ack of the probe (a read, passes)
    ("zendure/driver.py", "_on_mqtt_connect", "publish"),  # the reporting kick (a read, passes)
    ("zendure/driver.py", "_on_device_message", "publish"),  # the time-sync reply
    ("zendure/driver.py", "_register_reply", "publish"),  # the register reply
    ("zendure/broker.py", "_packet", "publish"),  # the reporting kick on the own broker (a read, passes)
}


def primitive(node: ast.Call) -> str | None:
    if not isinstance(node.func, ast.Attribute):
        return None
    if node.func.attr in SEND:
        return node.func.attr
    owner = node.func.value
    if node.func.attr == "write" and ((isinstance(owner, ast.Name) and owner.id == "writer") or (isinstance(owner, ast.Attribute) and owner.attr == "writer")):
        return "write"  # the raw socket of the own broker
    return None


def is_gate(test: ast.expr) -> bool:
    # `if transmit(...)` or `if a and transmit(...)`; never under `or` or `not`
    def call(e: ast.expr) -> bool:
        return isinstance(e, ast.Call) and isinstance(e.func, ast.Name) and e.func.id == "transmit"

    return call(test) or (isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And) and any(call(v) for v in test.values))


def send_sites(root: Path) -> tuple[set, list]:
    gated, ungated = set(), []
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"))
        parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or (kind := primitive(node)) is None:
                continue
            child, parent, guarded, function = node, parents.get(node), False, "<module>"
            while parent is not None:
                if isinstance(parent, ast.If) and child in parent.body and is_gate(parent.test):
                    guarded = True
                if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    function = parent.name
                    break
                child, parent = parent, parents.get(parent)
            site = (rel, function, kind)
            if guarded:
                gated.add(site)
            elif site not in ALLOWED:
                ungated.append(f"{rel}:{node.lineno} {function} .{kind}(")
    return gated, ungated


def test_every_send_to_a_device_passes_the_gate() -> None:
    gated, ungated = send_sites(PACKAGE)
    assert ungated == [], f"send outside transmit(): {ungated}"
    assert INVENTORY <= gated, f"not found behind the gate: {sorted(INVENTORY - gated)}"


def test_the_gate_checks_the_setting() -> None:
    # the one gate reads read_only itself; a gate that never says no proves nothing
    tree = ast.parse((PACKAGE / "zendure" / "device.py").read_text(encoding="utf-8"))
    gate = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "transmit")
    body = ast.Module(body=gate.body[1:], type_ignores=[])  # without the docstring
    assert any(isinstance(n, ast.Constant) and n.value == "read_only" for n in ast.walk(body)) and any(isinstance(n, ast.Return) and isinstance(n.value, ast.Constant) and n.value.value is False for n in ast.walk(body))
