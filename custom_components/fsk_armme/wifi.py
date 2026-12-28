"""Schedule optional diagnostics inside an existing primary panel read."""

from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
import math
from time import monotonic

from pyfskelec import WifiDiagnostics, WifiMode, WifiOutcome, WifiReport
from pyfskelec.async_client import MonitoringSnapshot

from homeassistant.core import HassJob, HomeAssistant, callback
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util
from homeassistant.util.hass_dict import HassKey

from .const import DOMAIN, WIFI_MODES

_STATUS_SECONDS = 5 * 60
_SIGNAL_SECONDS = 15 * 60

_SCAN_DEADLINES: HassKey[dict[str, float]] = HassKey(f"{DOMAIN}_scan_deadlines")


def clear_scan_deadline(hass: HomeAssistant, entry_id: str) -> None:
    """Only entry removal, not reload or recovery, discards the scan limit."""
    hass.data.get(_SCAN_DEADLINES, {}).pop(entry_id, None)


class WifiPolling:
    """Share only the scan deadline across reloads, never network observations."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        mode: WifiMode,
        on_expiry: Callable[[], None],
    ) -> None:
        """Start with no published readings for the new coordinator."""
        self.mode = mode
        self._hass = hass
        self._on_expiry = on_expiry
        self._entry_id = entry_id
        self._deadlines = hass.data.setdefault(_SCAN_DEADLINES, {})
        self.checked_at: datetime | None = None
        self.report = WifiReport()
        self._status_due: float = 0
        self._last: WifiDiagnostics | None = None
        self.signal_bars: int | None = None
        self._signal_expires: float = 0
        self._cancel_expiry: Callable[[], None] | None = None

    @property
    def scans_enabled(self) -> bool:
        """Return whether the user opted into scans."""
        return self.mode in ("signal", "full")

    def scan_sent(self) -> None:
        """Throttle dispatched scans even if their response or Close is lost."""
        self._deadlines[self._entry_id] = monotonic() + _SIGNAL_SECONDS

    @property
    def _scan_due(self) -> float:
        return self._deadlines.get(self._entry_id, 0)

    @callback
    def async_clear_signal(self) -> None:
        """Forget the observation without changing the scan budget."""
        if self._cancel_expiry is not None:
            self._cancel_expiry()
            self._cancel_expiry = None
        self.signal_bars = None
        self._signal_expires = 0
        if self._last is not None and self._last.signal_bars is not None:
            self._last = replace(self._last, signal_bars=None)

    def _record_signal(self, bars: int | None, now: float) -> None:
        """Only a confirmed sample can start a new observation lifetime."""
        self.async_clear_signal()
        # Age the sample from this scan's dispatch, not from Close. A later
        # attempt can advance the scan limit but cannot extend this deadline.
        expires = self._scan_due
        if bars is None or now >= expires:
            return
        self.signal_bars = bars
        self._signal_expires = expires

        @callback
        def expire(_: datetime) -> None:
            self._cancel_expiry = None
            self.async_clear_signal()
            self._on_expiry()

        self._cancel_expiry = async_call_later(
            self._hass, expires - now, HassJob(expire, cancel_on_shutdown=True)
        )

    @property
    def enabled(self) -> bool:
        """Unknown stored options must not enable any network reads."""
        return self.mode in WIFI_MODES and self.mode != "off"

    @property
    def scan_wait_seconds(self) -> int | None:
        """Report remaining throttle time, not a promised next scan time."""
        if not self.scans_enabled:
            return None
        return max(0, math.ceil(self._scan_due - monotonic()))

    @property
    def signal_result(self) -> str:
        """Explain a skipped scan without inventing a new measurement."""
        if self.report.signal == WifiOutcome.NOT_REQUESTED and self.scan_wait_seconds:
            return "deferred"
        return self.report.signal.value

    def due(self) -> WifiMode:
        """Request addresses and scans independently on their own schedules."""
        now = monotonic()
        if not self.enabled or now < self._status_due:
            return "off"
        if self.scans_enabled and now >= self._scan_due:
            return self.mode
        return "network" if self.mode in ("network", "full") else "status"

    def apply(
        self, snapshot: MonitoringSnapshot, requested: WifiMode
    ) -> MonitoringSnapshot:
        """Cache only after Close; expire a missing refresh instead of reviving it."""
        now = monotonic()
        current = snapshot.wifi
        if requested == "off":
            current = self._last if now < self._status_due else None
        else:
            self._status_due = now + _STATUS_SECONDS
            self.checked_at = dt_util.utcnow()
            previous_signal = self.report.signal
            self.report = snapshot.wifi_report
            if requested not in ("signal", "full"):
                self.report = replace(self.report, signal=previous_signal)
            if not current or not current.router_connected:
                self.async_clear_signal()
            elif requested in ("signal", "full"):
                self._record_signal(current.signal_bars, now)

        # A no-diagnostics poll can cross the status deadline without a
        # failed refresh. Expire its status, but keep a still-valid sample.
        if self.signal_bars is not None and now >= self._signal_expires:
            self.async_clear_signal()
        if current is not None and current.signal_bars != self.signal_bars:
            current = replace(current, signal_bars=self.signal_bars)
        self._last = current
        return replace(snapshot, wifi=current, wifi_report=self.report)
