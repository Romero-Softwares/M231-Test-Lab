"""Solicitacao e renderizacao do QR Code de vinculo da estacao."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from remote_control.identity import machine_credential, station_id
from remote_control.location import (
    station_location_from_environment,
    station_location_from_system,
)


_USER_AGENT = "M231Pro/1.0 (remote-pairing; +https://merotec.online)"
STATION_HEARTBEAT_INTERVAL_S = 2.0


def _post_json(url: str, authorization: str, body: dict[str, Any]) -> dict[str, Any]:
    request = Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {authorization}",
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": _USER_AGENT,
        },
        method="POST",
    )
    try:
        with urlopen(request, timeout=15) as response:
            result = json.loads(response.read())
    except HTTPError as error:
        detail = error.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Servidor recusou o pareamento ({error.code}): {detail}") from error
    if not isinstance(result, dict):
        raise RuntimeError("Resposta de pareamento invalida.")
    return result


def _get_json(url: str, authorization: str) -> dict[str, Any]:
    request = Request(
        url,
        headers={
            "Authorization": f"Bearer {authorization}",
            "Accept": "application/json",
            "User-Agent": _USER_AGENT,
        },
        method="GET",
    )
    try:
        with urlopen(request, timeout=15) as response:
            raw = response.read()
    except HTTPError as error:
        detail = error.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Servidor recusou a consulta ({error.code}): {detail}") from error
    if not raw:
        return {}
    try:
        result = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise RuntimeError("Resposta de consulta invalida.") from error
    if not isinstance(result, dict):
        raise RuntimeError("Resposta de consulta invalida.")
    return result


def request_pairing(
    api_base_url: str,
    *,
    public_station_id: str,
    authorization: str,
    status: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Registra a presenca da estacao e obtem um QR descartavel do servidor."""

    station_url = f"{api_base_url.rstrip('/')}/stations/{public_station_id}"
    if authorization.startswith("m231d1."):
        _post_json(f"{station_url}/enroll", authorization, {})
    send_station_heartbeat(
        api_base_url,
        public_station_id=public_station_id,
        authorization=authorization,
        status=status,
    )
    return _post_json(f"{station_url}/pairing", authorization, {})


def send_station_heartbeat(
    api_base_url: str,
    *,
    public_station_id: str,
    authorization: str,
    status: dict[str, Any] | None = None,
    include_system_location: bool = True,
) -> dict[str, Any]:
    """Atualiza a presenÃ§a da estaÃ§Ã£o sem abrir uma nova janela de QR."""

    station_url = f"{api_base_url.rstrip('/')}/stations/{public_station_id}"
    heartbeat_status = dict(status or {"state": "standby"})
    if include_system_location:
        configured_location = station_location_from_system()
        if configured_location is None:
            configured_location = station_location_from_environment()
        if configured_location is not None:
            heartbeat_status["location"] = configured_location
    return _post_json(
        f"{station_url}/heartbeat",
        authorization,
        {"status": heartbeat_status},
    )


def fetch_station_command(
    api_base_url: str,
    *,
    public_station_id: str,
    authorization: str,
) -> dict[str, Any]:
    """Busca um comando pendente; resposta vazia significa que a fila está vazia."""

    station_url = f"{api_base_url.rstrip('/')}/stations/{public_station_id}"
    return _get_json(f"{station_url}/commands/next", authorization)


def complete_station_command(
    api_base_url: str,
    *,
    public_station_id: str,
    authorization: str,
    command_id: str,
    response: dict[str, Any],
    status: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Publica o resultado de um comando consumido pela estação."""

    station_url = f"{api_base_url.rstrip('/')}/stations/{public_station_id}"
    body: dict[str, Any] = {"response": response}
    if status is not None:
        body["status"] = status
    return _post_json(
        f"{station_url}/commands/{command_id}/result",
        authorization,
        body,
    )


def render_qr_png(pairing_uri: str, destination: Path) -> Path:
    """Grava o QR Code que sera exibido na configuracao local inicial."""

    try:
        import qrcode
    except ImportError as error:
        raise RuntimeError("Instale a dependencia qrcode[pil] para gerar o QR Code.") from error
    destination.parent.mkdir(parents=True, exist_ok=True)
    image = qrcode.make(pairing_uri)
    image.save(destination)
    return destination


def main() -> None:
    parser = argparse.ArgumentParser(description="Gera o QR Code de vinculo do M231Pro")
    parser.add_argument("--server", required=True, help="Ex.: https://merotec.online/api/m231-remote/v1")
    parser.add_argument("--output", default="m231-pairing.png")
    arguments = parser.parse_args()

    public_station_id = station_id()
    legacy_token = os.environ.get("M231_REMOTE_STATION_TOKEN", "").strip()
    # O pareamento normal usa somente a credencial derivada da identidade fixa
    # desta máquina. Nenhum segredo compartilhado precisa ser configurado no PC.
    authorization = legacy_token or machine_credential()
    result = request_pairing(
        arguments.server,
        public_station_id=public_station_id,
        authorization=authorization,
    )
    destination = render_qr_png(result["pairing_uri"], Path(arguments.output))
    print(json.dumps({"station_id": public_station_id, "qr_code": str(destination)}, ensure_ascii=False))


if __name__ == "__main__":
    main()
