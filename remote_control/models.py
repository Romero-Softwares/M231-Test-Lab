from __future__ import annotations

from dataclasses import asdict, dataclass
from enum import Enum
import hashlib
import json
import math
from typing import Any


class RemoteState(str, Enum):
    DISABLED = "disabled"
    STANDBY = "standby"
    READY = "ready"
    COUNTDOWN = "countdown"
    RUNNING = "running"
    PAUSED = "paused"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAULTED = "faulted"


class RemoteControlError(RuntimeError):
    status_code = 400
    code = "remote_control_error"


class ValidationError(RemoteControlError):
    code = "validation_error"


class AuthorizationError(RemoteControlError):
    status_code = 401
    code = "unauthorized"


class ConflictError(RemoteControlError):
    status_code = 409
    code = "invalid_state"


class SafetyError(ConflictError):
    code = "safety_interlock"


def _finite(value: Any, field_name: str) -> float:
    if isinstance(value, bool):
        raise ValidationError(f"{field_name} deve ser numerico.")
    try:
        result = float(value)
    except (TypeError, ValueError) as error:
        raise ValidationError(f"{field_name} deve ser numerico.") from error
    if not math.isfinite(result):
        raise ValidationError(f"{field_name} deve ser finito.")
    return result


@dataclass(frozen=True)
class StationPolicy:
    position_min_mm: float = -100.0
    position_max_mm: float = 100.0
    safe_return_position_mm: float = 0.0
    max_speed_mm_min: float = 300.0
    max_force_kn: float = 61.0
    max_hold_s: float = 3600.0
    max_step_s: float = 7200.0
    max_recipe_steps: int = 100
    telemetry_timeout_s: float = 1.0

    def validate(self) -> None:
        if self.position_min_mm >= self.position_max_mm:
            raise ValueError("Limites locais de posicao invalidos.")
        if not self.position_min_mm <= self.safe_return_position_mm <= self.position_max_mm:
            raise ValueError("A posicao segura local esta fora do curso permitido.")
        if min(
            self.max_speed_mm_min,
            self.max_force_kn,
            self.max_hold_s,
            self.max_step_s,
            self.telemetry_timeout_s,
        ) <= 0 or self.max_recipe_steps < 1:
            raise ValueError("Limites locais devem ser positivos.")


@dataclass(frozen=True)
class SafetySnapshot:
    hardware_connected: bool = False
    emergency_released: bool = False
    guard_closed: bool = False
    area_clear: bool = False
    safety_controller_ok: bool = False
    sensors_ok: bool = False
    local_remote_enable: bool = False
    alarm: str = ""

    def blocking_reasons(self) -> list[str]:
        checks = (
            (self.hardware_connected, "hardware_desconectado"),
            (self.emergency_released, "emergencia_acionada"),
            (self.guard_closed, "protecao_aberta"),
            (self.area_clear, "area_nao_confirmada"),
            (self.safety_controller_ok, "controlador_seguranca_indisponivel"),
            (self.sensors_ok, "sensores_invalidos"),
            (self.local_remote_enable, "controle_remoto_nao_habilitado_localmente"),
        )
        reasons = [reason for passed, reason in checks if not passed]
        if self.alarm:
            reasons.append(f"alarme:{self.alarm}")
        return reasons


@dataclass(frozen=True)
class StationTelemetry:
    timestamp: float
    position_mm: float
    force_kn: float
    moving: bool
    alarm: str = ""


@dataclass(frozen=True)
class RecipeStep:
    action: str
    target_position_mm: float | None = None
    speed_mm_min: float | None = None
    duration_s: float | None = None
    wait_after_s: float = 0.0
    tolerance_mm: float = 0.1
    max_duration_s: float = 120.0
    force_limit_kn: float | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "RecipeStep":
        allowed = {
            "action", "target_position_mm", "speed_mm_min", "duration_s",
            "wait_after_s", "tolerance_mm", "max_duration_s", "force_limit_kn",
        }
        unknown = set(data) - allowed
        if unknown:
            raise ValidationError(f"Campos de etapa desconhecidos: {', '.join(sorted(unknown))}.")
        action = str(data.get("action", "")).strip().lower()
        return cls(
            action=action,
            target_position_mm=(
                None if data.get("target_position_mm") is None
                else _finite(data["target_position_mm"], "target_position_mm")
            ),
            speed_mm_min=(
                None if data.get("speed_mm_min") is None
                else _finite(data["speed_mm_min"], "speed_mm_min")
            ),
            duration_s=(
                None if data.get("duration_s") is None
                else _finite(data["duration_s"], "duration_s")
            ),
            wait_after_s=_finite(data.get("wait_after_s", 0.0), "wait_after_s"),
            tolerance_mm=_finite(data.get("tolerance_mm", 0.1), "tolerance_mm"),
            max_duration_s=_finite(data.get("max_duration_s", 120.0), "max_duration_s"),
            force_limit_kn=(
                None if data.get("force_limit_kn") is None
                else _finite(data["force_limit_kn"], "force_limit_kn")
            ),
        )

    def validate(self, policy: StationPolicy, recipe_force_limit_kn: float) -> None:
        if self.action not in {"move", "hold", "return"}:
            raise ValidationError("A acao da etapa deve ser move, hold ou return.")
        if not 0 <= self.wait_after_s <= policy.max_step_s:
            raise ValidationError("A espera apos a etapa excede o limite local.")
        if self.tolerance_mm <= 0:
            raise ValidationError("A tolerancia deve ser maior que zero.")
        if not 0 < self.max_duration_s <= policy.max_step_s:
            raise ValidationError("O tempo maximo da etapa excede o limite local.")
        if self.action in {"move", "return"}:
            target = (
                policy.safe_return_position_mm
                if self.action == "return" and self.target_position_mm is None
                else self.target_position_mm
            )
            if target is None:
                raise ValidationError("Etapa de movimento exige posicao-alvo.")
            if not policy.position_min_mm <= target <= policy.position_max_mm:
                raise ValidationError("A posicao-alvo excede os limites locais.")
            if self.speed_mm_min is None or not 0 < self.speed_mm_min <= policy.max_speed_mm_min:
                raise ValidationError("A velocidade excede os limites locais.")
        if self.action == "hold":
            if self.duration_s is None or not 0 < self.duration_s <= policy.max_hold_s:
                raise ValidationError("A duracao de manutencao excede o limite local.")
            if self.duration_s > self.max_duration_s:
                raise ValidationError("A duracao nao pode exceder o tempo maximo da etapa.")
        if self.force_limit_kn is not None:
            if not 0 < self.force_limit_kn <= recipe_force_limit_kn:
                raise ValidationError("O limite de carga da etapa excede o da receita.")


