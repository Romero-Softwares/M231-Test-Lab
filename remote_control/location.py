"""Validacao comum de localizacao para o inicio remoto de ensaios."""

from __future__ import annotations

from dataclasses import dataclass
import asyncio
import math
import os
import time
from typing import Any


class LocationValidationError(ValueError):
    """A localizacao nao atende aos requisitos do intertravamento remoto."""


@dataclass(frozen=True)
class LocationFix:
    latitude: float
    longitude: float
    accuracy_m: float
    captured_at: float
    mocked: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "latitude": self.latitude,
            "longitude": self.longitude,
            "accuracy_m": self.accuracy_m,
            "captured_at": self.captured_at,
            "mocked": self.mocked,
        }


def _number(value: Any, field: str) -> float:
    if isinstance(value, bool):
        raise LocationValidationError(f"{field} deve ser numerico.")
    try:
        result = float(value)
    except (TypeError, ValueError) as error:
        raise LocationValidationError(f"{field} deve ser numerico.") from error
    if not math.isfinite(result):
        raise LocationValidationError(f"{field} deve ser finito.")
    return result


def parse_location(value: Any, *, field: str = "location") -> LocationFix:
    if not isinstance(value, dict):
        raise LocationValidationError(f"{field} deve ser um objeto.")
    latitude = _number(value.get("latitude"), f"{field}.latitude")
    longitude = _number(value.get("longitude"), f"{field}.longitude")
    accuracy_m = _number(value.get("accuracy_m"), f"{field}.accuracy_m")
    captured_at = _number(value.get("captured_at"), f"{field}.captured_at")
    if not -90.0 <= latitude <= 90.0:
        raise LocationValidationError(f"{field}.latitude fora do intervalo valido.")
    if not -180.0 <= longitude <= 180.0:
        raise LocationValidationError(f"{field}.longitude fora do intervalo valido.")
    if accuracy_m <= 0:
        raise LocationValidationError(f"{field}.accuracy_m deve ser maior que zero.")
    if captured_at <= 0:
        raise LocationValidationError(f"{field}.captured_at invalido.")
    mocked = value.get("mocked", False)
    if not isinstance(mocked, bool):
        raise LocationValidationError(f"{field}.mocked deve ser booleano.")
    return LocationFix(latitude, longitude, accuracy_m, captured_at, mocked)


