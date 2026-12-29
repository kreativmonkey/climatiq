"""What the controller needs from its surroundings, free of Home Assistant.

A host supplies readings, time, storage and background work. State objects
carry `state`, `attributes`, `last_reported` and `last_updated`. Only the native
relay and its fan controller may send commands.
"""

from collections.abc import Awaitable, Callable, Coroutine, Iterable, Mapping
from datetime import datetime, tzinfo
from pathlib import Path
from typing import Any, Protocol


class BackendError(Exception):
    """The planner is unreachable or does not speak ClimatIQ v1."""


class PollError(Exception):
    """A polling cycle ended without a result."""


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

    def power_means(self, entity: str, start: float, end: float) -> Awaitable[list]:
        """Recorded five-minute meter means as (start, watts)."""

    def recorded(
        self, entities: Iterable[str], start: float, end: float
    ) -> Awaitable[dict]:
        """Recorded (timestamp, state, climate attributes) rows by entity."""

    def comfort_sensors(self) -> Mapping[str, Any]:
        """Comfort feedback by climate entity."""

    def command(self, domain: str, service: str, data: dict) -> Awaitable[None]:
        """Send one device command and wait for it. Raises CommandError."""

    def hourly_weather(self, entity: str) -> Awaitable[list]:
        """Hourly forecast rows of a weather entity. Raises CommandError."""

    def supports_report_interval(self) -> Awaitable[bool]:
        """Whether the planner accepts learned report intervals."""

    def fan_plan(self, payload: dict) -> Awaitable[str]:
        """Ask the planner for one fan action. Raises BackendError."""

    def control(self, payload: dict, *, mode: str, readback=None) -> Awaitable:
        """Ask the planner for one heating step. Raises BackendError."""

    def economy(self, payload: dict) -> Awaitable[Any]:
        """Compare heating now and later. Raises BackendError."""

    @property
    def celsius(self) -> bool:
        """Whether temperatures are in degrees Celsius."""

    @property
    def temperature_unit(self) -> str:
        """Unit of climate temperatures, °C or °F."""

    @property
    def starting(self) -> bool:
        """Whether the platform is starting, so first values may be restored."""

    def assess(self, payload: dict) -> Awaitable[tuple]:
        """Comfort per unit and defrost rate. Raises BackendError."""

    def preview(self, payload: dict) -> Awaitable[list]:
        """Heating proposals without control. Raises BackendError."""

    def report_history(self, entities: Iterable[str], *, hours: int) -> Awaitable:
        """Recorded (timestamp, state) pairs by entity, oldest first."""

    def shared_device(self, first: str | None, second: str | None) -> str | None:
        """Identity of the device that both sensors belong to, if any."""

    def sensor_silent(self, issue_id: str, sensor: str, silent: bool) -> None:
        """Tell the user about a room sensor that stopped reporting, or clear it."""

    def states(self, domain: str) -> Iterable[Any]:
        """Latest reports of all entities in a domain."""

    def watch(
        self, entities: Iterable[str], changed: Callable[[str, Any, Any], None]
    ) -> None:
        """Call changed(entity, old, new) on the event loop until unload."""

    def task(self, work: Coroutine, name: str) -> None:
        """Run work that ends with this installation."""

    def trip_settings(self) -> dict:
        """Current absence settings."""

    def refresh(self, entity: str | None = None) -> None:
        """Republish one unit's sensor, or all of them."""

    def selection_issues(self, data: Mapping) -> None:
        """Tell the user about units that need a hand-back."""

    def fault(self, message: str) -> Exception:
        """Error for an unusable controller state, raised by the caller."""

    def rejection(self, message: str) -> Exception:
        """Error for a user request that no longer applies."""
