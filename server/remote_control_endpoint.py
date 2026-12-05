"""API central de delegacao do controle remoto do M231Pro.

O servidor nao executa receitas e nao acessa hardware. Ele autentica o app e
o agente da estacao, garante uma sessao de operador por estacao e entrega os
comandos para o processo M231Pro local.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlencode
from uuid import uuid4

from fastapi import APIRouter, FastAPI, Header, HTTPException, Request, status
from fastapi.responses import JSONResponse
from starlette.types import Message, Receive, Scope, Send

from remote_control.location import (
    LocationValidationError,
    location_policy_from_environment,
    parse_location,
    station_location_from_environment,
    validate_remote_start,
)


_STATION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{2,63}$")
_ALLOWED_ACTIONS = {
    "status",
    "validate_recipe",
    "prepare_run",
    "start",
    "pause",
    "resume",
    "cancel",
    "stop",
    "release_session",
}
_ACTIVE_STATES = {"countdown", "running", "paused"}
_PAIRING_TTL_S = 300.0
_APP_AUTH_TTL_S = 30 * 24 * 60 * 60


class _RemoteApiContentLengthMiddleware:
    """Evita tamanho declarado obsoleto quando o proxy altera a resposta.

    Alguns hosts FastAPI aplicam uma camada de resposta depois da rota e
    podem transformar o JSON (por exemplo, ao adicionar cabeçalhos ou
    compressao) sem recalcular ``Content-Length``. O Uvicorn encerra a
    conexao quando o corpo final fica maior que o valor original. Para a API
    remota, deixar o servidor HTTP enquadrar a resposta por chunks e mais
    seguro e preserva o JSON integral da receita.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http" or not str(scope.get("path", "")).startswith(
            "/api/m231-remote/"
        ):
            await self.app(scope, receive, send)
            return

        response_start: Message | None = None
        response_body: list[bytes] = []

        async def collect(message: Message) -> None:
            nonlocal response_start
            message_type = message.get("type")
            if message_type == "http.response.start":
                response_start = message
                return
            if message_type == "http.response.body":
                response_body.append(bytes(message.get("body", b"")))
                if not message.get("more_body", False):
                    if response_start is None:
                        raise RuntimeError("Resposta HTTP remota sem cabecalho inicial.")
                    body = b"".join(response_body)
                    status_code = int(response_start.get("status", 200))
                    headers = [
                        (name, value)
                        for name, value in response_start.get("headers", [])
                        if name.lower() not in {b"content-length", b"transfer-encoding"}
                    ]
                    if status_code not in {204, 304} and scope.get("method") != "HEAD":
                        headers.append((b"content-length", str(len(body)).encode("ascii")))
                    await send({**response_start, "headers": headers})
                    await send(
                        {
                            "type": "http.response.body",
                            "body": body if status_code not in {204, 304} else b"",
                        }
                    )
                return
            await send(message)

        await self.app(scope, receive, collect)


