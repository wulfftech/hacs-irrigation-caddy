"""Adding a controller and moving one to a new address."""
import asyncio
import contextlib
import importlib
import types

import pytest
from aiohttp import web

from test_control_safety import Controls, serve


@pytest.fixture(scope="module")
def flow_module():
    return importlib.import_module("irrigation_caddy.config_flow")


@contextlib.asynccontextmanager
async def web_server(**response):
    async def answer(request):
        return web.Response(**response)

    app = web.Application()
    app.router.add_get("/status.json", answer)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    try:
        yield runner.addresses[0][1]
    finally:
        await runner.cleanup()


@pytest.mark.parametrize("response", [
    {"text": "<html>router login</html>", "content_type": "text/html"},
    {"text": "[1, 2]", "content_type": "application/json"},
    {"text": '{"ok": true}', "content_type": "application/json"},
    {"status": 500},
])
def test_another_web_server_is_not_a_controller(flow_module, response):
    async def go():
        async with web_server(**response) as port:
            assert not await flow_module._async_test_connection("127.0.0.1", port)
    asyncio.run(go())


def test_the_controller_is_accepted_and_added(flow_module):
    async def go():
        async with serve(Controls()) as port:
            flow = flow_module.IrrigationCaddyConfigFlow()
            result = await flow.async_step_manual({"host": " 127.0.0.1 ", "port": port})
            assert result["type"] == "create_entry"
            assert result["data"] == {"host": "127.0.0.1", "port": port}
    asyncio.run(go())


def entry(entry_id, host, title=None):
    return types.SimpleNamespace(
        entry_id=entry_id, unique_id=f"{host}:80", data={"host": host, "port": 80},
        title=title or f"Irrigation Caddy ({host})")


def reconfigure_flow(flow_module, *entries):
    reloaded = []
    flow = flow_module.IrrigationCaddyConfigFlow()
    flow.context = {"source": "reconfigure", "entry_id": entries[0].entry_id}
    flow.hass = types.SimpleNamespace(config_entries=types.SimpleNamespace(
        async_entries=lambda domain: list(entries),
        async_get_entry=lambda entry_id: next(e for e in entries if e.entry_id == entry_id),
        async_update_entry=lambda e, **kw: e.__dict__.update(kw),
        async_schedule_reload=reloaded.append,
    ))
    return flow, reloaded


def test_reconfigure_starts_from_the_current_address(flow_module):
    async def go():
        flow, _ = reconfigure_flow(flow_module, entry("a", "10.0.0.5"))
        result = await flow.async_step_reconfigure()
        assert result["step_id"] == "reconfigure"
        assert result["data_schema"]({}) == {"host": "10.0.0.5", "port": 80}
    asyncio.run(go())


@pytest.mark.parametrize("title,expected", [
    (None, "Irrigation Caddy (127.0.0.1)"),
    ("Back garden", "Back garden"),
])
def test_reconfigure_moves_the_entry(flow_module, title, expected):
    async def go():
        moved = entry("a", "10.0.0.5", title)
        flow, reloaded = reconfigure_flow(flow_module, moved)
        async with serve(Controls()) as port:
            result = await flow.async_step_reconfigure({"host": "127.0.0.1", "port": port})
        assert result == {"type": "abort", "reason": "reconfigure_successful"}
        assert moved.data == {"host": "127.0.0.1", "port": port}
        assert moved.unique_id == f"127.0.0.1:{port}" and moved.title == expected
        assert reloaded == ["a"]
    asyncio.run(go())


def test_reconfigure_refuses_a_bad_or_taken_address(flow_module):
    async def go():
        mine = entry("a", "10.0.0.5")
        flow, reloaded = reconfigure_flow(flow_module, mine, entry("b", "10.0.0.6"))
        taken = await flow.async_step_reconfigure({"host": "10.0.0.6", "port": 80})
        assert taken["reason"] == "already_configured"
        async with web_server(text="hello") as port:
            result = await flow.async_step_reconfigure({"host": "127.0.0.1", "port": port})
        assert result["errors"] == {"base": "cannot_connect"}
        assert mine.data == {"host": "10.0.0.5", "port": 80} and not reloaded
    asyncio.run(go())
