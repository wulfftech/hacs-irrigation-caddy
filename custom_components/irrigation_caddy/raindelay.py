"""Rain delay: skip scheduled watering until a given time. No Home Assistant imports.

The controller has no rain delay of its own, so a delay works by switching the
whole controller off (as its System OFF button does) and switching it back on when
the delay ends. The rules that keep that safe:

* Only what the delay switched off is switched back on. A controller that was
  already off when the delay was set stays off.
* The delay is saved, so a Home Assistant restart does not lose it. If Home
  Assistant is not running when it ends, watering resumes when it next starts.
* A person who switches the controller on during a delay has overridden it; one
  who switches it off through Home Assistant keeps it off after the delay.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Mapping

MAX_DELAY = timedelta(days=7)
# status.json can lag a command by a few seconds: an "on" reading this soon after
# switching off is not somebody overriding the delay.
OVERRIDE_GRACE = timedelta(seconds=90)
# The controller is switched back on by a 30 s poll, so a start this close to the
# end of the delay will have been missed.
SKIP_MARGIN = timedelta(seconds=60)
# This long after a delay ended with the controller still off, say so loudly.
RESTORE_LATE = timedelta(minutes=5)

KEEP = "keep"
RESTORE = "restore"        # ended: switch the controller back on
CLEAR = "clear"            # ended: nothing to switch back on
OVERRIDDEN = "overridden"  # somebody switched the controller on during the delay


@dataclass(frozen=True)
class RainDelay:
    until: datetime       # tz-aware
    switched_off: bool    # the delay switched the controller off, so it switches it back on
    set_at: datetime      # tz-aware
    reason: str = ""

    def to_json(self) -> dict[str, Any]:
        return {
            "until": self.until.isoformat(),
            "switched_off": self.switched_off,
            "set_at": self.set_at.isoformat(),
            "reason": self.reason,
        }

    @classmethod
    def from_json(cls, data: Mapping[str, Any] | None) -> "RainDelay | None":
        """The stored delay, or None if there is none (or it cannot be read)."""
        if not data:
            return None
        try:
            until = datetime.fromisoformat(data["until"])
            set_at = datetime.fromisoformat(data["set_at"])
            if until.tzinfo is None or set_at.tzinfo is None:
                return None
            return cls(until, bool(data["switched_off"]), set_at, str(data.get("reason", "")))
        except (KeyError, TypeError, ValueError):
            return None


def decide(delay: RainDelay, now: datetime, allow_run: bool) -> str:
    """What a poll should do about ``delay`` given whether the controller is on."""
    if now >= delay.until:
        return RESTORE if delay.switched_off and not allow_run else CLEAR
    if allow_run and now - delay.set_at >= OVERRIDE_GRACE:
        return OVERRIDDEN
    return KEEP


def restore_overdue(delay: RainDelay, now: datetime, allow_run: bool) -> bool:
    """The delay ended a while ago but the controller it switched off is still off."""
    return delay.switched_off and not allow_run and now >= delay.until + RESTORE_LATE


def resumes_at(delay: RainDelay) -> datetime:
    """The earliest start time that is not lost to this delay."""
    return delay.until + SKIP_MARGIN


def check_until(until: datetime, now: datetime) -> None:
    """ValueError unless ``until`` is a usable end for a new delay."""
    if until.tzinfo is None:
        raise ValueError("The end of a rain delay needs a timezone")
    if until <= now:
        raise ValueError("The end of a rain delay must be in the future")
    if until - now > MAX_DELAY:
        raise ValueError(f"A rain delay can be at most {MAX_DELAY.days} days")
