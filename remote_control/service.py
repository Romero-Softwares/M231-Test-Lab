from __future__ import annotations

from dataclasses import asdict
import secrets
import threading
import time
from typing import Any
from uuid import uuid4

from remote_control.audit import AuditLog
from remote_control.location import (
    LocationValidationError,
    station_location_from_system,
    validate_remote_start,
)
from remote_control.models import (
    AuthorizationError,
    ConflictError,
    Recipe,
    RemoteState,
    SafetyError,
    StationPolicy,
    ValidationError,
)
from remote_control.station import StationAdapter


_ACTIVE_STATES = {RemoteState.COUNTDOWN, RemoteState.RUNNING, RemoteState.PAUSED}
_TERMINAL_STATES = {
    RemoteState.COMPLETED,
    RemoteState.CANCELLED,
    RemoteState.FAULTED,
}


class RemoteControlService:
    """Executa receitas localmente; a rede envia somente comandos de alto nivel."""

    def __init__(
        self,
        station: StationAdapter,
        policy: StationPolicy,
        audit: AuditLog,
        *,
        countdown_s: float = 5.0,
        poll_interval_s: float = 0.05,
        session_ttl_s: float = 60.0,
        station_location: dict[str, Any] | None = None,
        location_radius_m: float = 150.0,
        location_max_age_s: float = 120.0,
        location_max_accuracy_m: float = 100.0,
    ):
        policy.validate()
        if countdown_s < 0 or poll_interval_s <= 0 or session_ttl_s <= 0:
            raise ValueError("Tempos de operacao invalidos.")
        self.station = station
        self.policy = policy
        self.audit = audit
        self.countdown_s = float(countdown_s)
        self.poll_interval_s = float(poll_interval_s)
        self.session_ttl_s = float(session_ttl_s)
        self.station_location = (
            station_location
            if station_location is not None
            else station_location_from_system()
        )
        self._station_location_is_explicit = station_location is not None
        self.location_radius_m = float(location_radius_m)
        self.location_max_age_s = float(location_max_age_s)
        self.location_max_accuracy_m = float(location_max_accuracy_m)
        if self.location_radius_m <= 0 or self.location_max_age_s <= 0 or self.location_max_accuracy_m <= 0:
            raise ValueError("Politica de localizacao invalida.")
        self._lock = threading.RLock()
        self._condition = threading.Condition(self._lock)
        self._state = RemoteState.DISABLED
        self._session_token: str | None = None
        self._controller_id = ""
        self._operator = ""
        self._session_seen = 0.0
        self._recipe: Recipe | None = None
        self._run_id = ""
        self._confirmation_token = ""
        self._current_step = -1
        self._step_started = 0.0
        self._run_started = 0.0
        self._countdown_deadline = 0.0
        self._pause_started: float | None = None
        self._paused_total = 0.0
        self._last_error = ""
        self._cancel_requested = False
        self._worker: threading.Thread | None = None
        self._refresh_enabled_state()

    def _refresh_enabled_state(self) -> None:
        enabled = self.station.safety_snapshot().local_remote_enable
        if not enabled and self._state not in _ACTIVE_STATES:
            self._state = RemoteState.DISABLED
        elif enabled and self._state == RemoteState.DISABLED:
            self._state = RemoteState.STANDBY

    def set_local_enable(self, enabled: bool) -> None:
        """Configuracao local do PC; nao deve ser exposta como rota remota."""

        setter = getattr(self.station, "set_local_remote_enable", None)
        if not callable(setter):
            raise ConflictError("A habilitacao remota pertence ao sistema local.")
        with self._condition:
            if not enabled and self._state in _ACTIVE_STATES:
                self._cancel_requested = True
                self.station.emergency_stop("controle_remoto_desabilitado_localmente")
                self._last_error = "controle_remoto_desabilitado_localmente"
            setter(bool(enabled))
            self._refresh_enabled_state()
            self.audit.append("local_remote_enable", enabled=bool(enabled))
            self._condition.notify_all()

    def _session_expired(self) -> bool:
        return bool(
            self._session_token
            and self._state not in _ACTIVE_STATES
            and time.monotonic() - self._session_seen > self.session_ttl_s
        )

    def _clear_session(self) -> None:
        self._session_token = None
        self._controller_id = ""
        self._operator = ""
        self._session_seen = 0.0

    def acquire_session(self, controller_id: str, operator: str) -> dict[str, Any]:
        controller_id = controller_id.strip()
        operator = operator.strip()
        if not controller_id or not operator:
            raise ValidationError("controller_id e operator sao obrigatorios.")
        with self._lock:
            self._refresh_enabled_state()
            if self._state == RemoteState.DISABLED:
                raise SafetyError("Controle remoto nao habilitado na estacao.")
            if self._session_expired():
                self.audit.append("session_expired", controller_id=self._controller_id)
                self._clear_session()
            if self._session_token:
                raise ConflictError("A estacao ja possui um controlador exclusivo.")
            self._session_token = secrets.token_urlsafe(32)
            self._controller_id = controller_id
            self._operator = operator
            self._session_seen = time.monotonic()
            self.audit.append(
                "session_acquired", controller_id=controller_id, operator=operator
            )
            return {
                "session_token": self._session_token,
                "controller_id": controller_id,
                "operator": operator,
                "expires_in_s": self.session_ttl_s,
            }

    def _require_session(self, token: str) -> None:
        if self._session_expired():
            self.audit.append("session_expired", controller_id=self._controller_id)
            self._clear_session()
        if not token or not self._session_token or not secrets.compare_digest(token, self._session_token):
            raise AuthorizationError("Sessao de controle invalida ou expirada.")
        self._session_seen = time.monotonic()

    def heartbeat(self, token: str) -> dict[str, Any]:
        with self._lock:
            self._require_session(token)
            return {"ok": True, "state": self._state.value}

    def release_session(self, token: str) -> None:
        with self._lock:
            self._require_session(token)
            if self._state in _ACTIVE_STATES:
                raise ConflictError("Nao e permitido liberar a sessao durante um ensaio.")
            controller_id = self._controller_id
            self._clear_session()
            self.audit.append("session_released", controller_id=controller_id)

    def validate_recipe(self, token: str, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self._require_session(token)
            recipe = Recipe.from_dict(payload)
            recipe.validate(self.policy)
            return {"valid": True, "recipe_digest": recipe.digest, "recipe": recipe.as_dict()}

    def _blocking_reasons(self) -> list[str]:
        reasons = self.station.safety_snapshot().blocking_reasons()
        telemetry = self.station.telemetry()
        if time.time() - telemetry.timestamp > self.policy.telemetry_timeout_s:
            reasons.append("telemetria_expirada")
        return reasons

    def prepare_run(self, token: str, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self._require_session(token)
            if self._state in _ACTIVE_STATES:
                raise ConflictError("Ja existe um ensaio em andamento.")
            recipe = Recipe.from_dict(payload)
            recipe.validate(self.policy)
            reasons = self._blocking_reasons()
            if reasons:
                raise SafetyError("Intertravamentos ativos: " + ", ".join(reasons))
            self._recipe = recipe
            self._run_id = uuid4().hex
            self._confirmation_token = secrets.token_urlsafe(24)
            self._current_step = -1
            self._last_error = ""
            self._cancel_requested = False
            self._state = RemoteState.READY
            self.audit.append(
                "run_prepared",
                run_id=self._run_id,
                controller_id=self._controller_id,
                operator=self._operator,
                recipe=recipe.as_dict(),
                recipe_digest=recipe.digest,
            )
            return {
                "run_id": self._run_id,
                "recipe_digest": recipe.digest,
                "confirmation_token": self._confirmation_token,
                "requires": ["recipe_digest", "confirmation_token", "operator_confirmed"],
            }

    def start_run(
        self,
        token: str,
        run_id: str,
        *,
        recipe_digest: str,
        confirmation_token: str,
        operator_confirmed: bool,
        location: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self._condition:
            self._require_session(token)
            if self._state != RemoteState.READY or run_id != self._run_id or self._recipe is None:
                raise ConflictError("Ensaio nao esta preparado para inicio.")
            if not operator_confirmed:
                raise ValidationError("A confirmacao final do operador no app e obrigatoria.")
            if not secrets.compare_digest(recipe_digest, self._recipe.digest):
                raise ConflictError("A receita foi alterada depois da validacao.")
            if not secrets.compare_digest(confirmation_token, self._confirmation_token):
                raise AuthorizationError("Confirmacao de inicio invalida.")
            if self.station_location is None and not self._station_location_is_explicit:
                self.station_location = station_location_from_system()
            if self.station_location is None:
                raise SafetyError(
                    "Intertravamento de localizacao: coordenada da estacao nao configurada."
                )
            try:
                location_result = validate_remote_start(
                    location,
                    self.station_location,
                    radius_m=self.location_radius_m,
                    max_age_s=self.location_max_age_s,
                    max_accuracy_m=self.location_max_accuracy_m,
                )
            except (LocationValidationError, ValueError) as error:
                raise SafetyError(f"Intertravamento de localizacao: {error}") from error
            reasons = self._blocking_reasons()
            if reasons:
                raise SafetyError("Intertravamentos ativos: " + ", ".join(reasons))
            self.station.configure_safety(self._recipe.force_limit_kn)
            self._state = RemoteState.COUNTDOWN
            self._countdown_deadline = time.monotonic() + self.countdown_s
            self._run_started = time.monotonic()
            self._paused_total = 0.0
            self._pause_started = None
            self._confirmation_token = ""
            self.audit.append(
                "run_started",
                run_id=self._run_id,
                controller_id=self._controller_id,
                operator=self._operator,
                recipe_digest=self._recipe.digest,
                confirmation_source="remote_app",
                location_verification=location_result,
            )
            self._worker = threading.Thread(
                target=self._execute_run,
                name=f"m231-remote-{self._run_id[:8]}",
                daemon=True,
            )
            self._worker.start()
            return self.status()

    def _active_elapsed(self, started: float, paused_at_start: float) -> float:
        paused = self._paused_total - paused_at_start
        if self._pause_started is not None:
            paused += time.monotonic() - self._pause_started
        return max(0.0, time.monotonic() - started - paused)

    def _check_runtime_safety(self, force_limit_kn: float) -> None:
        reasons = self._blocking_reasons()
        telemetry = self.station.telemetry()
        if abs(telemetry.force_kn) > force_limit_kn:
            reasons.append(f"limite_carga_excedido:{telemetry.force_kn:.3f}kN")
        if telemetry.alarm:
            reasons.append(f"alarme_maquina:{telemetry.alarm}")
        if reasons:
            raise SafetyError(", ".join(reasons))

    def _wait_for_duration(
        self,
        duration_s: float,
        index: int,
        reason: str,
        force_limit_kn: float,
    ) -> bool:
        if duration_s <= 0:
            return False
        with self._lock:
            if self._cancel_requested:
                return True
            started = time.monotonic()
            paused_at_start = self._paused_total
        self.audit.append(
            "step_wait_started",
            run_id=self._run_id,
            step_index=index,
            duration_s=duration_s,
            reason=reason,
        )
        while True:
            with self._lock:
                if self._cancel_requested:
                    return True
                paused = self._state == RemoteState.PAUSED
            self._check_runtime_safety(force_limit_kn)
            if not paused and self._active_elapsed(started, paused_at_start) >= duration_s:
                break
            if self._wait_cycle():
                return True
        self.audit.append(
            "step_wait_completed",
            run_id=self._run_id,
            step_index=index,
            duration_s=duration_s,
            reason=reason,
        )
        return False

    def _wait_cycle(self) -> bool:
        with self._condition:
            self._condition.wait(timeout=self.poll_interval_s)
            return self._cancel_requested

    def _run_step(self, index: int) -> None:
        assert self._recipe is not None
        step = self._recipe.steps[index]
        with self._lock:
            self._current_step = index
            self._step_started = time.monotonic()
            paused_at_start = self._paused_total
        limit = step.force_limit_kn or self._recipe.force_limit_kn
        target = step.target_position_mm
        if step.action == "return" and target is None:
            target = self.policy.safe_return_position_mm
        self.audit.append(
            "step_started", run_id=self._run_id, step_index=index, step=asdict(step)
        )
        if step.action == "return" and self._recipe.wait_before_decompression_s > 0:
            if self._wait_for_duration(
                self._recipe.wait_before_decompression_s,
                index,
                "before_decompression",
                limit,
            ):
                return
        if step.action in {"move", "return"}:
            assert target is not None and step.speed_mm_min is not None
            self.station.move_to(target, step.speed_mm_min)
        else:
            self.station.hold()

        while True:
            with self._lock:
                if self._cancel_requested:
                    return
                paused = self._state == RemoteState.PAUSED
            self._check_runtime_safety(limit)
            if not paused:
                elapsed = self._active_elapsed(self._step_started, paused_at_start)
                telemetry = self.station.telemetry()
                if step.action in {"move", "return"}:
                    assert target is not None
                    if abs(telemetry.position_mm - target) <= step.tolerance_mm:
                        self.station.hold()
                        break
                elif elapsed >= (step.duration_s or 0.0):
                    break
                if elapsed > step.max_duration_s:
                    raise SafetyError(f"tempo_maximo_etapa_excedido:{index}")
            if self._wait_cycle():
                return
        self.audit.append("step_completed", run_id=self._run_id, step_index=index)
        if self._wait_for_duration(step.wait_after_s, index, "after_step", limit):
            return

    def _execute_run(self) -> None:
        try:
            self.station.set_departure_warning(True)
            while time.monotonic() < self._countdown_deadline:
                with self._lock:
                    if self._cancel_requested:
                        self._finish(RemoteState.CANCELLED, "cancelado_durante_contagem")
                        return
                assert self._recipe is not None
                self._check_runtime_safety(self._recipe.force_limit_kn)
                self._wait_cycle()
            with self._lock:
                self._state = RemoteState.RUNNING
            self.station.set_departure_warning(False)
            assert self._recipe is not None
            for index in range(len(self._recipe.steps)):
                self._run_step(index)
                with self._lock:
                    if self._cancel_requested:
                        self._finish(RemoteState.CANCELLED, "cancelado_pelo_operador")
                        return
            self.station.stop()
            self._finish(RemoteState.COMPLETED, "")
        except Exception as error:
            reason = str(error) or type(error).__name__
            self.station.emergency_stop(reason)
            self._finish(RemoteState.FAULTED, reason)
        finally:
            self.station.set_departure_warning(False)

    def _finish(self, state: RemoteState, error: str) -> None:
        with self._condition:
            self._state = state
            self._last_error = error
            self._pause_started = None
            self.audit.append(
                "run_finished",
                run_id=self._run_id,
                state=state.value,
                reason=error,
                step_index=self._current_step,
            )
            self._condition.notify_all()

    def pause(self, token: str, run_id: str) -> dict[str, Any]:
        with self._condition:
            self._require_session(token)
            if run_id != self._run_id or self._state != RemoteState.RUNNING:
                raise ConflictError("Somente um ensaio em execucao pode ser pausado.")
            self.station.pause()
            self._pause_started = time.monotonic()
            self._state = RemoteState.PAUSED
            self.audit.append("run_paused", run_id=run_id, operator=self._operator)
            self._condition.notify_all()
            return self.status()

    def resume(self, token: str, run_id: str) -> dict[str, Any]:
        with self._condition:
            self._require_session(token)
            if run_id != self._run_id or self._state != RemoteState.PAUSED:
                raise ConflictError("Somente um ensaio pausado pode ser retomado.")
            reasons = self._blocking_reasons()
            if reasons:
                raise SafetyError("Intertravamentos ativos: " + ", ".join(reasons))
            if self._pause_started is not None:
                self._paused_total += time.monotonic() - self._pause_started
            self._pause_started = None
            self.station.resume()
            self._state = RemoteState.RUNNING
            self.audit.append("run_resumed", run_id=run_id, operator=self._operator)
            self._condition.notify_all()
            return self.status()

    def cancel(self, token: str, run_id: str, reason: str = "cancelado_pelo_operador") -> dict[str, Any]:
        with self._condition:
            self._require_session(token)
            if run_id != self._run_id or self._state not in _ACTIVE_STATES | {RemoteState.READY}:
                raise ConflictError("Nao existe ensaio cancelavel com esse identificador.")
            self._cancel_requested = True
            self.station.stop()
            self.audit.append(
                "run_cancel_requested", run_id=run_id, operator=self._operator, reason=reason
            )
            if self._state == RemoteState.READY:
                self._finish(RemoteState.CANCELLED, reason)
            self._condition.notify_all()
            return self.status()

    def status(self) -> dict[str, Any]:
        with self._lock:
            self._refresh_enabled_state()
            telemetry = self.station.telemetry()
            safety = self.station.safety_snapshot()
            remaining = 0.0
            if self._state == RemoteState.COUNTDOWN:
                remaining = max(0.0, self._countdown_deadline - time.monotonic())
            return {
                "state": self._state.value,
                "run_id": self._run_id or None,
                "recipe_digest": self._recipe.digest if self._recipe else None,
                "current_step_index": self._current_step,
                "step_count": len(self._recipe.steps) if self._recipe else 0,
                "countdown_remaining_s": round(remaining, 3),
                "error": self._last_error,
                "controller_id": self._controller_id or None,
                "operator": self._operator or None,
                "telemetry": asdict(telemetry),
                "safety": asdict(safety),
                "blocking_reasons": safety.blocking_reasons(),
                "location_guard": {
                    "configured": self.station_location is not None,
                    "radius_m": self.location_radius_m,
                    "max_age_s": self.location_max_age_s,
                    "max_accuracy_m": self.location_max_accuracy_m,
                },
            }

    def wait_terminal(self, timeout_s: float = 10.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout_s
        with self._condition:
            while self._state not in _TERMINAL_STATES:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("O ensaio nao atingiu estado terminal.")
                self._condition.wait(timeout=remaining)
            return self.status()
