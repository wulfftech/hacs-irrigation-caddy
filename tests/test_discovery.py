"""Finding controllers on the network. The transport is faked: nothing is sent."""
import asyncio
import importlib
import json
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
MAC = "0004A3000001"
# The shape of a real reply (firmware ICEthS1-2.0.197), with a made-up address.
REPLY = b"IRRIGATIONCADDY\r\n00-04-A3-00-00-01\r\n"


@pytest.fixture(scope="module")
def discovery():
    return importlib.import_module("irrigation_caddy.discovery")


@pytest.fixture(scope="module")
def flow_module():
    return importlib.import_module("irrigation_caddy.config_flow")


def test_a_reply_is_parsed(discovery):
    assert discovery.parse_reply(REPLY, "192.0.2.5") == ("192.0.2.5", "IRRIGATIONCADDY", MAC)
    padded = b"GARDEN         \r\n00-04-a3-00-00-01\r\n\x00extra"
    assert discovery.parse_reply(padded, "192.0.2.5") == ("192.0.2.5", "GARDEN", MAC)


@pytest.mark.parametrize("data", [
    b"", b"Discovery: Who is out there?", b"name only\r\n", b"a\r\nnot a mac\r\n", b"\xff\xfe",
])
def test_other_packets_are_ignored(discovery, data):
    assert discovery.parse_reply(data, "192.0.2.5") is None


class FakeTransport:
    def __init__(self, protocol, replies, fail):
        self.protocol, self.replies, self.fail = protocol, replies, fail
        self.sent, self.closed = [], False

    def sendto(self, data, addr):
        self.sent.append((data, addr))
        if addr[0] in self.fail:
            raise OSError("no route")
        for reply, host in self.replies:
            self.protocol.datagram_received(reply, (host, 30303))

    def close(self):
        self.closed = True


def fake_network(monkeypatch, replies=(), fail=(), broken=False):
    made = []

    async def endpoint(self, factory, **kwargs):
        if broken:
            raise OSError("no socket")
        assert kwargs["allow_broadcast"] is True
        protocol = factory()
        made.append(FakeTransport(protocol, replies, fail))
        return made[-1], protocol

    monkeypatch.setattr(asyncio.BaseEventLoop, "create_datagram_endpoint", endpoint)
    return made


def test_the_query_goes_to_every_target_and_replies_are_merged(discovery, monkeypatch):
    made = fake_network(
        monkeypatch, replies=[(REPLY, "192.0.2.5"), (b"noise", "192.0.2.9")], fail={"198.51.100.255"})
    found = asyncio.run(discovery.async_discover(["198.51.100.255", "255.255.255.255"], timeout=0))
    assert found == [("192.0.2.5", "IRRIGATIONCADDY", MAC)]
    assert made[0].sent == [
        (b"Discovery: Who is out there?", ("198.51.100.255", 30303)),
        (b"Discovery: Who is out there?", ("255.255.255.255", 30303)),
    ]
    assert made[0].closed


def test_an_unusable_network_finds_nothing(discovery, monkeypatch):
    fake_network(monkeypatch, broken=True)
    assert asyncio.run(discovery.async_discover(["255.255.255.255"], timeout=0)) == []


# --- the config flow -----------------------------------------------------------


def configured(host, mac=None):
    data = {"host": host, "port": 80}
    if mac:
        data["mac"] = mac
    return types.SimpleNamespace(entry_id=host, unique_id=f"{host}:80", data=data)


@pytest.fixture
def make_flow(flow_module, monkeypatch):
    def make(*entries, replies=(), controllers=(), names=None):
        probed = []

        async def discover(targets):
            return [flow_module.Found(host, "IRRIGATIONCADDY", mac) for host, mac in replies]

        async def test(host, port):
            probed.append(host)
            return host in controllers

        async def addresses(host):
            return {host, *((names or {}).get(host, ()))}

        monkeypatch.setattr(flow_module, "async_discover", discover)
        monkeypatch.setattr(flow_module, "_async_test_connection", test)
        monkeypatch.setattr(flow_module, "_async_addresses", addresses)
        flow = flow_module.IrrigationCaddyConfigFlow()
        flow.context = {}
        flow.hass = types.SimpleNamespace(
            config_entries=types.SimpleNamespace(async_entries=lambda domain: list(entries)))
        flow.probed = probed
        return flow

    return make


def choices(result):
    selector = next(iter(result["data_schema"].schema.values()))
    return [option["value"] for option in selector.config.options]


