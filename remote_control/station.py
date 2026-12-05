from __future__ import annotations

from dataclasses import replace
import threading
import time
from typing import Callable, Protocol

from remote_control.models import SafetySnapshot, StationTelemetry


class StationAdapter(Protocol):
    def safety_snapshot(self) -> SafetySnapshot: ...
    def telemetry(self) -> StationTelemetry: ...
    def configure_safety(self, force_limit_kn: float) -> None: ...
    def move_to(self, target_position_mm: float, speed_mm_min: float) -> None: ...
    def hold(self) -> None: ...
    def pause(self) -> None: ...
    def resume(self) -> None: ...
    def stop(self) -> None: ...
    def emergency_stop(self, reason: str) -> None: ...
    def set_departure_warning(self, active: bool) -> None: ...


class SimulatedStationAdapter:
    """Estacao deterministica para desenvolvimento; nunca representa hardware seguro."""

    def __init__(self, initial_position_mm: float = 0.0):
        self._lock = threading.RLock()
        self._telemetry = StationTelemetry(time.time(), initial_position_mm, 0.0, False)
        self._safety = SafetySnapshot(
            hardware_connected=True,
            emergency_released=True,
            guard_closed=True,
            area_clear=True,
            safety_controller_ok=True,
            sensors_ok=True,
            local_remote_enable=False,
        )
        self._target: float | None = None
        self._speed_mm_s = 0.0
        self._paused_speed_mm_s = 0.0
        self._last_tick = time.monotonic()
        self.warning_active = False
        self.force_limit_kn = 0.0

    def set_local_remote_enable(self, enabled: bool) -> None:
        with self._lock:
            self._safety = replace(self._safety, local_remote_enable=enabled)

    def set_safety(self, **changes: bool | str) -> None:
        with self._lock:
            self._safety = replace(self._safety, **changes)

    def set_force(self, force_kn: float) -> None:
        with self._lock:
            self._tick()
            self._telemetry = replace(self._telemetry, force_kn=float(force_kn))

    def safety_snapshot(self) -> SafetySnapshot:
        with self._lock:
            return self._safety

    def _tick(self) -> None:
        now = time.monotonic()
        elapsed = max(0.0, now - self._last_tick)
        self._last_tick = now
        if not self._speed_mm_s or self._target is None:
            return
        current = self._telemetry.position_mm
        direction = 1.0 if self._target > current else -1.0
        position = current + direction * self._speed_mm_s * elapsed
        reached = (direction > 0 and position >= self._target) or (direction < 0 and position <= self._target)
        if reached:
            position = self._target
            self._speed_mm_s = 0.0
            self._target = None
        self._telemetry = replace(
            self._telemetry,
            timestamp=time.time(),
            position_mm=position,
            moving=not reached,
        )

    def telemetry(self) -> StationTelemetry:
        with self._lock:
            self._tick()
            self._telemetry = replace(self._telemetry, timestamp=time.time())
            return self._telemetry

    def configure_safety(self, force_limit_kn: float) -> None:
        self.force_limit_kn = force_limit_kn

    def move_to(self, target_position_mm: float, speed_mm_min: float) -> None:
        with self._lock:
            self._tick()
            self._target = float(target_position_mm)
            self._speed_mm_s = float(speed_mm_min) / 60.0
            self._paused_speed_mm_s = 0.0
            self._telemetry = replace(self._telemetry, timestamp=time.time(), moving=True, alarm="")

    def hold(self) -> None:
        with self._lock:
            self._tick()
            self._speed_mm_s = 0.0
            self._target = None
            self._telemetry = replace(self._telemetry, timestamp=time.time(), moving=False)

    def pause(self) -> None:
        with self._lock:
            self._tick()
            self._paused_speed_mm_s = self._speed_mm_s
            self._speed_mm_s = 0.0
            self._telemetry = replace(self._telemetry, timestamp=time.time(), moving=False)

    def resume(self) -> None:
        with self._lock:
            if self._target is not None:
                self._speed_mm_s = self._paused_speed_mm_s
                self._telemetry = replace(self._telemetry, timestamp=time.time(), moving=True)
            self._paused_speed_mm_s = 0.0

    def stop(self) -> None:
        self.hold()

    def emergency_stop(self, reason: str) -> None:
        with self._lock:
            self.hold()
            self._telemetry = replace(self._telemetry, alarm=reason)

    def set_departure_warning(self, active: bool) -> None:
        self.warning_active = bool(active)


class M231MachineAdapter:
    """Adapta a fachada local existente sem contornar os intertravamentos externos.

    O provedor de seguranca deve ler sinais independentes da interface remota. Sem
    esse provedor, a estacao permanece bloqueada por projeto.
    """

    def __init__(
        self,
        machine: object,
        safety_provider: Callable[[], SafetySnapshot],
        warning_output: Callable[[bool], None] | None = None,
    ):
        self.machine = machine
        self._safety_provider = safety_provider
        self._warning_output = warning_output or (lambda _active: None)

    def safety_snapshot(self) -> SafetySnapshot:
        return self._safety_provider()

    def telemetry(self) -> StationTelemetry:
        value = self.machine.telemetry()
        return StationTelemetry(
            timestamp=float(value.timestamp),
            position_mm=float(value.position_mm),
            force_kn=float(value.force_kn),
            moving=str(getattr(value.state, "value", value.state)) in {
                "jog_up", "jog_down", "returning", "running"
            },
            alarm=str(getattr(value, "alarm", "")),
        )

    def configure_safety(self, force_limit_kn: float) -> None:
        backend = getattr(self.machine, "backend", self.machine)
        if hasattr(backend, "force_limit_kn"):
            backend.force_limit_kn = float(force_limit_kn)

    def move_to(self, target_position_mm: float, speed_mm_min: float) -> None:
        self.machine.return_position(target_position_mm, speed_mm_min)

    def hold(self) -> None:
        self.machine.stop()

    def pause(self) -> None:
        self.machine.pause()

    def resume(self) -> None:
        self.machine.resume()

    def stop(self) -> None:
        self.machine.stop()

    def emergency_stop(self, reason: str) -> None:
        self.machine.emergency_stop(reason)

    def set_departure_warning(self, active: bool) -> None:
        self._warning_output(bool(active))
