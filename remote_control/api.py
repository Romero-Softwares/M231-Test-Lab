from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import secrets
from typing import Any

from remote_control.models import RemoteControlError, ValidationError
from remote_control.service import RemoteControlService


_RUN_ACTION = re.compile(r"^/v1/runs/([a-f0-9]{32})/(start|pause|resume|cancel|stop)$")


def create_server(
    host: str,
    port: int,
    service: RemoteControlService,
    api_token: str,
) -> ThreadingHTTPServer:
    if len(api_token) < 24:
        raise ValueError("M231_REMOTE_TOKEN deve ter pelo menos 24 caracteres.")

    class Handler(BaseHTTPRequestHandler):
        server_version = "M231Remote/1.0"

        def log_message(self, format: str, *args: object) -> None:
            return

        def _json(self, status: int, payload: dict[str, Any]) -> None:
            content = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(content)

        def _authorized(self) -> bool:
            header = self.headers.get("Authorization", "")
            supplied = header[7:] if header.startswith("Bearer ") else ""
            return bool(supplied and secrets.compare_digest(supplied, api_token))

        def _authenticate(self) -> bool:
            if self._authorized():
                return True
            self._json(401, {"error": {"code": "unauthorized", "message": "Token da API invalido."}})
            return False

        def _session(self) -> str:
            return self.headers.get("X-Session-Token", "")

        def _body(self) -> dict[str, Any]:
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError as error:
                raise ValidationError("Content-Length invalido.") from error
            if length < 0 or length > 1_048_576:
                raise ValidationError("Corpo da requisicao excede 1 MiB.")
            raw = self.rfile.read(length)
            if not raw:
                return {}
            try:
                value = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as error:
                raise ValidationError("JSON invalido.") from error
            if not isinstance(value, dict):
                raise ValidationError("O corpo JSON deve ser um objeto.")
            return value

        def _dispatch(self, action: Any) -> None:
            try:
                payload = action()
                self._json(200, payload if payload is not None else {"ok": True})
            except RemoteControlError as error:
                self._json(
                    error.status_code,
                    {"error": {"code": error.code, "message": str(error)}},
                )
            except Exception:
                self._json(
                    500,
                    {"error": {"code": "internal_error", "message": "Falha interna registrada."}},
                )

        def do_GET(self) -> None:
            if self.path == "/health":
                self._json(200, {"ok": True})
                return
            if not self._authenticate():
                return
            if self.path in {"/v1/station", "/v1/runs/current"}:
                self._dispatch(service.status)
                return
            self._json(404, {"error": {"code": "not_found", "message": "Rota inexistente."}})

        def do_POST(self) -> None:
            if not self._authenticate():
                return

            def action() -> dict[str, Any] | None:
                body = self._body()
                if self.path == "/v1/session/acquire":
                    return service.acquire_session(
                        str(body.get("controller_id", "")), str(body.get("operator", ""))
                    )
                if self.path == "/v1/session/heartbeat":
                    return service.heartbeat(self._session())
                if self.path == "/v1/session/release":
                    service.release_session(self._session())
                    return None
                if self.path == "/v1/recipes/validate":
                    recipe = body.get("recipe")
                    if not isinstance(recipe, dict):
                        raise ValidationError("recipe deve ser um objeto.")
                    return service.validate_recipe(self._session(), recipe)
                if self.path == "/v1/runs/prepare":
                    recipe = body.get("recipe")
                    if not isinstance(recipe, dict):
                        raise ValidationError("recipe deve ser um objeto.")
                    return service.prepare_run(self._session(), recipe)
                match = _RUN_ACTION.match(self.path)
                if match:
                    run_id, command = match.groups()
                    if command == "start":
                        return service.start_run(
                            self._session(),
                            run_id,
                            recipe_digest=str(body.get("recipe_digest", "")),
                            confirmation_token=str(body.get("confirmation_token", "")),
                            operator_confirmed=body.get("operator_confirmed") is True,
                            location=body.get("location"),
                        )
                    if command == "pause":
                        return service.pause(self._session(), run_id)
                    if command == "resume":
                        return service.resume(self._session(), run_id)
                    return service.cancel(
                        self._session(), run_id, str(body.get("reason", command))
                    )
                raise _NotFoundError("Rota inexistente.")

            self._dispatch(action)

    class _Server(ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = True

    return _Server((host, port), Handler)


class _NotFoundError(RemoteControlError):
    status_code = 404
    code = "not_found"
