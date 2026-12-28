"""Schedule optional diagnostics inside an existing primary panel read."""

from dataclasses import replace
from time import monotonic

from pyfskelec import WifiDiagnostics, WifiMode
from pyfskelec.async_client import MonitoringSnapshot

from homeassistant.core import HomeAssistant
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

    def __init__(self, hass: HomeAssistant, entry_id: str, mode: WifiMode) -> None:
        """Start with no published readings for the new coordinator."""
        self.mode = mode
        self._entry_id = entry_id
        self._deadlines = hass.data.setdefault(_SCAN_DEADLINES, {})
        self._status_due: float = 0
        self._last: WifiDiagnostics | None = None
        self.signal_bars: int | None = None

    @property
    def scans_enabled(self) -> bool:
        """Return whether the user opted into scans."""
        return self.mode in ("signal", "full")

    def scan_sent(self) -> None:
        """Throttle dispatched scans even if their response or Close is lost."""
        self._deadlines[self._entry_id] = monotonic() + _SIGNAL_SECONDS

    @property
    def _signal_due(self) -> float:
        return self._deadlines.get(self._entry_id, 0)

    @property
    def enabled(self) -> bool:
        """Unknown stored options must not enable any network reads."""
        return self.mode in WIFI_MODES and self.mode != "off"

    def due(self) -> WifiMode:
        """Request addresses and scans independently on their own schedules."""
        now = monotonic()
        if not self.enabled or now < self._status_due:
            return "off"
        if self.scans_enabled and now >= self._signal_due:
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
            if not current or not current.router_connected:
                self.signal_bars = None
            elif requested in ("signal", "full"):
                self.signal_bars = current.signal_bars

        # A no-diagnostics poll can cross the status deadline without a
        # failed refresh. Expire its status, but keep a still-valid sample.
        if now >= self._signal_due:
            self.signal_bars = None
        if current is not None and current.signal_bars != self.signal_bars:
            current = replace(current, signal_bars=self.signal_bars)
        self._last = current
        return replace(snapshot, wifi=current)
