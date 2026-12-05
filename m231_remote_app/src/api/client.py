"""Cliente HTTP e modelo de pareamento do aplicativo móvel M231Pro."""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlparse
from urllib.request import Request, urlopen


DEFAULT_API_BASE = "https://merotec.online/api/m231-remote/v1"


class RemoteApiError(RuntimeError):
    """Erro de comunicacao ou validacao retornado pela API remota."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        match = re.search(r"\((\d{3})\)", message)
        self.status_code = status_code or (int(match.group(1)) if match else None)
    """Erro de comunicação ou de validação retornado pela API remota."""


def request_json(
    method: str,
    url: str,
    *,
    body: dict[str, Any] | None = None,
    access_token: str = "",
    session_token: str = "",
) -> dict[str, Any]:
    """Executa uma requisição JSON sem depender de arquivos ou módulos do PC."""

    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": "M231Pro-Remote-App/0.2",
    }
    if access_token:
        headers["Authorization"] = f"Bearer {access_token}"
    if session_token:
        headers["X-Session-Token"] = session_token

    request = Request(
        url,
        data=json.dumps(body).encode("utf-8") if body is not None else None,
        headers=headers,
        method=method,
    )
    try:
        with urlopen(request, timeout=15) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except HTTPError as error:
        try:
            detail = json.loads(error.read().decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            detail = {"detail": error.reason}
        message = detail.get("detail") if isinstance(detail, dict) else detail
        if isinstance(message, dict):
            message = message.get("message", message)
        raise RemoteApiError(
            f"Servidor recusou a operação ({error.code}): {message}"
        ) from error
    except (TimeoutError, URLError, OSError, json.JSONDecodeError) as error:
        raise RemoteApiError(f"Não foi possível comunicar com o servidor: {error}") from error

    if not isinstance(payload, dict):
        raise RemoteApiError("O servidor devolveu uma resposta inválida.")
    return payload


def parse_pairing_uri(value: str) -> dict[str, str]:
    """Valida e extrai um QR descartável ``m231pro://pair``."""

    parsed = urlparse(value.strip())
    if parsed.scheme.lower() != "m231pro" or parsed.netloc.lower() != "pair":
        raise ValueError("Este QR Code não pertence ao M231Pro.")
    query = parse_qs(parsed.query, strict_parsing=True)

    def required(name: str) -> str:
        result = query.get(name, [""])[0].strip()
        if not result:
            raise ValueError(f"QR Code sem o campo obrigatório: {name}.")
        return result

    return {
        "station_id": required("station_id"),
        "pairing_id": required("pairing_id"),
        "pairing_code": required("code"),
        "api_base": query.get("api", [DEFAULT_API_BASE])[0].rstrip("/"),
    }


@dataclass
class Pairing:
    api_base: str
    station_id: str
    access_token: str
    controller_id: str
    operator: str


class RemoteApi:
    """Operações remotas autenticadas para uma única estação pareada."""

    def __init__(self, pairing: Pairing):
        self.pairing = pairing

    def _url(self, path: str) -> str:
        return f"{self.pairing.api_base}/stations/{self.pairing.station_id}{path}"

    def status(self) -> dict[str, Any]:
        return request_json("GET", self._url(""), access_token=self.pairing.access_token)

    def acquire(self) -> dict[str, Any]:
        return request_json(
            "POST",
            self._url("/session/acquire"),
            body={
                "controller_id": self.pairing.controller_id,
                "operator": self.pairing.operator,
            },
            access_token=self.pairing.access_token,
        )

    def release(self, session_token: str) -> dict[str, Any]:
        return request_json(
            "POST",
            self._url("/session/release"),
            access_token=self.pairing.access_token,
            session_token=session_token,
        )

    def heartbeat(self, session_token: str) -> dict[str, Any]:
        return request_json(
            "POST",
            self._url("/session/heartbeat"),
            access_token=self.pairing.access_token,
            session_token=session_token,
        )

    def submit(self, session_token: str, action: str, payload: dict[str, Any]) -> str:
        result = request_json(
            "POST",
            self._url("/commands"),
            body={"action": action, "payload": payload},
            access_token=self.pairing.access_token,
            session_token=session_token,
        )
        command_id = str(result.get("command_id", ""))
        if not command_id:
            raise RemoteApiError("O servidor não retornou o identificador do comando.")
        return command_id

    def command_result(self, session_token: str, command_id: str) -> dict[str, Any]:
        return request_json(
            "GET",
            self._url(f"/commands/{command_id}"),
            access_token=self.pairing.access_token,
            session_token=session_token,
        )


async def wait_command(
    api: RemoteApi,
    session_token: str,
    command_id: str,
) -> dict[str, Any]:
    for _ in range(40):
        result = await asyncio.to_thread(api.command_result, session_token, command_id)
        if result.get("completed"):
            response = result.get("response")
            return response if isinstance(response, dict) else result
        await asyncio.sleep(0.5)
    raise RemoteApiError("A estação não respondeu ao comando dentro do tempo esperado.")