class StationCredentialRegistry:
    """Cadastro persistente das credenciais da estacao e dos apps vinculados."""

    def __init__(self, database: str | Path) -> None:
        self._lock = threading.RLock()
        self._closed = False
        if str(database) != ":memory:":
            Path(database).parent.mkdir(parents=True, exist_ok=True)
        self._connection = sqlite3.connect(str(database), check_same_thread=False)
        with self._connection:
            self._connection.execute(
                """
                CREATE TABLE IF NOT EXISTS remote_station_credentials (
                    station_id TEXT PRIMARY KEY,
                    credential_digest BLOB NOT NULL,
                    created_at REAL NOT NULL,
                    last_seen REAL NOT NULL
                )
                """
            )
            self._connection.execute(
                """
                CREATE TABLE IF NOT EXISTS remote_app_credentials (
                    token_digest BLOB PRIMARY KEY,
                    station_id TEXT NOT NULL,
                    controller_id TEXT NOT NULL,
                    operator TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL
                )
                """
            )

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._connection.close()
                self._closed = True

    @staticmethod
    def _digest(credential: str) -> bytes:
        return hashlib.sha256(credential.encode("utf-8")).digest()

    def enroll(self, station_id: str, credential: str) -> bool:
        if not _STATION_ID.fullmatch(station_id):
            raise HTTPException(status_code=422, detail="station_id invalido.")
        if not credential.startswith("m231d1.") or len(credential) < 40:
            raise HTTPException(status_code=401, detail="Credencial local da estacao invalida.")
        digest = self._digest(credential)
        now = time.time()
        with self._lock, self._connection:
            row = self._connection.execute(
                "SELECT credential_digest FROM remote_station_credentials WHERE station_id = ?",
                (station_id,),
            ).fetchone()
            if row is None:
                self._connection.execute(
                    "INSERT INTO remote_station_credentials VALUES (?, ?, ?, ?)",
                    (station_id, digest, now, now),
                )
                return True
            if not secrets.compare_digest(bytes(row[0]), digest):
                raise HTTPException(
                    status_code=409,
                    detail="Esta estacao ja possui outra credencial cadastrada.",
                )
            self._connection.execute(
                "UPDATE remote_station_credentials SET last_seen = ? WHERE station_id = ?",
                (now, station_id),
            )
            return False

    def verify(self, station_id: str, credential: str) -> bool:
        if not credential:
            return False
        with self._lock:
            row = self._connection.execute(
                "SELECT credential_digest FROM remote_station_credentials WHERE station_id = ?",
                (station_id,),
            ).fetchone()
        return row is not None and secrets.compare_digest(bytes(row[0]), self._digest(credential))

    def issue_app_credential(
        self,
        station_id: str,
        controller_id: str,
        operator: str,
        ttl_s: float = _APP_AUTH_TTL_S,
    ) -> tuple[str, int]:
        """Cria um token aleatorio vinculado a estacao sem depender de segredo externo."""

        if not _STATION_ID.fullmatch(station_id):
            raise HTTPException(status_code=422, detail="station_id invalido.")
        now = time.time()
        expires_at = int(now + ttl_s)
        credential = "m231a1." + secrets.token_urlsafe(32)
        with self._lock, self._connection:
            self._connection.execute(
                "DELETE FROM remote_app_credentials WHERE expires_at < ?",
                (now,),
            )
            self._connection.execute(
                "INSERT INTO remote_app_credentials VALUES (?, ?, ?, ?, ?, ?)",
                (
                    self._digest(credential),
                    station_id,
                    controller_id,
                    operator,
                    now,
                    expires_at,
                ),
            )
        return credential, expires_at

    def verify_app_credential(self, station_id: str, credential: str) -> bool:
        if not credential.startswith("m231a1."):
            return False
        digest = self._digest(credential)
        now = time.time()
        with self._lock, self._connection:
            row = self._connection.execute(
                """
                SELECT station_id, expires_at
                FROM remote_app_credentials
                WHERE token_digest = ?
                """,
                (digest,),
            ).fetchone()
            if row is None:
                return False
            valid = row[0] == station_id and float(row[1]) >= now
            if float(row[1]) < now:
                self._connection.execute(
                    "DELETE FROM remote_app_credentials WHERE token_digest = ?",
                    (digest,),
                )
            return valid


def derive_station_credential(station_secret: str, station_id: str) -> str:
    """Deriva uma credencial por estacao sem transmitir o segredo mestre."""

    digest = hmac.new(
        station_secret.encode("utf-8"),
        f"m231-station-auth-v1:{station_id}".encode("utf-8"),
        hashlib.sha256,
    ).digest()
    return "m231s1." + base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


@dataclass
class _Command:
    command_id: str
    action: str
    payload: dict[str, Any]
    controller_id: str
    operator: str
    created_at: float
    delivered_at: float = 0.0
    attempts: int = 0
    completed: bool = False
    response: dict[str, Any] | None = None

    def public(self) -> dict[str, Any]:
        return {
            "command_id": self.command_id,
            "action": self.action,
            "payload": self.payload,
            "controller_id": self.controller_id,
            "operator": self.operator,
            "created_at": self.created_at,
            "attempt": self.attempts,
        }