def test_controllers_found_are_offered_with_manual_entry(make_flow):
    flow = make_flow(
        replies=[("192.0.2.5", MAC), ("192.0.2.9", "0004A3000009")], controllers={"192.0.2.5"})

    async def go():
        result = await flow.async_step_user()
        assert result["step_id"] == "pick"
        assert choices(result) == ["192.0.2.5", "manual"]  # .9 is some other Microchip device
        created = await flow.async_step_pick({"host": "192.0.2.5"})
        assert created["type"] == "create_entry"
        assert created["data"] == {"host": "192.0.2.5", "port": 80, "mac": MAC}
        assert flow.unique_id == "192.0.2.5:80"
    asyncio.run(go())


def test_enter_address_opens_the_address_form(make_flow):
    flow = make_flow(replies=[("192.0.2.5", MAC)], controllers={"192.0.2.5", "192.0.2.77"})

    async def go():
        await flow.async_step_user()
        form = await flow.async_step_pick({"host": "manual"})
        assert form["step_id"] == "manual" and not form["errors"]
        created = await flow.async_step_manual({"host": "192.0.2.77", "port": 80})
        assert created["data"] == {"host": "192.0.2.77", "port": 80}
    asyncio.run(go())


def test_a_controller_that_stops_answering_is_reported(make_flow):
    answering = {"192.0.2.5"}
    flow = make_flow(replies=[("192.0.2.5", MAC)], controllers=answering)

    async def go():
        await flow.async_step_user()
        answering.clear()
        result = await flow.async_step_pick({"host": "192.0.2.5"})
        assert result["step_id"] == "pick" and result["errors"] == {"base": "cannot_connect"}
    asyncio.run(go())


def test_nothing_found_goes_straight_to_the_address(make_flow):
    async def go():
        result = await make_flow().async_step_user()
        assert result["step_id"] == "manual" and not result["errors"]
    asyncio.run(go())


@pytest.mark.parametrize("entry,names", [
    (configured("192.0.2.5"), None),                                  # by address
    (configured("caddy.example"), {"caddy.example": ["192.0.2.5"]}),  # by name
    (configured("192.0.2.200", MAC), None),                           # by MAC, new address
])
def test_a_configured_controller_is_not_offered_again(make_flow, entry, names):
    flow = make_flow(entry, replies=[("192.0.2.5", MAC)], controllers={"192.0.2.5"}, names=names)

    async def go():
        assert (await flow.async_step_user())["step_id"] == "manual"
        assert flow.probed == []  # and it is not asked anything

        info = types.SimpleNamespace(
            ip="192.0.2.5", hostname="irrigationcaddy", macaddress="0004a3000001")
        assert await flow.async_step_dhcp(info) == {"type": "abort", "reason": "already_configured"}
    asyncio.run(go())


def test_dhcp_discovery_asks_before_adding(make_flow):
    flow = make_flow(controllers={"192.0.2.5"})
    info = types.SimpleNamespace(
        ip="192.0.2.5", hostname="irrigationcaddy", macaddress="0004a3000001")

    async def go():
        form = await flow.async_step_dhcp(info)
        assert form["step_id"] == "confirm"
        assert flow.context["title_placeholders"] == {"host": "192.0.2.5"}
        created = await flow.async_step_confirm({})
        assert created["data"] == {"host": "192.0.2.5", "port": 80, "mac": MAC}
    asyncio.run(go())


def test_dhcp_ignores_another_device(make_flow):
    info = types.SimpleNamespace(ip="192.0.2.9", hostname="irrigationcaddy-x", macaddress="0004a3000009")

    async def go():
        assert (await make_flow().async_step_dhcp(info))["reason"] == "cannot_connect"
    asyncio.run(go())


def test_a_new_address_forgets_the_mac(make_flow):
    entry = configured("192.0.2.5", MAC)
    entry.title = "Back garden"
    flow = make_flow(entry, controllers={"192.0.2.6"})
    flow.context = {"entry_id": entry.entry_id}
    flow.hass.config_entries.async_get_entry = lambda entry_id: entry
    flow.hass.config_entries.async_update_entry = lambda e, **kw: e.__dict__.update(kw)
    flow.hass.config_entries.async_schedule_reload = lambda entry_id: None

    async def go():
        await flow.async_step_reconfigure({"host": "192.0.2.6", "port": 80})
        assert entry.data == {"host": "192.0.2.6", "port": 80}
    asyncio.run(go())


def test_every_step_and_choice_has_a_string(flow_module):
    for name in ("strings.json", "translations/en.json"):
        text = json.loads((ROOT / "custom_components" / "irrigation_caddy" / name).read_text(encoding="utf-8"))
        assert {"pick", "manual", "confirm", "reconfigure"} <= text["config"]["step"].keys()
        assert flow_module.MANUAL in text["selector"]["controller"]["options"]


def test_a_configured_name_is_resolved(flow_module):
    assert "127.0.0.1" in asyncio.run(flow_module._async_addresses("localhost"))
    assert asyncio.run(flow_module._async_addresses("nowhere.invalid")) == {"nowhere.invalid"}
