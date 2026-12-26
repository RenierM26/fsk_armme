"""Schedule optional diagnostics inside an existing primary panel read."""

from dataclasses import dataclass, replace
from time import monotonic

from pyfskelec import WifiDiagnostics, WifiMode
from pyfskelec.async_client import MonitoringSnapshot

from .const import WIFI_MODES

_STATUS_SECONDS = 5 * 60
_SIGNAL_SECONDS = 15 * 60


@dataclass
class WifiPolling:
    """Retain only the last typed observation, not the SDK's network replies."""

    mode: WifiMode
    _status_due: float = 0
    _signal_due: float = 0
    _last: WifiDiagnostics | None = None

    @property
    def enabled(self) -> bool:
        """Unknown stored options must not enable any network reads."""
        return self.mode in WIFI_MODES and self.mode != "off"

    def due(self) -> WifiMode:
        """Request addresses and scans independently on their own schedules."""
        now = monotonic()
        if not self.enabled or now < self._status_due:
            return "off"
        if self.mode in ("signal", "full") and now >= self._signal_due:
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
            if requested in ("signal", "full"):
                self._signal_due = now + _SIGNAL_SECONDS
            elif (
                current
                and current.router_connected
                and self._last
                and now < self._signal_due
            ):
                current = replace(current, signal_bars=self._last.signal_bars)
        if (
            requested not in ("signal", "full")
            and current
            and now >= self._signal_due
            and current.signal_bars is not None
        ):
            current = replace(current, signal_bars=None)
        self._last = current
        return replace(snapshot, wifi=current)