@dataclass
class _Station:
    last_seen: float = 0.0
    status: dict[str, Any] = field(default_factory=dict)
    session_token: str = ""
    session_seen: float = 0.0
    controller_id: str = ""
    operator: str = ""
    location: dict[str, Any] | None = None
    commands: dict[str, _Command] = field(default_factory=dict)
    order: list[str] = field(default_factory=list)


@dataclass
class _PairingTicket:
    station_id: str
    code_digest: bytes
    expires_at: float


class RemoteControlBroker:
    """Fila segura em memoria entre aplicativo e agente local da estacao."""

    def __init__(
        self,
        *,
        station_timeout_s: float = 30.0,
        session_timeout_s: float = 90.0,
        delivery_lease_s: float = 5.0,
        max_pending_commands: int = 32,
        station_location: dict[str, Any] | None = None,
        location_radius_m: float = 150.0,
        location_max_age_s: float = 120.0,
        location_max_accuracy_m: float = 100.0,
    ) -> None:
        self.station_timeout_s = station_timeout_s
        self.session_timeout_s = session_timeout_s
        self.delivery_lease_s = delivery_lease_s
        self.max_pending_commands = max_pending_commands
        self.station_location = station_location
        self.location_radius_m = float(location_radius_m)
        self.location_max_age_s = float(location_max_age_s)
        self.location_max_accuracy_m = float(location_max_accuracy_m)
        if self.location_radius_m <= 0 or self.location_max_age_s <= 0 or self.location_max_accuracy_m <= 0:
            raise ValueError("Politica de localizacao invalida.")
        self._lock = threading.RLock()
        self._stations: dict[str, _Station] = {}
        self._pairing_tickets: dict[str, _PairingTicket] = {}

    def _station(self, station_id: str) -> _Station:
        if not _STATION_ID.fullmatch(station_id):
            raise HTTPException(status_code=422, detail="station_id invalido.")
        return self._stations.setdefault(
            station_id,
            _Station(
                location=(dict(self.station_location) if self.station_location is not None else None)
            ),
        )

    def heartbeat(self, station_id: str, station_status: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            station = self._station(station_id)
            if station_status.get("location") is not None:
                try:
                    station.location = parse_location(
                        station_status["location"], field="status.location"
                    ).as_dict()
                except LocationValidationError as error:
                    raise HTTPException(status_code=422, detail=str(error)) from error
            station.last_seen = time.time()
            next_status = dict(station_status)
            # Heartbeats parciais (por exemplo, o publicado durante o
            # pareamento) nao podem apagar a receita ja sincronizada. A
            # estacao envia recipe=None explicitamente quando nao ha receita,
            # portanto a remocao intencional continua funcionando.
            for field in ("recipe", "recipe_digest"):
                if field not in next_status and field in station.status:
                    next_status[field] = station.status[field]
            station.status = next_status
            return {
                "ok": True,
                "server_time": station.last_seen,
                "station_id": station_id,
                "status": dict(station.status),
                "recipe": station.status.get("recipe"),
                "recipe_digest": station.status.get("recipe_digest"),
            }

    def station_status(self, station_id: str) -> dict[str, Any]:
        with self._lock:
            station = self._station(station_id)
            online = time.time() - station.last_seen <= self.station_timeout_s
            result = {
                "station_id": station_id,
                "online": online,
                "last_seen": station.last_seen or None,
                "status": station.status,
                "location_guard": {
                    "configured": station.location is not None,
                    "radius_m": self.location_radius_m,
                    "max_age_s": self.location_max_age_s,
                    "max_accuracy_m": self.location_max_accuracy_m,
                },
                "controller_id": station.controller_id or None,
                "operator": station.operator or None,
            }
            result["recipe"] = station.status.get("recipe")
            result["recipe_digest"] = station.status.get("recipe_digest")
            return result

    def create_pairing(self, station_id: str, ttl_s: float = _PAIRING_TTL_S) -> dict[str, Any]:
        with self._lock:
            station = self._station(station_id)
            now = time.time()
            if now - station.last_seen > self.station_timeout_s:
                raise HTTPException(status_code=409, detail="Estacao desconectada do servidor.")
            pairing_id = uuid4().hex
            pairing_code = secrets.token_urlsafe(24)
            self._pairing_tickets[pairing_id] = _PairingTicket(
                station_id=station_id,
                code_digest=hashlib.sha256(pairing_code.encode("utf-8")).digest(),
                expires_at=now + ttl_s,
            )
            return {
                "pairing_id": pairing_id,
                "pairing_code": pairing_code,
                "expires_at": now + ttl_s,
                "expires_in_s": ttl_s,
            }

    def consume_pairing(self, station_id: str, pairing_id: str, pairing_code: str) -> None:
        with self._lock:
            ticket = self._pairing_tickets.get(pairing_id)
            supplied_digest = hashlib.sha256(pairing_code.encode("utf-8")).digest()
            if (
                ticket is None
                or ticket.station_id != station_id
                or ticket.expires_at < time.time()
                or not secrets.compare_digest(ticket.code_digest, supplied_digest)
            ):
                raise HTTPException(status_code=401, detail="QR Code invalido, expirado ou ja utilizado.")
            del self._pairing_tickets[pairing_id]

    def acquire(self, station_id: str, controller_id: str, operator: str) -> dict[str, Any]:
        controller_id = controller_id.strip()
        operator = operator.strip()
        if not controller_id or not operator:
            raise HTTPException(status_code=422, detail="controller_id e operator sao obrigatorios.")
        with self._lock:
            station = self._station(station_id)
            now = time.time()
            if now - station.last_seen > self.station_timeout_s:
                raise HTTPException(status_code=409, detail="Estacao desconectada do servidor.")
            if station.session_token and now - station.session_seen <= self.session_timeout_s:
                if station.controller_id == controller_id and station.operator == operator:
                    station.session_seen = now
                    return {
                        "session_token": station.session_token,
                        "station_id": station_id,
                        "controller_id": controller_id,
                        "operator": operator,
                        "expires_in_s": self.session_timeout_s,
                    }
                raise HTTPException(status_code=409, detail="A estacao ja possui um controlador exclusivo.")
            station.session_token = secrets.token_urlsafe(32)
            station.session_seen = now
            station.controller_id = controller_id
            station.operator = operator
            return {
                "session_token": station.session_token,
                "station_id": station_id,
                "controller_id": controller_id,
                "operator": operator,
                "expires_in_s": self.session_timeout_s,
            }

    def require_session(self, station_id: str, token: str) -> _Station:
        station = self._station(station_id)
        now = time.time()
        if now - station.session_seen > self.session_timeout_s:
            station.session_token = ""
            station.controller_id = ""
            station.operator = ""
        if not token or not station.session_token or not secrets.compare_digest(token, station.session_token):
            raise HTTPException(status_code=401, detail="Sessao de controle invalida ou expirada.")
        station.session_seen = now
        return station

    def session_heartbeat(self, station_id: str, token: str) -> dict[str, Any]:
        with self._lock:
            station = self.require_session(station_id, token)
            return {"ok": True, "station_online": time.time() - station.last_seen <= self.station_timeout_s}

    def enqueue(
        self,
        station_id: str,
        token: str,
        action: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        if action not in _ALLOWED_ACTIONS:
            raise HTTPException(status_code=422, detail="Acao remota desconhecida.")
        with self._lock:
            station = self.require_session(station_id, token)
            command_payload = dict(payload)
            if action == "start":
                if station.location is None:
                    raise HTTPException(
                        status_code=409,
                        detail="Intertravamento de localizacao: a estacao nao possui coordenada configurada.",
                    )
                try:
                    location_result = validate_remote_start(
                        command_payload.get("location"),
                        station.location,
                        radius_m=self.location_radius_m,
                        max_age_s=self.location_max_age_s,
                        max_accuracy_m=self.location_max_accuracy_m,
                    )
                except (LocationValidationError, ValueError) as error:
                    raise HTTPException(
                        status_code=409,
                        detail=f"Intertravamento de localizacao: {error}",
                    ) from error
                command_payload.pop("location", None)
                command_payload["location_verification"] = location_result
            pending = sum(not command.completed for command in station.commands.values())
            if pending >= self.max_pending_commands:
                raise HTTPException(status_code=429, detail="Fila de comandos da estacao cheia.")
            command = _Command(
                command_id=uuid4().hex,
                action=action,
                payload=command_payload,
                controller_id=station.controller_id,
                operator=station.operator,
                created_at=time.time(),
            )
            station.commands[command.command_id] = command
            station.order.append(command.command_id)
            return {"accepted": True, "command_id": command.command_id, "action": action}

    def next_command(self, station_id: str) -> dict[str, Any] | None:
        with self._lock:
            station = self._station(station_id)
            station.last_seen = time.time()
            now = time.time()
            for command_id in station.order:
                command = station.commands[command_id]
                if command.completed:
                    continue
                if command.delivered_at and now - command.delivered_at < self.delivery_lease_s:
                    continue
                command.delivered_at = now
                command.attempts += 1
                return command.public()
            return None

    def complete(
        self,
        station_id: str,
        command_id: str,
        response: dict[str, Any],
        station_status: dict[str, Any] | None,
    ) -> dict[str, Any]:
        with self._lock:
            station = self._station(station_id)
            station.last_seen = time.time()
            command = station.commands.get(command_id)
            if command is None:
                raise HTTPException(status_code=404, detail="Comando inexistente.")
            command.completed = True
            command.response = dict(response)
            if station_status is not None:
                station.status = dict(station_status)
            return {"ok": True}

    def command_result(self, station_id: str, token: str, command_id: str) -> tuple[int, dict[str, Any]]:
        with self._lock:
            station = self.require_session(station_id, token)
            command = station.commands.get(command_id)
            if command is None:
                raise HTTPException(status_code=404, detail="Comando inexistente.")
            if not command.completed:
                return status.HTTP_202_ACCEPTED, {
                    "completed": False,
                    "command_id": command_id,
                    "action": command.action,
                }
            return status.HTTP_200_OK, {
                "completed": True,
                "command_id": command_id,
                "action": command.action,
                "response": command.response,
            }

    def release(self, station_id: str, token: str) -> dict[str, Any]:
        with self._lock:
            station = self.require_session(station_id, token)
            state = str(station.status.get("state", "")).lower()
            if state in _ACTIVE_STATES:
                raise HTTPException(status_code=409, detail="Nao e permitido liberar a sessao durante um ensaio.")
            station.session_token = ""
            station.session_seen = 0.0
            station.controller_id = ""
            station.operator = ""
            return {"ok": True}


def install_remote_control_api(
    app: FastAPI,
    *,
    api_token: str | None = None,
    app_token: str | None = None,
    station_token: str | None = None,
    station_secret: str | None = None,
    public_base_url: str | None = None,
    broker: RemoteControlBroker | None = None,
    station_registry: StationCredentialRegistry | None = None,
) -> RemoteControlBroker:
    """Registra a API em ``/api/m231-remote/v1`` no servidor existente."""

    # api_token existe apenas para injecao simples em testes. Em producao,
    # credenciais distintas impedem que um app se passe pelo agente local.
    configured_app_token = (
        app_token
        if app_token is not None
        else api_token
        if api_token is not None
        else os.environ.get("M231_REMOTE_APP_TOKEN", "")
    )
    configured_station_token = (
        station_token
        if station_token is not None
        else api_token
        if api_token is not None
        else os.environ.get("M231_REMOTE_STATION_TOKEN", "")
    )
    configured_station_secret = (
        station_secret if station_secret is not None else os.environ.get("M231_REMOTE_STATION_SECRET", "")
    )
    configured_public_url = (
        public_base_url
        if public_base_url is not None
        else os.environ.get("M231_REMOTE_PUBLIC_URL", "")
    ).rstrip("/")
    if broker is None:
        location_policy = location_policy_from_environment()
        remote_broker = RemoteControlBroker(
            station_location=station_location_from_environment(),
            location_radius_m=location_policy["radius_m"],
            location_max_age_s=location_policy["max_age_s"],
            location_max_accuracy_m=location_policy["max_accuracy_m"],
        )
    else:
        remote_broker = broker
    credential_registry = station_registry or StationCredentialRegistry(
        Path(__file__).resolve().parent / "data" / "m231-remote-stations.sqlite3"
    )
    router = APIRouter(prefix="/api/m231-remote/v1", tags=["M231 remote control"])

    def bearer_token(request: Request) -> str:
        header = request.headers.get("Authorization", "")
        return header[7:] if header.startswith("Bearer ") else ""

    def authenticate_app(request: Request, station_id: str) -> None:
        supplied = bearer_token(request)
        legacy_valid = bool(configured_app_token) and secrets.compare_digest(
            supplied, configured_app_token
        )
        paired_valid = credential_registry.verify_app_credential(station_id, supplied)
        if not legacy_valid and not paired_valid:
            raise HTTPException(status_code=401, detail="App nao vinculado a esta estacao.")

    def authenticate_station(request: Request, station_id: str) -> None:
        supplied = bearer_token(request)
        expected_derived = (
            derive_station_credential(configured_station_secret, station_id)
            if len(configured_station_secret) >= 24
            else ""
        )
        legacy_valid = bool(configured_station_token) and secrets.compare_digest(
            supplied, configured_station_token
        )
        derived_valid = bool(expected_derived) and secrets.compare_digest(supplied, expected_derived)
        device_valid = credential_registry.verify(station_id, supplied)
        if not legacy_valid and not derived_valid and not device_valid:
            raise HTTPException(status_code=401, detail="Credencial da estacao invalida.")

    @router.get("/health")
    def health() -> dict[str, Any]:
        return {
            "ok": True,
            "service": "m231-remote-control",
            "configured": True,
            "mode": "delegation-only",
            "pairing": "qr-one-time",
            "station_enrollment": "machine-bound-tofu",
        }

    @router.post("/stations/{station_id}/enroll")
    def enroll_station(station_id: str, request: Request) -> dict[str, Any]:
        created = credential_registry.enroll(station_id, bearer_token(request))
        return {"ok": True, "station_id": station_id, "created": created}

    @router.post("/stations/{station_id}/heartbeat")
    async def station_heartbeat(station_id: str, request: Request) -> dict[str, Any]:
        authenticate_station(request, station_id)
        body = await request.json()
        station_status = body.get("status", {}) if isinstance(body, dict) else {}
        if not isinstance(station_status, dict):
            raise HTTPException(status_code=422, detail="status deve ser um objeto.")
        return remote_broker.heartbeat(station_id, station_status)

    @router.get("/stations/{station_id}")
    def get_station(station_id: str, request: Request) -> dict[str, Any]:
        authenticate_app(request, station_id)
        return remote_broker.station_status(station_id)

    @router.post("/stations/{station_id}/pairing")
    def create_pairing(station_id: str, request: Request) -> dict[str, Any]:
        authenticate_station(request, station_id)
        ticket = remote_broker.create_pairing(station_id)
        query = urlencode(
            {
                "station_id": station_id,
                "pairing_id": ticket["pairing_id"],
                "code": ticket["pairing_code"],
                **({"api": configured_public_url} if configured_public_url else {}),
            }
        )
        return {**ticket, "station_id": station_id, "pairing_uri": f"m231pro://pair?{query}"}

    @router.post("/pairing/claim")
    async def claim_pairing(request: Request) -> dict[str, Any]:
        body = await request.json()
        if not isinstance(body, dict):
            raise HTTPException(status_code=422, detail="O corpo JSON deve ser um objeto.")
        station_id = str(body.get("station_id", ""))
        controller_id = str(body.get("controller_id", "")).strip()
        operator = str(body.get("operator", "")).strip()
        if not controller_id or not operator:
            raise HTTPException(status_code=422, detail="controller_id e operator sao obrigatorios.")
        remote_broker.consume_pairing(
            station_id,
            str(body.get("pairing_id", "")),
            str(body.get("pairing_code", body.get("code", ""))),
        )
        credential, expires_at = credential_registry.issue_app_credential(
            station_id, controller_id, operator
        )
        return {
            "station_id": station_id,
            "access_token": credential,
            "token_type": "Bearer",
            "expires_at": expires_at,
            "expires_in_s": _APP_AUTH_TTL_S,
        }

    @router.post("/stations/{station_id}/session/acquire")
    async def acquire_session(station_id: str, request: Request) -> dict[str, Any]:
        authenticate_app(request, station_id)
        body = await request.json()
        if not isinstance(body, dict):
            raise HTTPException(status_code=422, detail="O corpo JSON deve ser um objeto.")
        return remote_broker.acquire(
            station_id,
            str(body.get("controller_id", "")),
            str(body.get("operator", "")),
        )

    @router.post("/stations/{station_id}/session/heartbeat")
    def app_heartbeat(
        station_id: str,
        request: Request,
        x_session_token: str = Header(default="", alias="X-Session-Token"),
    ) -> dict[str, Any]:
        authenticate_app(request, station_id)
        return remote_broker.session_heartbeat(station_id, x_session_token)

    @router.post("/stations/{station_id}/session/release")
    def release_session(
        station_id: str,
        request: Request,
        x_session_token: str = Header(default="", alias="X-Session-Token"),
    ) -> dict[str, Any]:
        authenticate_app(request, station_id)
        return remote_broker.release(station_id, x_session_token)

    @router.post("/stations/{station_id}/commands")
    async def submit_command(
        station_id: str,
        request: Request,
        x_session_token: str = Header(default="", alias="X-Session-Token"),
    ) -> dict[str, Any]:
        authenticate_app(request, station_id)
        body = await request.json()
        if not isinstance(body, dict):
            raise HTTPException(status_code=422, detail="O corpo JSON deve ser um objeto.")
        payload = body.get("payload", {})
        if not isinstance(payload, dict):
            raise HTTPException(status_code=422, detail="payload deve ser um objeto.")
        return remote_broker.enqueue(
            station_id,
            x_session_token,
            str(body.get("action", "")),
            payload,
        )

    @router.get("/stations/{station_id}/commands/next")
    def next_command(station_id: str, request: Request) -> JSONResponse:
        authenticate_station(request, station_id)
        command = remote_broker.next_command(station_id)
        if command is None:
            return JSONResponse(status_code=204, content=None)
        return JSONResponse(content=command)

    @router.post("/stations/{station_id}/commands/{command_id}/result")
    async def complete_command(station_id: str, command_id: str, request: Request) -> dict[str, Any]:
        authenticate_station(request, station_id)
        body = await request.json()
        if not isinstance(body, dict):
            raise HTTPException(status_code=422, detail="O corpo JSON deve ser um objeto.")
        response = body.get("response", {})
        station_status = body.get("status")
        if not isinstance(response, dict) or (station_status is not None and not isinstance(station_status, dict)):
            raise HTTPException(status_code=422, detail="response e status devem ser objetos.")
        return remote_broker.complete(station_id, command_id, response, station_status)

    @router.get("/stations/{station_id}/commands/{command_id}")
    def get_command_result(
        station_id: str,
        command_id: str,
        request: Request,
        x_session_token: str = Header(default="", alias="X-Session-Token"),
    ) -> JSONResponse:
        authenticate_app(request, station_id)
        response_status, payload = remote_broker.command_result(
            station_id, x_session_token, command_id
        )
        return JSONResponse(status_code=response_status, content=payload)

    app.include_router(router)
    if not any(
        middleware.cls is _RemoteApiContentLengthMiddleware
        for middleware in app.user_middleware
    ):
        app.add_middleware(_RemoteApiContentLengthMiddleware)
    return remote_broker