def distance_m(first: LocationFix, second: LocationFix) -> float:
    radius_m = 6_371_000.0
    lat1, lat2 = math.radians(first.latitude), math.radians(second.latitude)
    delta_lat = lat2 - lat1
    delta_lon = math.radians(second.longitude - first.longitude)
    haversine = (
        math.sin(delta_lat / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin(delta_lon / 2) ** 2
    )
    return 2 * radius_m * math.asin(min(1.0, math.sqrt(haversine)))


def validate_remote_start(
    app_location: Any,
    station_location: Any,
    *,
    radius_m: float = 150.0,
    max_age_s: float = 120.0,
    max_accuracy_m: float = 100.0,
    now: float | None = None,
) -> dict[str, Any]:
    """Valida uma posicao fresca do app contra a posicao confiavel da estacao."""

    app = parse_location(app_location, field="location")
    station = parse_location(station_location, field="station_location")
    if app.mocked:
        raise LocationValidationError("A localizacao do celular foi marcada como simulada.")
    if app.accuracy_m > max_accuracy_m:
        raise LocationValidationError(
            f"A precisao do celular ({app.accuracy_m:.0f} m) e insuficiente; "
            f"o limite e {max_accuracy_m:.0f} m."
        )
    reference_time = time.time() if now is None else now
    age_s = reference_time - app.captured_at
    if age_s < -30.0:
        raise LocationValidationError("O relogio do celular esta adiantado demais.")
    if age_s > max_age_s:
        raise LocationValidationError("A localizacao do celular esta desatualizada.")
    if radius_m <= 0 or max_age_s <= 0 or max_accuracy_m <= 0:
        raise ValueError("Politica de localizacao invalida.")
    measured_distance_m = distance_m(app, station)
    accepted_radius_m = radius_m + app.accuracy_m
    if measured_distance_m > accepted_radius_m:
        raise LocationValidationError(
            f"Celular fora da area autorizada ({measured_distance_m:.0f} m; "
            f"limite efetivo {accepted_radius_m:.0f} m)."
        )
    return {
        "verified": True,
        "distance_m": round(measured_distance_m, 1),
        "accuracy_m": round(app.accuracy_m, 1),
        "age_s": round(max(0.0, age_s), 1),
        "radius_m": radius_m,
    }


def station_location_from_environment() -> dict[str, Any] | None:
    """Le a coordenada legada configurada localmente na estacao.

    A estacao agora usa ``station_location_from_system`` por padrao. Esta
    funcao permanece apenas para compatibilidade com o broker central e com
    instalacoes antigas que ainda tenham as variaveis configuradas.
    """

    latitude = os.environ.get("M231_REMOTE_STATION_LATITUDE", "").strip()
    longitude = os.environ.get("M231_REMOTE_STATION_LONGITUDE", "").strip()
    if not latitude and not longitude:
        return None
    if not latitude or not longitude:
        raise ValueError(
            "Configure M231_REMOTE_STATION_LATITUDE e "
            "M231_REMOTE_STATION_LONGITUDE juntos."
        )
    return {
        "latitude": latitude,
        "longitude": longitude,
        "accuracy_m": os.environ.get("M231_REMOTE_STATION_ACCURACY_M", "1"),
        "captured_at": time.time(),
        "mocked": False,
    }


def station_location_from_system(*, timeout_s: float = 12.0) -> dict[str, Any] | None:
    """Obtem automaticamente a posicao da estacao pelo servico do Windows.

    O Windows combina GPS, Wi-Fi e outras fontes disponiveis. Se a API nao
    estiver instalada, a permissao for negada, o servico estiver desativado ou
    nao houver uma posicao com precisao, retorna ``None`` para manter o
    intertravamento fechado. Nenhuma coordenada e aceita de entrada manual.
    """

    if os.name != "nt":
        return None
    try:
        from winrt.windows.devices.geolocation import Geolocator
    except ImportError:
        return None

    async def read_position() -> dict[str, Any] | None:
        access = await Geolocator.request_access_async()
        access_name = getattr(access, "name", str(access)).upper().rsplit(".", 1)[-1]
        if access_name != "ALLOWED":
            return None
        locator = Geolocator()
        try:
            locator.desired_accuracy_in_meters = 50
        except (AttributeError, TypeError):
            pass
        position = await asyncio.wait_for(
            locator.get_geoposition_async(), timeout=timeout_s
        )
        coordinate = position.coordinate
        accuracy_m = float(getattr(coordinate, "accuracy", 0.0) or 0.0)
        latitude = getattr(coordinate, "latitude", None)
        longitude = getattr(coordinate, "longitude", None)
        if latitude is None or longitude is None:
            point = getattr(coordinate, "point", None)
            position_data = getattr(point, "position", None)
            latitude = getattr(position_data, "latitude", None)
            longitude = getattr(position_data, "longitude", None)
        if accuracy_m <= 0 or latitude is None or longitude is None:
            return None
        return {
            "latitude": float(latitude),
            "longitude": float(longitude),
            "accuracy_m": accuracy_m,
            "captured_at": time.time(),
            "mocked": False,
            "source": "windows_location_service",
        }

    try:
        return asyncio.run(read_position())
    except (
        ImportError,
        ModuleNotFoundError,
        OSError,
        RuntimeError,
        TimeoutError,
        TypeError,
        ValueError,
    ):
        return None


def location_policy_from_environment() -> dict[str, float]:
    def positive(name: str, default: float) -> float:
        value = _number(os.environ.get(name, default), name)
        if value <= 0:
            raise ValueError(f"{name} deve ser maior que zero.")
        return value

    return {
        "radius_m": positive("M231_REMOTE_GEOFENCE_RADIUS_M", 150.0),
        "max_age_s": positive("M231_REMOTE_LOCATION_MAX_AGE_S", 120.0),
        "max_accuracy_m": positive("M231_REMOTE_LOCATION_MAX_ACCURACY_M", 100.0),
    }
