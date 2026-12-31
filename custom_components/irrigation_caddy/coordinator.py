"""DataUpdateCoordinator for Irrigation Caddy."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from collections import Counter, deque
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone

import aiohttp

from homeassistant.core import HomeAssistant
from homeassistant.helpers.event import async_call_later, async_track_point_in_utc_time
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from . import raindelay
from . import schedule as sched
from .const import (
    COMMAND_SETTLE_SECONDS,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    ENDPOINT_PROGRAM_DATA,
    ENDPOINT_SETTINGS,
    ENDPOINT_STATUS,
    ENDPOINT_ZONE_NAMES,
    ENDPOINT_RUN_PROGRAM,
    ENDPOINT_SAVE_PROGRAM,
    ENDPOINT_RUN_SPRINKLERS,
    ENDPOINT_STOP_SPRINKLERS,
    ENDPOINT_PROGRAM_VARS,
    MAX_PROGRAMS,
    MAX_ZONES,
    RUN_NOW_PROGRAM,
)

_LOGGER = logging.getLogger(__name__)

_PROG_NUMBER_RE = re.compile(r"progNumber\s*:\s*'([^']*)'")
_EVERY_N_DAYS_RE = re.compile(r"everyNDays\s*:\s*(\d+)")
_EVEN_ODD_RE = re.compile(r"evenOdd\s*:\s*(\d+)")

# How long the per-program day filters (everyNDays / evenOdd) are trusted before
# the poll re-reads them. They only change when someone edits a program, and each
# read is a request to a slow single-threaded device.
FILTER_REFRESH_SECONDS = 600
# If a program's page can't be read, wait this long before the poll tries again.
FILTER_RETRY_SECONDS = 120
# Pause between the POST and reading it back, then between read-back retries:
# the controller writes flash and can lag.
WRITE_SETTLE_SECONDS = 1.0
READBACK_ATTEMPTS = 3
READBACK_RETRY_SECONDS = 1.5
# Switching the system on or off gets a longer wait: status.json can lag.
SYSTEM_ATTEMPTS = 7
SYSTEM_RETRY_SECONDS = 2.0
# Stop Watering: tries to see the controller idle, and the longest it keeps at it.
# It takes two idle readings in a row, because status.json reads idle for up to a
# second between the zones of a run.
END_RUN_ATTEMPTS = 2 * MAX_ZONES + 2
END_RUN_SECONDS = 45.0
# For this long after commanding the system, trust the command over status.json.
SYSTEM_COMMAND_TRUST_SECONDS = 10
_ZDUR_RE = re.compile(r"zDur\s*:\s*\[(.*?)\]", re.S)
_DUR_ITEM_RE = re.compile(r"\{\s*hr\s*:\s*(\d+)\s*,\s*min\s*:\s*(\d+)\s*\}")

# js/indexVarsDyn.js labels the Run Now pseudo-program with this string rather
# than a number (js/program.js branches on it to hide the schedule fields).
RUN_NOW_LABEL = "Run Now"

ALL_ZONES = frozenset(range(1, MAX_ZONES + 1))

# A Run Now with nothing to water. It ends a manual run (Run Now or a Run Program
# button), also one that stop=off has hidden, so nothing comes back when the
# system is switched on. It does nothing to a run the controller's schedule
# started: that follows the clock. Verified on 2.0.197.
EMPTY_RUN = {
    "doProgram": "1",
    "pgmNum": str(RUN_NOW_PROGRAM),
    "runNow": "1",
    **{f"z{zone}dur{unit}": "0" for zone in range(1, MAX_ZONES + 1) for unit in ("Hr", "Min")},
}

# Why a run or a switch-on that was still waiting for its turn was not sent.
SUPERSEDED = "Not sent because watering was being stopped"


def describe_failure(err: Exception) -> str:
    """An exception as text for a person. Timeouts carry no message of their own."""
    return str(err) or "the controller did not answer"


class RunNotEnded(UpdateFailed):
    """The system is off, but a manual run may come back when it is switched on."""

    def __init__(self) -> None:
        super().__init__(
            "The system is off, but a manual run was not ended. "
            "Press Stop Watering before switching on."
        )


class _RequestGate:
    """One request at the controller at a time; a stop goes to the front of the queue."""

    def __init__(self) -> None:
        self._busy = False
        self._queues: tuple[deque, deque] = (deque(), deque())  # stops, everything else

    @contextlib.asynccontextmanager
    async def hold(self, urgent: bool = False):
        await self._acquire(urgent)
        try:
            yield
        finally:
            self._release()

    async def _acquire(self, urgent: bool) -> None:
        if not self._busy:
            self._busy = True
            return
        queue = self._queues[0 if urgent else 1]
        turn = asyncio.get_running_loop().create_future()
        queue.append(turn)
        try:
            await turn
        except asyncio.CancelledError:
            if not turn.cancelled():
                self._release()  # cancelled just as the turn was handed over
            elif turn in queue:
                queue.remove(turn)
            raise

    def _release(self) -> None:
        for queue in self._queues:
            while queue:
                turn = queue.popleft()
                if not turn.done():
                    turn.set_result(None)  # stays busy, now held by this waiter
                    return
        self._busy = False


def _parse_zone_durations(text: str) -> list[dict]:
    """Extract the zDur array from an indexVarsDyn.js response.

    The file is a hand-generated JS object literal; zDur looks like:
        zDur : [{hr:0, min:5},{hr:0, min:0}, ...]
    Zone 1 first. Returns [] if the block can't be found.
    """
    match = _ZDUR_RE.search(text)
    if not match:
        return []
    return [
        {"hr": int(hours), "min": int(minutes)}
        for hours, minutes in _DUR_ITEM_RE.findall(match.group(1))
    ]


@dataclass
class ApplyResult:
    """Outcome of async_apply_schedule."""

    schedule: "sched.Schedule"   # what the program now holds (or would hold, for a dry run)
    previous: "sched.Schedule"
    state: str                   # confirmed | saved_unconfirmed | unchanged | dry_run
    changes: list[str]


@dataclass
class IrrigationCaddyData:
    """Parsed state from the Irrigation Caddy.

    Field names match the actual JSON keys returned by the device firmware
    ICEthS1-2.0.x (verified against a live device via JS source inspection).
    """

    # status.json
    zone_number: int = 0          # active zone (0 = none, 1–9)
    prog_number: int = 0          # active program (0 = none, 1–3)
    allow_run: bool = True        # controller globally enabled (system ON/OFF)
    running: bool = False         # actively watering right now
    use_sensor1: bool = False     # rain sensor enabled
    is_raining: bool = False      # raw rain sensor state (only meaningful if use_sensor1)
    zone_sec_left: int = 0        # seconds remaining for current zone
    prog_sec_left: int = 0        # seconds remaining in whole program run
    max_zones: int = MAX_ZONES

    # zoneNames.json — bare array
    zone_names: list[str] = field(default_factory=lambda: [f"Zone {i+1}" for i in range(MAX_ZONES)])

    # programData.json — bare array
    programs: list[dict] = field(default_factory=list)

    # Run Now (pgmNum=4) stored zone durations, parsed from
    # js/indexVarsDyn.js?program=4. The firmware persists the last manual run's
    # per-zone config there; a bare list of {hr, min} dicts, zone 1 first.
    # Empty if it couldn't be read.
    run_now_durations: list[dict] = field(default_factory=list)

    # settingsVars.json
    firmware_version: str = ""
    max_zone_run_time: int = 40   # minutes — enforced by firmware
    timezone_hours: float = 8.0   # controller clock offset from UTC (settingsVars ``timezone``)
    is_dst: bool = False          # settingsVars ``isDST``

    # indexVarsDyn.js?program=N — {program: (everyNDays, evenOdd)}. Cached; see
    # FILTER_REFRESH_SECONDS.
    day_filters: dict[int, tuple[int, int]] = field(default_factory=dict)

    # The active rain delay, if any (see raindelay.py).
    rain_delay: "raindelay.RainDelay | None" = None

    # zoneNames.json has been read at least once.
    names_read: bool = False

    @property
    def zones_known(self) -> bool:
        """Enough has been read to tell which zones are wired up."""
        return self.names_read and bool(self.programs)

    def controller_tz(self) -> timezone:
        """The controller's local time as a fixed offset (its own clock rules)."""
        return timezone(timedelta(hours=self.timezone_hours + (1 if self.is_dst else 0)))

    def schedule(self, program: int) -> "sched.Schedule | None":
        """Parsed schedule for program 1..3, or None if it isn't known."""
        if not 1 <= program <= len(self.programs) or not isinstance(self.programs[program - 1], dict):
            return None
        every_n, even_odd = self.day_filters.get(program, (0, sched.EVEN_ODD_OFF))
        return sched.from_device(self.programs[program - 1], every_n, even_odd)


