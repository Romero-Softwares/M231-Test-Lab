"""Identidade estavel e credencial derivada da estacao M231Pro."""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
from pathlib import Path
import secrets


def _default_fallback_path() -> Path:
    common_data = os.environ.get("PROGRAMDATA") or os.environ.get("LOCALAPPDATA")
    if common_data:
        return Path(common_data) / "Merotec" / "M231Pro" / "station-id"
    return Path.home() / ".merotec" / "m231pro-station-id"


def _windows_machine_guid() -> str:
    if os.name != "nt":
        return ""
    try:
        import winreg

        access = winreg.KEY_READ
        if hasattr(winreg, "KEY_WOW64_64KEY"):
            access |= winreg.KEY_WOW64_64KEY
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Microsoft\Cryptography",
            0,
            access,
        ) as key:
            value, _kind = winreg.QueryValueEx(key, "MachineGuid")
            return str(value).strip()
    except (OSError, ImportError):
        return ""


def _linux_machine_id() -> str:
    for candidate in (Path("/etc/machine-id"), Path("/var/lib/dbus/machine-id")):
        try:
            value = candidate.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if value:
            return value
    return ""


def fixed_machine_id(fallback_path: Path | None = None) -> str:
    """Le a identidade fixa do SO ou cria uma identidade persistente de fallback.

    O valor bruto e usado somente localmente e nunca deve ser enviado ao servidor
    nem inserido no QR Code.
    """

    configured = os.environ.get("M231_MACHINE_ID", "").strip()
    if configured:
        return configured
    system_value = _windows_machine_guid() or _linux_machine_id()
    if system_value:
        return system_value

    target = fallback_path or _default_fallback_path()
    try:
        existing = target.read_text(encoding="ascii").strip()
    except OSError:
        existing = ""
    if existing:
        return existing
    generated = secrets.token_hex(32)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(generated, encoding="ascii")
    return generated


def station_id(machine_id: str | None = None) -> str:
    """Retorna um identificador publico estavel sem revelar o ID bruto do PC."""

    raw = machine_id if machine_id is not None else fixed_machine_id()
    digest = hashlib.sha256(f"m231-station-id-v1:{raw}".encode("utf-8")).hexdigest()
    return f"M231-{digest[:20].upper()}"


def machine_credential(machine_id: str | None = None) -> str:
    """Cria a credencial fixa da estacao sem expor o identificador bruto.

    O servidor guarda somente o hash desta credencial no primeiro cadastro.
    Assim, a estacao nao precisa receber nem compartilhar o segredo mestre do
    servidor para conseguir exibir o primeiro QR Code.
    """

    raw = machine_id if machine_id is not None else fixed_machine_id()
    digest = hashlib.sha256(f"m231-station-device-auth-v1:{raw}".encode("utf-8")).digest()
    return "m231d1." + base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def station_credential(station_secret: str, public_station_id: str) -> str:
    """Autoriza a identidade fixa com um segredo que permanece fora do QR."""

    if len(station_secret) < 24:
        raise ValueError("M231_REMOTE_STATION_SECRET deve ter pelo menos 24 caracteres.")
    digest = hmac.new(
        station_secret.encode("utf-8"),
        f"m231-station-auth-v1:{public_station_id}".encode("utf-8"),
        hashlib.sha256,
    ).digest()
    return "m231s1." + base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
