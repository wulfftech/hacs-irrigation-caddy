"""The websocket API behind the schedule card, and who may save through it or set_program."""
import asyncio
import importlib
import types

import pytest

from test_control_safety import Controls, make  # noqa: F401  (make is a fixture)
from test_targeting import Entry, Hass, init  # noqa: F401  (init is a fixture)


@pytest.fixture(scope="module")
def ws():
    return importlib.import_module("irrigation_caddy.ws_api")


class Connection:
    def __init__(self, admin=True):
        self.user = types.SimpleNamespace(is_admin=admin)
        self.results = []

    def send_result(self, msg_id, result):
        self.results.append(result)


async def ask(ws_call, hass, admin=True, **msg):
    connection = Connection(admin)
    msg.setdefault("dry_run", False)
    await ws_call(hass, connection, {"id": 1, "program": 2, **msg})
    (result,) = connection.results
    return result


def loaded(c, **options):
    hass = Hass(Entry("a", **options))
    hass.data["irrigation_caddy"] = {"a": c}
    return hass


def test_read_then_save(make, ws):
    async def go():
        ctl = Controls()
        async with make(ctl) as c:
            hass = loaded(c)
            got = await ask(ws.ws_get, hass)
            assert got["ok"] and got["entry_id"] == "a" and got["can_edit"] and not got["running"]
            assert got["limits"]["max_zone_minutes"] == 40
            assert [z["shown"] for z in got["zones"]] == [True] * 9
            new = {**got["schedule"], "durations": [9] + got["schedule"]["durations"][1:]}
            saved = await ask(ws.ws_set, hass, schedule=new, expected=got["schedule"])
            assert saved["ok"] and saved["state"] == "confirmed" and ctl.programs[2]["durs"][0] == 9
            stale = {**new, "durations": [8] + new["durations"][1:]}
            conflict = await ask(ws.ws_set, hass, schedule=stale, expected=got["schedule"])
            assert conflict["error"] == "conflict" and conflict["live"] == new
    asyncio.run(go())


def test_failures_are_results(make, ws):
    async def go():
        ctl = Controls()
        async with make(ctl) as c:
            hass = loaded(c)
            assert (await ask(ws.ws_get, hass, entry_id="gone"))["ok"] is False
            ctl.fail.add("/status.json")
            saved = await ask(ws.ws_set, hass, schedule=(await ask(ws.ws_get, hass))["schedule"])
            assert saved["ok"] is False and saved["error"] == "unreachable"
    asyncio.run(go())


def test_admin_only_blocks_a_user_from_both_write_paths(make, ws, init):
    async def go():
        ctl = Controls()
        error = importlib.import_module("homeassistant.exceptions").HomeAssistantError
        async with make(ctl) as c:
            hass = loaded(c, admin_only_edit=True)

            async def get_user(user_id):
                return types.SimpleNamespace(is_admin=user_id == "boss")

            hass.auth = types.SimpleNamespace(async_get_user=get_user)
            await init.async_setup(hass, {})
            got = await ask(ws.ws_get, hass, admin=False)
            assert got["ok"] and got["can_edit"] is False
            refused = await ask(ws.ws_set, hass, admin=False, schedule=got["schedule"])
            assert refused["error"] == "forbidden"
            handler, schema = hass.handlers["set_program"]

            def call(user_id):
                return types.SimpleNamespace(
                    data=schema({"program": 2, "zone_durations": {1: 7}}),
                    context=types.SimpleNamespace(user_id=user_id))

            with pytest.raises(error, match="administrators"):
                await handler(call("guest"))
            assert not ctl.posts
            await handler(call("boss"))
            assert ctl.programs[2]["durs"][0] == 7
    asyncio.run(go())