class IrrigationCaddyCoordinator(DataUpdateCoordinator[IrrigationCaddyData]):
    """Coordinator that polls the Irrigation Caddy controller."""

    def __init__(self, hass: HomeAssistant, host: str, port: int) -> None:
        self.host = host
        self.port = port
        self._base_url = f"http://{host}:{port}"
        self._session: aiohttp.ClientSession | None = None
        # Zones that have entities in this HA instance. Resolved from the
        # config entry during setup; kept here so the platforms and the options
        # update listener agree on which set the current entities were built
        # from. Defaults to every zone until setup narrows it.
        self.enabled_zones: list[int] = list(range(1, MAX_ZONES + 1))
        # The controller device's registry id, set during setup: the parent of
        # the Run Now and Programs devices.
        self.system_device_id: str | None = None
        # One lock for every multi-request operation on schedules or the system,
        # including the poll: the controller is single-threaded and its web UI
        # keeps server-side "selected program" state, so interleaving is unsafe.
        self._lock = asyncio.Lock()
        # And one for each single request. Runs and stops take only this one, so
        # they never overlap another request, and a stop waits for at most the
        # request already in flight, not for a whole poll or save.
        self._gate = _RequestGate()
        # Command bookkeeping. The counts let a command that is still waiting
        # tell that a later one has overtaken it.
        self._runs = 0       # run commands asked for
        self._runs_sent = 0  # and those that reached their turn and were sent
        self._run_accepted = 0  # which of those the controller last answered OK
        self._runs_in_flight = 0
        self._run_sent_at: float | None = None
        self._stops: Counter = Counter()  # by zone; None stops every zone
        self._system_ons = 0
        self._system_offs = 0
        self._offs_pending = 0
        # Zones the last run command may have started, until a stop is confirmed.
        self._commanded_zones: frozenset[int] = frozenset()
        self._filters: dict[int, tuple[int, int]] = {}
        self._filters_read_at: float = 0.0
        self._filters_attempt_at: float | None = None
        # Rain delay, and where it is saved: anything with async_load/async_save
        # (a Home Assistant Store). Set up by async_setup_entry before first use.
        self.rain_delay: raindelay.RainDelay | None = None
        self.delay_store = None
        # Called with True when a delay ended but the controller can't be switched
        # back on, and with False once that is over. Set by async_setup_entry.
        self.restore_alert = None
        self._alerting = False
        self._unsub_expiry = None
        self._last_command: tuple[float, bool] | None = None  # (monotonic, switched on)

        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=DEFAULT_SCAN_INTERVAL),
        )

    def _url(self, endpoint: str) -> str:
        return f"{self._base_url}{endpoint}?rand={int(time.time())}"

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10))
        return self._session

    async def _get(self, endpoint: str, urgent: bool = False):
        session = await self._get_session()
        async with self._gate.hold(urgent):
            async with session.get(self._url(endpoint)) as resp:
                resp.raise_for_status()
                return await resp.json(content_type=None)

    async def _get_program_vars(self, program: int) -> str:
        """Fetch js/indexVarsDyn.js for one program and return the raw JS text.

        The ?program= parameter is mandatory. Without it the device serves
        whichever program it happens to have selected (verified live: a bare
        request returns program 1, or whatever a previous ?program= request or
        program.htm POST last selected), so an unparameterised read silently
        attributes one program's data to another. program=RUN_NOW_PROGRAM
        returns the Run Now pseudo-program, labelled progNumber:'Run Now'.
        """
        session = await self._get_session()
        url = (
            f"{self._base_url}{ENDPOINT_PROGRAM_VARS}"
            f"?program={program}&rand={int(time.time())}"
        )
        async with self._gate.hold():
            async with session.get(url) as resp:
                resp.raise_for_status()
                return await resp.text()

    async def _post(
        self, endpoint: str, data: dict, urgent: bool = False, superseded=None, sending=None
    ) -> None:
        """POST a form. Once it is this request's turn, ``superseded`` is asked whether
        to drop it, and ``sending`` is told that it goes."""
        session = await self._get_session()
        async with self._gate.hold(urgent):
            if superseded is not None and superseded():
                raise UpdateFailed(SUPERSEDED)
            if sending is not None:
                sending()
            async with session.post(
                f"{self._base_url}{endpoint}",
                data=data,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            ) as resp:
                resp.raise_for_status()

    async def _guarded(self, coro):
        """Await a request, returning the exception instead of raising it."""
        try:
            return await coro
        except Exception as err:  # noqa: BLE001 — each caller decides what a failure means
            return err

    async def _async_update_data(self) -> IrrigationCaddyData:
        try:
            # Sequential, under the lock: five parallel requests at a
            # single-threaded device are the likeliest cause of its busy errors,
            # and a schedule save must never interleave with a poll.
            async with self._lock:
                status = await self._guarded(self._get(ENDPOINT_STATUS))
                if isinstance(status, Exception):
                    # Fail fast: with the controller hung, four more 10 s timeouts
                    # would hold the lock (and every save behind it) for nothing.
                    if self.rain_delay is not None and raindelay.restore_overdue(
                        self.rain_delay, self._now(), False
                    ):
                        self._alert(True)
                    raise UpdateFailed(f"Error fetching status: {status}") from status
                if self.rain_delay is not None and isinstance(status, dict):
                    # Same lock as the status read, so the reading cannot be stale.
                    status["allowRun"] = await self._tick_rain_delay(
                        bool(status.get("allowRun", True))
                    )
                zone_names_raw = await self._guarded(self._get(ENDPOINT_ZONE_NAMES))
                programs_raw = await self._guarded(self._get(ENDPOINT_PROGRAM_DATA))
                settings_raw = await self._guarded(self._get(ENDPOINT_SETTINGS))
                run_now_raw = await self._guarded(self._get_program_vars(RUN_NOW_PROGRAM))
                if isinstance(programs_raw, list) and self._filters_stale():
                    await self._refresh_filters()

            if isinstance(status, Exception):
                raise UpdateFailed(f"Error fetching status: {status}") from status

            data = IrrigationCaddyData()
            # A secondary read that fails keeps what was last read, so a default
            # is never presented as the controller's setting.
            last = self.data
            if last is not None:
                data.zone_names = list(last.zone_names)
                data.names_read = last.names_read
                data.programs = list(last.programs)
                data.firmware_version = last.firmware_version
                data.max_zone_run_time = last.max_zone_run_time
                data.timezone_hours = last.timezone_hours
                data.is_dst = last.is_dst

            if isinstance(status, dict):
                data.zone_number = int(status.get("zoneNumber", 0))
                data.prog_number = int(status.get("progNumber", 0))
                data.allow_run = bool(status.get("allowRun", True))
                data.running = bool(status.get("running", False))
                data.use_sensor1 = bool(status.get("useSensor1", False))
                data.is_raining = bool(status.get("isRaining", False))
                data.zone_sec_left = int(status.get("zoneSecLeft", 0))
                data.prog_sec_left = int(status.get("progSecLeft", 0))
                data.max_zones = int(status.get("maxZones", MAX_ZONES))

            # zoneNames.json returns a bare JSON array
            if not isinstance(zone_names_raw, Exception) and isinstance(zone_names_raw, list):
                data.names_read = True
                for i, name in enumerate(zone_names_raw[:MAX_ZONES]):
                    data.zone_names[i] = name if name else f"Zone {i+1}"

            # programData.json returns a bare JSON array
            if not isinstance(programs_raw, Exception) and isinstance(programs_raw, list):
                data.programs = programs_raw
                # Firmware quirk (verified live): start slot 0 has no checkbox
                # in the web UI and is ALWAYS armed (a slot 0 at 00:00 is a
                # midnight run), yet programData.json reports isOn=false for it.
                # The other slots' isOn flags are accurate. Normalise it here.
                for prog in data.programs:
                    if not isinstance(prog, dict):
                        continue
                    times = prog.get("startTimes")
                    if isinstance(times, list) and times and isinstance(times[0], dict):
                        first = times[0]
                        first["isOn"] = True

            # settingsVars.json — firmware version and max run time per zone
            if not isinstance(settings_raw, Exception) and isinstance(settings_raw, dict):
                data.firmware_version = settings_raw.get("icVersion", data.firmware_version)
                data.max_zone_run_time = int(settings_raw.get("maxZRunTime", data.max_zone_run_time))
                try:
                    data.timezone_hours = float(settings_raw.get("timezone", data.timezone_hours))
                    data.is_dst = bool(int(settings_raw.get("isDST", data.is_dst)))
                except (TypeError, ValueError):
                    pass

            # js/indexVarsDyn.js?program=4 — the stored Run Now zone durations.
            # Plain JS object text; parse the zDur array out of it. Optional:
            # failure just leaves run_now_durations empty. Confirm the device
            # really served the Run Now page before trusting zDur, so a
            # firmware that ignores ?program= can't pass off a saved program's
            # durations as the manual-run config.
            if not isinstance(run_now_raw, Exception) and isinstance(run_now_raw, str):
                label = _PROG_NUMBER_RE.search(run_now_raw)
                if label and label.group(1) == RUN_NOW_LABEL:
                    data.run_now_durations = _parse_zone_durations(run_now_raw)
                else:
                    _LOGGER.debug(
                        "Ignoring zDur from %s?program=%d: expected progNumber %r, got %r",
                        ENDPOINT_PROGRAM_VARS,
                        RUN_NOW_PROGRAM,
                        RUN_NOW_LABEL,
                        label.group(1) if label else None,
                    )

            data.day_filters = dict(self._filters)
            data.rain_delay = self.rain_delay
            return data

        except UpdateFailed:
            raise
        except aiohttp.ClientError as err:
            raise UpdateFailed(f"Cannot connect to Irrigation Caddy at {self.host}:{self.port}: {err}") from err
        except Exception as err:
            raise UpdateFailed(f"Unexpected error: {err}") from err

    # --- Control methods ---
    #
    # All payloads below were verified against live firmware ICEthS1-2.0.197
    # by capturing the POSTs made by the device's own web UI (js/program.js,
    # js/status.js) and round-trip testing against the device.

    async def _refresh_now(self) -> None:
        """Bypass the coordinator throttle so entities reflect the command.

        The controller does not update status.json synchronously — a run POST
        can still read back running=false for a couple of seconds. Refresh
        immediately for the fast cases, then again once it has settled, rather
        than leaving entities showing stale state until the next 30s poll.
        """
        await self.async_refresh()
        if self.hass is None:  # standalone dev harness, no event loop helpers
            return

        async def _settle(_now) -> None:
            await self.async_refresh()

        async_call_later(self.hass, COMMAND_SETTLE_SECONDS, _settle)

    async def async_run_program(self, program: int) -> None:
        """Trigger an immediate run of a saved program (1–3).

        Verified payload from the web UI's Run Now button (js/program.js).
        The device reports this run as progNumber=4 in status.json.
        """
        # Which zones the program waters is only known from a fresh read, so every
        # zone counts as commanded unless that read succeeds.
        run = await self._send_run(ENDPOINT_RUN_PROGRAM, {
            "pgmNum": str(program),
            "doProgram": "1",
            "runNow": "true",
            "time": str(int(time.time() * 1000)),
        }, ALL_ZONES)
        zones = await self._program_zones(program)
        if run == self._runs and self._commanded_zones:  # not overtaken or stopped meanwhile
            self._commanded_zones = zones

    async def _program_zones(self, program: int) -> frozenset:
        """The zones a program waters, read now; every zone if that can't be told."""
        try:
            programs = await self._get(ENDPOINT_PROGRAM_DATA)
            minutes = sched.from_device(programs[program - 1]).durations
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Could not read the zones of program %s: %s", program, err)
            return ALL_ZONES
        return frozenset(zone for zone, m in enumerate(minutes, 1) if m) or ALL_ZONES

    async def async_run_zone(self, zone: int, duration_minutes: int) -> None:
        """Run a single zone via the Run Now mechanism (pgmNum=4).

        Sets the target zone's duration and zeroes all others, matching
        exactly what the web UI does for a Run Now submission.
        """
        max_run = self.data.max_zone_run_time if self.data else 40
        duration_minutes = min(duration_minutes, max_run)

        payload: dict[str, str] = {
            "doProgram": "1",
            "pgmNum": str(RUN_NOW_PROGRAM),
            "runNow": "1",
        }
        for z in range(1, MAX_ZONES + 1):
            payload[f"z{z}durHr"] = "0"
            payload[f"z{z}durMin"] = str(duration_minutes) if z == zone else "0"

        await self._send_run(ENDPOINT_SAVE_PROGRAM, payload, frozenset({zone}))

    async def async_run_now_repeat(self) -> None:
        """Re-run the stored Run Now (pgmNum=4) configuration.

        The firmware persists the last manual run's per-zone durations; this
        re-submits them unchanged with runNow=1, i.e. "repeat last manual
        watering". Raises UpdateFailed if no durations are known yet.
        """
        durations = (
            list(self.data.run_now_durations)
            if self.data and self.data.run_now_durations else []
        )
        if not any(d.get("hr", 0) or d.get("min", 0) for d in durations[:MAX_ZONES]):
            raise UpdateFailed(
                "No Run Now configuration stored on the device to repeat — "
                "run a zone or program first"
            )

        payload: dict[str, str] = {
            "doProgram": "1",
            "pgmNum": str(RUN_NOW_PROGRAM),
            "runNow": "1",
        }
        for z in range(1, MAX_ZONES + 1):
            dur = durations[z - 1] if z <= len(durations) else {}
            payload[f"z{z}durHr"] = str(int(dur.get("hr", 0)))
            payload[f"z{z}durMin"] = str(int(dur.get("min", 0)))

        zones = frozenset(
            z for z, d in enumerate(durations[:MAX_ZONES], 1) if d.get("hr", 0) or d.get("min", 0)
        )
        await self._send_run(ENDPOINT_SAVE_PROGRAM, payload, zones)

    async def _send_run(self, endpoint: str, payload: dict, zones: frozenset) -> int:
        """POST a run command. It is dropped if a stop is asked for while it waits.

        Returns its number, to compare with self._runs.
        """
        self._runs += 1
        run = self._runs
        # Counted as commanded before the POST: one whose reply is lost may still
        # have started.
        self._commanded_zones |= zones
        stops = [(zone, self._stops[zone]) for zone in (None, *zones)]
        number = 0  # its place among the runs sent, once it is

        def sending() -> None:
            nonlocal number
            self._runs_sent += 1
            number = self._runs_sent
            self._runs_in_flight += 1

        try:
            await self._post(
                endpoint,
                payload,
                superseded=lambda: self._offs_pending > 0
                or any(self._stops[zone] != n for zone, n in stops),
                sending=sending,
            )
            self._run_accepted = number
            if run == self._runs:
                self._commanded_zones = zones
        finally:
            if number:
                self._runs_in_flight -= 1
                self._run_sent_at = time.monotonic()
            await self._refresh_now()
        return run

    async def async_stop_zone(self) -> None:
        """Stop watering: end the whole run, leaving the system enabled."""
        self._stops[None] += 1
        sent = self._runs_sent
        try:
            await self._end_run(sent)
            if not self._overtaken(sent):
                self._commanded_zones = frozenset()
        finally:
            await self._refresh_now()

    async def async_stop_zone_switch(self, zone: int) -> None:
        """A zone switch was turned off: stop that zone; the rest of its run carries on.

        No stop is sent when a status read shows a different zone watering, because
        the controller's stop applies to whatever is watering. A reading of "idle"
        proves nothing, because status.json lags a run, and the polled data is never
        used: it is up to 30 s old. A run of this zone alone that was only just sent
        is stopped without reading.
        """
        self._stops[zone] += 1
        sent = self._runs_sent
        if not (self._status_lag() and self._commanded_zones == {zone}):
            elsewhere = await self._another_zone_watering(zone)
            if elsewhere or self._overtaken(sent):
                # Leave that run alone.
                await self._refresh_now()
                return
        try:
            try:
                await self._post(
                    ENDPOINT_STOP_SPRINKLERS, {"stop": "active"}, urgent=True,
                    superseded=lambda: self._overtaken(sent),
                )
            except UpdateFailed:
                if self._overtaken(sent):
                    return  # a newer run went out first: it is left alone
                raise
            await self._confirm_stopped(
                lambda status: not status.get("running", True)
                or int(status.get("zoneNumber", zone)) != zone,
                lambda: self._overtaken(sent),  # a newer run may be the one now watering
                "watering stopped",
            )
            if not self._overtaken(sent):
                self._commanded_zones -= {zone}
        finally:
            await self._refresh_now()

    def _overtaken(self, sent: int) -> bool:
        """A run sent after the first ``sent`` of them has been accepted."""
        return self._run_accepted > sent

    async def _another_zone_watering(self, zone: int) -> bool:
        """A status read, believable about ``zone``, shows a different zone watering."""
        while True:
            # Only a run that includes this zone is worth waiting to see.
            if zone in self._commanded_zones and (lag := self._status_lag()):
                await asyncio.sleep(lag)
            try:
                status = await self._get(ENDPOINT_STATUS, urgent=True)
                elsewhere = bool(status["running"]) and int(status["zoneNumber"]) not in (0, zone)
            except Exception as err:  # noqa: BLE001 — unknown, so stop
                _LOGGER.debug("Could not read status before stopping zone %s: %s", zone, err)
                return False
            # A run sent while the read waited its turn would not show in it.
            if not (zone in self._commanded_zones and self._status_lag()):
                return elsewhere

    def _status_lag(self) -> float:
        """Seconds until status.json can be believed about the last run sent."""
        if self._runs_in_flight:
            return COMMAND_SETTLE_SECONDS
        if self._run_sent_at is None:
            return 0.0
        return max(0.0, self._run_sent_at + COMMAND_SETTLE_SECONDS - time.monotonic())

    async def _clear_manual_run(self) -> bool:
        """End a manual run, running or hidden by System OFF. False if that wasn't sent."""
        try:
            await self._post(ENDPOINT_SAVE_PROGRAM, EMPTY_RUN, urgent=True)
        except Exception as err:  # noqa: BLE001 — each caller decides what a failure means
            _LOGGER.warning("Could not end the manual run: %s", describe_failure(err))
            return False
        return True

    async def _end_run(self, sent: int) -> None:
        """Stop everything that is watering, with the system left on.

        The empty Run Now ends a manual run at once. A run the schedule started
        ignores it, so its zones are skipped one at a time, also when status.json
        can't be read. Gives up quietly once a newer run has been accepted (``sent``
        is the number of runs sent when this was asked for), and raises
        UpdateFailed if the controller isn't seen to be idle.
        """
        cleared = await self._clear_manual_run()
        deadline = time.monotonic() + END_RUN_SECONDS
        # The second idle reading must be newer than any lag in status.json, also
        # for a run HA did not send, such as one the schedule has just started.
        wait = max(
            WRITE_SETTLE_SECONDS,
            COMMAND_SETTLE_SECONDS - SYSTEM_RETRY_SECONDS,
            self._status_lag(),
        )
        idle = 0
        for _ in range(END_RUN_ATTEMPTS):
            await asyncio.sleep(wait)
            wait = SYSTEM_RETRY_SECONDS
            if self._overtaken(sent):
                return
            try:
                status = await self._get(ENDPOINT_STATUS, urgent=True)
                running = bool(status["running"])
            except Exception as err:  # noqa: BLE001 — stop anyway
                _LOGGER.debug("Could not read status while ending a run: %s", err)
                status, running = {}, True
            if running:
                idle = 0
                try:
                    await self._post(
                        ENDPOINT_STOP_SPRINKLERS, {"stop": "active"}, urgent=True,
                        superseded=lambda: self._overtaken(sent),
                    )
                except Exception as err:  # noqa: BLE001 — retried
                    _LOGGER.debug("Could not skip a zone: %s", err)
            else:
                idle += 1
                if idle == 2:
                    # Off, "idle" may be a manual run that is only hidden.
                    if not cleared and not status.get("allowRun", True):
                        raise RunNotEnded
                    return
            if time.monotonic() > deadline:
                break
        raise UpdateFailed("The controller has not confirmed watering stopped")

    async def _confirm_stopped(self, done, overtaken, what: str) -> None:
        """Read status until ``done`` accepts it; UpdateFailed if it never does."""
        # status.json lags a run: reading too soon would confirm a stop the
        # controller ignored.
        wait = max(WRITE_SETTLE_SECONDS, self._status_lag())
        for attempt in range(SYSTEM_ATTEMPTS):
            await asyncio.sleep(wait if attempt == 0 else SYSTEM_RETRY_SECONDS)
            if overtaken():
                return
            try:
                if done(await self._get(ENDPOINT_STATUS)):
                    return
            except Exception as err:  # noqa: BLE001 — retried
                _LOGGER.debug("Could not read status after a stop: %s", err)
        raise UpdateFailed(f"The controller has not confirmed {what}")

    async def async_stop_all(self) -> None:
        """Stop all activity AND disable the system (System OFF button).

        stop=off goes first, so nothing delays it. It only hides a run, which can
        come back when the system is switched on, so a manual run is then ended
        with an empty Run Now. A scheduled run can't be ended: it comes back if
        switched on before its scheduled end. Use async_stop_zone() to stop
        watering without disabling the system.
        """
        self._stops[None] += 1
        self._system_offs += 1
        sent, ons = self._runs_sent, self._system_ons
        cleared = False
        try:
            # Until this is recorded, a rain delay ending now must not switch back on.
            self._offs_pending += 1
            try:
                try:
                    await self._post(ENDPOINT_STOP_SPRINKLERS, {"stop": "off"}, urgent=True)
                finally:
                    cleared = await self._clear_manual_run()  # even if the OFF failed
                self._last_command = (time.monotonic(), False)
                async with self._lock:  # so a delay being set at the same moment sees this
                    if self.rain_delay is not None and self.rain_delay.switched_off:
                        # A person switched the controller off: it is theirs now, and
                        # the end of the delay must not switch it back on.
                        await self._store_delay(replace(self.rain_delay, switched_off=False))
            finally:
                self._offs_pending -= 1
            try:
                await self._confirm_stopped(
                    lambda status: not status.get("allowRun", True)
                    and not status.get("running", True),
                    lambda: self._system_ons != ons,
                    "it switched off",
                )
            except UpdateFailed:
                self._last_command = None
                raise
            if not self._overtaken(sent):
                self._commanded_zones = frozenset()
            if not cleared:
                raise RunNotEnded
        finally:
            await self._refresh_now()

    # --- Rain delay ---------------------------------------------------------------

    @staticmethod
    def _now() -> datetime:
        return datetime.now(timezone.utc)

    @property
    def rain_delay_active(self) -> bool:
        return self.rain_delay is not None and self.rain_delay.until > self._now()

    async def async_load_rain_delay(self) -> None:
        if self.delay_store is not None:
            self.rain_delay = raindelay.RainDelay.from_json(await self.delay_store.async_load())
            self._arm_expiry()

    def _disarm_expiry(self) -> None:
        if self._unsub_expiry is not None:
            self._unsub_expiry()
            self._unsub_expiry = None

    def _arm_expiry(self) -> None:
        """Poll right when the delay ends, even if nothing else is making us poll."""
        self._disarm_expiry()
        if self.hass is None or self.rain_delay is None or self.rain_delay.until <= self._now():
            return

        async def _ended(_now) -> None:
            self._unsub_expiry = None
            await self.async_refresh()

        self._unsub_expiry = async_track_point_in_utc_time(
            self.hass, _ended, self.rain_delay.until + timedelta(seconds=1)
        )

    def _alert(self, failing: bool) -> None:
        if failing != self._alerting and self.restore_alert is not None:
            self._alerting = failing
            self.restore_alert(failing)

    async def _store_delay(self, delay: "raindelay.RainDelay | None") -> None:
        self.rain_delay = delay
        if delay is None:
            self._alert(False)
        self._arm_expiry()
        if self.delay_store is not None:
            await self.delay_store.async_save(delay.to_json() if delay else {})

    async def _system_is_on(self) -> bool:
        status = await self._get(ENDPOINT_STATUS)
        return bool(status.get("allowRun", True))

    async def _command_system(self, on: bool, offs: int | None = None) -> None:
        """Switch the controller on or off (lock held) and wait until it says so.

        ``offs`` is the System OFF count when switching on was asked for: a later
        System OFF cancels it.
        """
        if offs is None:
            offs = self._system_offs

        def superseded() -> bool:
            return on and self._system_offs != offs

        if on:
            def sending() -> None:
                self._system_ons += 1  # overtakes a System OFF still being confirmed

            await self._post(
                ENDPOINT_RUN_SPRINKLERS, {"run": "run"}, superseded=superseded, sending=sending
            )
        else:
            self._stops[None] += 1  # a run still waiting for its turn is dropped
            try:
                await self._post(ENDPOINT_STOP_SPRINKLERS, {"stop": "off"}, urgent=True)
            finally:
                await self._clear_manual_run()  # even if the OFF failed
        for attempt in range(SYSTEM_ATTEMPTS):
            await asyncio.sleep(WRITE_SETTLE_SECONDS if attempt == 0 else SYSTEM_RETRY_SECONDS)
            if superseded():
                raise UpdateFailed(SUPERSEDED)
            try:
                if await self._system_is_on() == on:
                    self._last_command = (time.monotonic(), on)
                    return
            except Exception as err:  # noqa: BLE001 — retried
                _LOGGER.debug("Could not read status after switching the system: %s", err)
        raise UpdateFailed(f"The controller has not confirmed it switched {'on' if on else 'off'}")

    async def _restore_system(self, offs: int | None = None) -> None:
        """Switch back on after a rain delay (lock held), with no manual run waiting.

        The delay ended any manual run when it was set; this covers one it missed,
        and the system stays off if that still fails. A controller that is already
        on is left to water.
        """
        if offs is None:
            offs = self._system_offs
        try:
            on = await self._system_is_on()
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Could not read status before switching the system on: %s", err)
            on = False
        if not on and not await self._clear_manual_run():
            raise UpdateFailed("A manual run could not be ended, so the system was left off")
        await self._command_system(True, offs)

    async def async_switch_system_on(self) -> None:
        """Switch the controller on, confirm it and drop any rain delay.

        For when the integration is removed or disabled. No refresh afterwards:
        nothing is left to show it.
        """
        async with self._lock:
            await self._restore_system()
            if self.rain_delay is not None:
                await self._store_delay(None)

    async def async_set_rain_delay(self, until: datetime, reason: str = "") -> "raindelay.RainDelay":
        """Skip scheduled watering until ``until`` (tz-aware) by switching the controller off.

        An active delay is only ever extended. The intention is saved before the
        controller is touched: if the command fails half-way, the next polls put
        things right (an "on" controller reads as an override and drops the delay).
        """
        raindelay.check_until(until, self._now())
        try:
            async with self._lock:
                now = self._now()
                try:
                    on = await self._system_is_on()
                except Exception as err:  # noqa: BLE001
                    raise UpdateFailed(f"Could not reach the controller: {err}") from err
                if self._last_command is not None:
                    at, commanded = self._last_command
                    if time.monotonic() - at < SYSTEM_COMMAND_TRUST_SECONDS:
                        on = commanded  # status.json may not have caught up yet
                old = self.rain_delay
                if old is not None and old.until > now:
                    until = max(until, old.until)
                    reason = reason or old.reason
                delay = raindelay.RainDelay(
                    until=until,
                    switched_off=on or bool(old and old.switched_off),
                    set_at=now,
                    reason=reason,
                )
                await self._store_delay(delay)
                if on:
                    await self._command_system(False)
        finally:
            await self._refresh_now()
        return delay

    async def async_cancel_rain_delay(self) -> bool:
        """End the delay now, switching the controller back on if the delay switched it off.

        Returns False if there was no delay. If the controller cannot be switched
        on the delay is kept, so it is still retried when it ends.
        """
        offs = self._system_offs
        try:
            async with self._lock:
                delay = self.rain_delay
                if delay is None:
                    return False
                if delay.switched_off:
                    await self._restore_system(offs)
                await self._store_delay(None)
        finally:
            await self._refresh_now()
        return True

    async def _tick_rain_delay(self, system_on: bool) -> bool:
        """Apply the delay's rules during a poll (lock held); returns whether the system is on."""
        delay = self.rain_delay
        if delay is None:
            return system_on
        action = raindelay.decide(delay, self._now(), system_on)
        if action == raindelay.KEEP:
            return system_on
        if action == raindelay.OVERRIDDEN:
            _LOGGER.warning("The controller was switched on during a rain delay; ending the delay")
        if action != raindelay.RESTORE:
            await self._store_delay(None)
            return system_on
        if self._offs_pending:
            return system_on  # System OFF is being recorded; it takes the delay over
        try:
            await self._restore_system()
        except Exception as err:  # noqa: BLE001 — keep the delay and try again next poll
            _LOGGER.warning("Rain delay ended but the controller could not be switched on yet: %s", err)
            if raindelay.restore_overdue(delay, self._now(), system_on):
                self._alert(True)
            return system_on
        await self._store_delay(None)
        return True

    # --- Schedules ---------------------------------------------------------------
    #
    # Every read and write of a program's schedule goes through the methods below
    # and holds self._lock. The pure model (parsing, payload, validation, diff)
    # lives in schedule.py.

    @staticmethod
    def _parse_filters(text: str, program: int) -> tuple[int, int] | None:
        """(everyNDays, evenOdd) from an indexVarsDyn.js body, or None if it isn't program N's."""
        label = _PROG_NUMBER_RE.search(text)
        every_n = _EVERY_N_DAYS_RE.search(text)
        even_odd = _EVEN_ODD_RE.search(text)
        if not (label and every_n and even_odd) or label.group(1) != str(program):
            return None
        return int(every_n.group(1)), int(even_odd.group(1))

    def _filters_stale(self) -> bool:
        now = time.monotonic()
        if len(self._filters) < MAX_PROGRAMS:
            # Incomplete: retry, but not on every poll if a program's page never parses.
            return (
                self._filters_attempt_at is None
                or now - self._filters_attempt_at > FILTER_RETRY_SECONDS
            )
        return now - self._filters_read_at > FILTER_REFRESH_SECONDS

    async def _refresh_filters(self) -> None:
        """Re-read each program's day filter (lock held). A failure keeps the old value."""
        self._filters_attempt_at = time.monotonic()
        for program in range(1, MAX_PROGRAMS + 1):
            try:
                parsed = self._parse_filters(await self._get_program_vars(program), program)
            except Exception as err:  # noqa: BLE001 — best effort, retried next poll
                _LOGGER.debug("Could not read program %s day filter: %s", program, err)
                continue
            if parsed is not None:
                self._filters[program] = parsed
        if len(self._filters) >= MAX_PROGRAMS:
            self._filters_read_at = time.monotonic()

    async def _read_program(self, program: int) -> tuple[dict, sched.Schedule]:
        """Fresh read of one program (lock held): the raw entry and its parsed schedule.

        Raises UpdateFailed rather than guessing: saving on top of a guess could
        silently clear the program's even/odd or every-N filter.
        """
        try:
            programs = await self._get(ENDPOINT_PROGRAM_DATA)
            text = await self._get_program_vars(program)
        except Exception as err:  # noqa: BLE001
            raise UpdateFailed(f"Could not read program {program} from the controller: {err}") from err
        parsed = self._parse_filters(text, program)
        if not isinstance(programs, list) or not 1 <= program <= len(programs) or parsed is None:
            raise UpdateFailed(
                f"Program {program} could not be read from the controller; not saving, "
                "because that could clear its even/odd or every-N schedule"
            )
        raw = programs[program - 1]
        times = raw.get("startTimes") if isinstance(raw, dict) else None
        if isinstance(times, list) and times and isinstance(times[0], dict):
            times[0]["isOn"] = True  # slot 0 is always armed
        self._filters[program] = parsed
        return raw, sched.from_device(raw, *parsed)

    async def async_read_schedule(self, program: int) -> sched.Schedule:
        """A fresh, authoritative read of one program's schedule (not the 30 s poll)."""
        self._check_program(program)
        async with self._lock:
            return (await self._read_program(program))[1]

    @staticmethod
    def _check_program(program: int) -> None:
        if not 1 <= program <= MAX_PROGRAMS:
            # Program 4 is Run Now; posting to it starts watering.
            raise sched.ScheduleInvalid([f"program must be 1-{MAX_PROGRAMS}, got {program}"])

    async def async_apply_schedule(
        self,
        program: int,
        change,
        *,
        expected: sched.Schedule | None = None,
        dry_run: bool = False,
        strict: bool = True,
        allow_running: bool = False,
    ) -> "ApplyResult":
        """Change a program's schedule safely.

        ``change`` is a Schedule or a function mapping the freshly read current
        Schedule to the new one (so a partial update merges onto live data, not
        the 30 s poll). Under the lock: refuse if the program is running, read
        fresh, refuse if ``expected`` no longer matches (ScheduleConflict),
        validate, and stop there on ``dry_run``. Otherwise POST, wait, read back
        and compare parsed schedules (the controller rewrites a junk row on every
        save, so raw JSON never matches). If the POST succeeded but the read-back
        keeps failing the result is ``saved_unconfirmed``, not an error.
        ``allow_running`` skips the refusal for a program that is running; only the
        enable switch uses it, because "rain detected, disable program 1" has to
        work mid-run (as it did before the write path existed).
        """
        self._check_program(program)
        max_run = self.data.max_zone_run_time if self.data else 40
        posted = False
        try:
            async with self._lock:
                try:
                    status = await self._get(ENDPOINT_STATUS)
                except Exception as err:  # noqa: BLE001
                    raise UpdateFailed(f"Could not reach the controller: {err}") from err
                if (
                    not allow_running
                    and isinstance(status, dict)
                    and status.get("running")
                    and int(status.get("progNumber", 0)) == program
                ):
                    raise sched.ScheduleBusy(
                        f"Program {program} is running; try again when it has finished"
                    )

                _, current = await self._read_program(program)
                new = change(current) if callable(change) else change
                if new == current:
                    # Already what was asked for: success, even if ``expected`` is
                    # stale. A double tap, or a retry after a lost response, must
                    # not look like a conflict with the user's own first save.
                    return ApplyResult(new, current, "unchanged", [])
                if expected is not None and expected != current:
                    raise sched.ScheduleConflict(current)
                # The run time cap is for times being set. A change to the enable
                # flag alone keeps what is stored, so it must not be refused.
                only_enabled = replace(current, enabled=new.enabled) == new
                errors = sched.validate(new, max_run, strict=strict, check_cap=not only_enabled)
                if errors:
                    raise sched.ScheduleInvalid(errors)
                names = self.data.zone_names if self.data else []
                changes = sched.diff(current, new, names)
                if dry_run:
                    return ApplyResult(new, current, "dry_run", changes)

                posted = True  # from here the controller may have changed, even if this raises
                await self._post(ENDPOINT_SAVE_PROGRAM, sched.to_payload(program, new, MAX_PROGRAMS))
                state = "saved_unconfirmed"
                actual: sched.Schedule | None = None
                for attempt in range(READBACK_ATTEMPTS):
                    await asyncio.sleep(
                        WRITE_SETTLE_SECONDS if attempt == 0 else READBACK_RETRY_SECONDS
                    )
                    try:
                        raw, actual = await self._read_program(program)
                    except UpdateFailed as err:
                        _LOGGER.debug("Read-back of program %s failed: %s", program, err)
                        continue
                    if actual == new:
                        state = "confirmed"
                        self._patch_program(program, raw)
                        break
                else:
                    if actual is not None:
                        raise sched.ScheduleUnverified(actual)
            return ApplyResult(new, current, state, changes)
        finally:
            # Outside the lock. Once a POST was attempted the controller may have
            # changed even if the call then raised, so always refresh (and again
            # once it settles) rather than leave HA showing the old schedule.
            if posted:
                await self._refresh_now()

    def _patch_program(self, program: int, raw: dict) -> None:
        """Put a freshly read program into the cached data so entities update at once."""
        if self.data and 1 <= program <= len(self.data.programs):
            self.data.programs[program - 1] = raw
            self.data.day_filters = dict(self._filters)
            self.async_update_listeners()

    async def async_set_program_enabled(self, program: int, enabled: bool) -> None:
        """Enable or disable a saved program, preserving the rest of its schedule."""
        await self.async_apply_schedule(
            program,
            lambda cur: replace(cur, enabled=enabled),
            strict=False,
            allow_running=True,
        )

    async def async_enable_system(self) -> None:
        """Re-enable the system (System ON button in web UI)."""
        offs = self._system_offs
        try:
            async with self._lock:
                if self.rain_delay is not None and self.rain_delay.switched_off:
                    await self._restore_system(offs)
                else:
                    await self._command_system(True, offs)
                if self.rain_delay is not None:
                    await self._store_delay(None)  # switching it on is overriding the delay
        finally:
            await self._refresh_now()

    async def async_close(self) -> None:
        self._disarm_expiry()
        if self._session and not self._session.closed:
            await self._session.close()