@dataclass(frozen=True)
class Recipe:
    name: str
    force_limit_kn: float
    steps: tuple[RecipeStep, ...]
    wait_before_decompression_s: float = 0.0
    target_force_kn: float = 0.0
    load_profile: tuple[dict[str, float], ...] = ()

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Recipe":
        allowed = {
            "name",
            "force_limit_kn",
            "steps",
            "wait_before_decompression_s",
            "target_force_kn",
            "load_profile",
        }
        unknown = set(data) - allowed
        if unknown:
            raise ValidationError(f"Campos de receita desconhecidos: {', '.join(sorted(unknown))}.")
        raw_steps = data.get("steps")
        if not isinstance(raw_steps, list):
            raise ValidationError("steps deve ser uma lista.")
        if not all(isinstance(item, dict) for item in raw_steps):
            raise ValidationError("Cada etapa de steps deve ser um objeto.")
        raw_load_profile = data.get("load_profile", [])
        if not isinstance(raw_load_profile, list):
            raise ValidationError("load_profile deve ser uma lista.")
        load_profile: list[dict[str, float]] = []
        for item in raw_load_profile:
            if not isinstance(item, dict):
                raise ValidationError("Cada ponto de load_profile deve ser um objeto.")
            unknown_profile_fields = set(item) - {"time_s", "force_kn"}
            if unknown_profile_fields:
                raise ValidationError(
                    "Campos de load_profile desconhecidos: "
                    + ", ".join(sorted(unknown_profile_fields))
                    + "."
                )
            load_profile.append(
                {
                    "time_s": _finite(item.get("time_s"), "load_profile.time_s"),
                    "force_kn": _finite(item.get("force_kn"), "load_profile.force_kn"),
                }
            )
        return cls(
            name=str(data.get("name", "")).strip(),
            force_limit_kn=_finite(data.get("force_limit_kn"), "force_limit_kn"),
            steps=tuple(RecipeStep.from_dict(item) for item in raw_steps),
            wait_before_decompression_s=_finite(
                data.get("wait_before_decompression_s", 0.0),
                "wait_before_decompression_s",
            ),
            target_force_kn=_finite(
                data.get("target_force_kn", 0.0), "target_force_kn"
            ),
            load_profile=tuple(load_profile),
        )

    def validate(self, policy: StationPolicy) -> None:
        if not self.name:
            raise ValidationError("A receita deve ter um nome.")
        if not 0 < self.force_limit_kn <= policy.max_force_kn:
            raise ValidationError("O limite de carga da receita excede o limite local.")
        if not 0 <= self.wait_before_decompression_s <= policy.max_step_s:
            raise ValidationError("A espera antes da descompressao excede o limite local.")
        if not 0 <= self.target_force_kn <= self.force_limit_kn:
            raise ValidationError("A carga-alvo deve ficar entre zero e o limite da receita.")
        previous_time = -1.0
        for point in self.load_profile:
            point_time = point["time_s"]
            point_force = point["force_kn"]
            if point_time < 0 or point_time <= previous_time:
                raise ValidationError("Os tempos do perfil de carga devem ser crescentes.")
            if not 0 <= point_force <= self.force_limit_kn:
                raise ValidationError("O perfil de carga excede o limite da receita.")
            previous_time = point_time
        if not 1 <= len(self.steps) <= policy.max_recipe_steps:
            raise ValidationError("Quantidade de etapas fora do limite local.")
        for step in self.steps:
            step.validate(policy, self.force_limit_kn)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def digest(self) -> str:
        payload = json.dumps(self.as_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()
