"""What the controller needs from its surroundings, free of Home Assistant.

A host supplies readings, time, storage and background work. State objects
carry `state`, `attributes`, `last_reported` and `last_updated`. Only the native
relay and its fan controller may send commands.

The MPC and the fan controller also use the native controller object for
permissions, pauses and readback. That part still depends on Home Assistant and
is not described here.
"""

from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, tzinfo
from pathlib import Path
from typing import Any, Protocol


class BackendError(Exception):
    """The planner is unreachable or does not speak ClimatIQ v1."""


class CommandError(Exception):
    """The platform rejected a device command."""


class Storage(Protocol):
    key: str

    async def async_load(self) -> Any: ...

    async def async_save(self, data: Any) -> None: ...


class Host(Protocol):
    @property
    def zone(self) -> tzinfo:
        """The installation's local time zone."""

    def now(self) -> datetime:
        """Current time in UTC."""

    def local(self, moment: datetime) -> datetime:
        """The same moment on the installation's wall clock."""

    def state(self, entity: str) -> Any | None:
        """Latest report of an entity, None if it is unknown."""

    def storage(self, name: str) -> Storage:
        """Private persistent storage of this installation."""

    def seed_path(self, suffix: str) -> Path:
        """Optional file with imported history."""

    def run(self, function: Callable, *args) -> Awaitable[Any]:
        """Run blocking work off the event loop."""

    def power_quarters(self, entity: str, now: float) -> Awaitable[dict]:
        """Past metered quarters as {start: [watt seconds, seconds]}."""

    def comfort_sensors(self) -> Mapping[str, Any]:
        """Comfort feedback by climate entity."""

    def command(self, domain: str, service: str, data: dict) -> Awaitable[None]:
        """Send one device command and wait for it. Raises CommandError."""

    def supports_report_interval(self) -> Awaitable[bool]:
        """Whether the planner accepts learned report intervals."""

    def fan_plan(self, payload: dict) -> Awaitable[str]:
        """Ask the planner for one fan action. Raises BackendError."""
