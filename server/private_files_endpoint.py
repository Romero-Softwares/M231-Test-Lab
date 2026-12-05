"""Rotas autenticadas para listar e baixar arquivos privados."""

from __future__ import annotations

import hmac
import html
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Union
from urllib.parse import quote

from fastapi import Depends, FastAPI, HTTPException, status
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials


USERNAME_ENV = "FILES_USERNAME"
PASSWORD_ENV = "FILES_PASSWORD"
PRIVATE_FILES_DIR_ENV = "PRIVATE_FILES_DIR"


def _private_directory(download_directory: Optional[Union[Path, str]] = None) -> Path:
    return Path(
        download_directory
        or os.environ.get(
            PRIVATE_FILES_DIR_ENV,
            Path(__file__).resolve().parent / "assets" / "files",
        )
    ).resolve()


def _authenticate(credentials: HTTPBasicCredentials | None) -> None:
    expected_username = os.environ.get(USERNAME_ENV, "")
    expected_password = os.environ.get(PASSWORD_ENV, "")
    if not expected_username or not expected_password:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Download privado nao configurado.",
        )

    if credentials is None or not (
        hmac.compare_digest(credentials.username, expected_username)
        and hmac.compare_digest(credentials.password, expected_password)
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Credenciais invalidas.",
            headers={"WWW-Authenticate": "Basic"},
        )


def _secure_path(root: Path, requested_path: str) -> Path:
    candidate = (root / requested_path).resolve()
    if root not in candidate.parents or not candidate.is_file():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Arquivo nao encontrado.",
        )
    return candidate


def install_private_files_endpoint(
    app: FastAPI,
    download_directory: Optional[Union[Path, str]] = None,
) -> None:
    """Registra a página e a API autenticadas de arquivos privados."""

    target_directory = _private_directory(download_directory)
    security = HTTPBasic(auto_error=False)

    def authenticate(
        credentials: HTTPBasicCredentials | None = Depends(security),
    ) -> None:
        _authenticate(credentials)

    @app.get("/files", response_class=HTMLResponse)
    def private_files_page(_: None = Depends(authenticate)) -> HTMLResponse:
        rows = []
        if target_directory.exists():
            for path in sorted(target_directory.rglob("*")):
                if not path.is_file() or path.name.startswith("."):
                    continue
                relative = path.relative_to(target_directory).as_posix()
                safe_name = html.escape(relative)
                download_url = f"/api/files/download/{quote(relative, safe='/')}"
                rows.append(
                    "<li><a href=\""
                    f"{html.escape(download_url, quote=True)}\">{safe_name}</a>"
                    f" <small>({path.stat().st_size} bytes)</small></li>"
                )

        content = "".join(rows) or "<li>Nenhum arquivo disponivel.</li>"
        return HTMLResponse(
            "<!doctype html>"
            "<html lang=\"pt-BR\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
            "<title>Arquivos privados</title>"
            "<style>body{font-family:system-ui,sans-serif;max-width:760px;"
            "margin:40px auto;padding:0 20px}li{margin:12px 0}"
            "a{color:#1261a0}small{color:#666}</style></head>"
            "<body><h1>Arquivos para download</h1>"
            "<p>Acesso autenticado.</p><ul>"
            f"{content}</ul></body></html>"
        )

    @app.get("/api/files")
    def list_private_files(_: None = Depends(authenticate)) -> dict[str, object]:
        if not target_directory.exists():
            return {"files": []}

        files = []
        for path in sorted(target_directory.rglob("*")):
            if not path.is_file() or path.name.startswith("."):
                continue
            relative = path.relative_to(target_directory).as_posix()
            stat = path.stat()
            files.append(
                {
                    "name": relative,
                    "size": stat.st_size,
                    "modified_at": datetime.fromtimestamp(
                        stat.st_mtime,
                        tz=timezone.utc,
                    ).isoformat(),
                    "download_url": f"/api/files/download/{quote(relative, safe='/')}",
                }
            )
        return {"files": files}

    @app.get("/api/files/download/{file_path:path}")
    def download_private_file(file_path: str) -> FileResponse:
        path = _secure_path(target_directory, file_path)
        return FileResponse(
            path=path,
            filename=path.name,
            media_type="application/octet-stream",
        )
