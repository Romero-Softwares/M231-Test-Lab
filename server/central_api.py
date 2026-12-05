"""Integra a API central nova ao processo HTTP existente.

As rotas legadas continuam registradas diretamente em ``server.routes``. Este
módulo apenas monta a aplicação nova em um namespace separado e define
armazenamento padrão próprio para evitar colisões com o servidor atual.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware


SERVER_DIR = Path(__file__).resolve().parent


def _load_root_env() -> None:
    """Carrega o .env da raiz sem substituir variáveis já exportadas."""

    env_path = SERVER_DIR / ".env"
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def _rooted_path(value: str, default: Path) -> str:
    """Resolve um caminho do .env em relação à raiz real da aplicação."""

    candidate = Path(value).expanduser()
    if not candidate.is_absolute():
        parts = candidate.parts
        if parts and parts[0].lower() == "server":
            candidate = Path(*parts[1:])
        candidate = SERVER_DIR / candidate
    return str(candidate.resolve()) if candidate != Path(".") else str(default.resolve())


def _rooted_sqlite_url(value: str, default: Path) -> str:
    prefix = "sqlite:///"
    if not value.startswith(prefix):
        return value
    database = value[len(prefix):]
    rooted = _rooted_path(database, default).replace("\\", "/")
    return f"{prefix}{rooted}"


def _configure_defaults() -> None:
    """Define defaults isolados sem sobrescrever configuração do ambiente."""

    _load_root_env()
    database_path = (SERVER_DIR / "data" / "mtchart_server.db").resolve()
    storage_path = (SERVER_DIR / "assets" / "mtchart-files").resolve()
    tenant_database_root = (SERVER_DIR / "data" / "mtchart-tenants").resolve()
    database_url = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = (
        _rooted_sqlite_url(database_url, database_path)
        if database_url
        else f"sqlite:///{database_path.as_posix()}"
    )
    os.environ["FILE_STORAGE_ROOT"] = _rooted_path(
        os.environ.get("FILE_STORAGE_ROOT", str(storage_path)), storage_path
    )
    os.environ["TENANT_DATABASE_ROOT"] = _rooted_path(
        os.environ.get("TENANT_DATABASE_ROOT", str(tenant_database_root)),
        tenant_database_root,
    )


def install_central_api(app: FastAPI) -> None:
    """Instala a nova API sem alterar as rotas já existentes."""

    _configure_defaults()

    # Importar depois dos defaults garante que Settings use o armazenamento
    # separado quando o servidor ativo não tiver configuração explícita.
    try:
        from server_api.app.config import get_settings
        from server_api.app.db import init_db
        from server_api.app.routes import router
    except ModuleNotFoundError as exc:
        if exc.name != "server_api":
            raise
        # Permite iniciar `routes:app` tanto na raiz implantada quanto a
        # partir da pasta `server` durante manutenção/homologação local.
        workspace_root = str(SERVER_DIR.parent)
        if workspace_root not in sys.path:
            sys.path.insert(0, workspace_root)
        try:
            from server_api.app.config import get_settings
            from server_api.app.db import init_db
            from server_api.app.routes import router
        except ModuleNotFoundError as retry:
            # A API central e opcional; o controle remoto ainda deve iniciar.
            if retry.name == "server_api":
                return
            raise

    init_db()
    settings = get_settings()
    central_app = FastAPI(
        title="MTChart_Pro Central API",
        version="1.0.5",
        description="API versionada para sincronização, painel remoto e arquivos do MTChart Pro.",
        docs_url="/docs",
        redoc_url="/redoc",
        openapi_url="/openapi.json",
    )

    @central_app.get("")
    @central_app.get("/")
    def central_api_root():
        return {
            "ok": True,
            "service": "mtchart-api",
            "api_base": "/api/mtcrart/v1",
            "isolation": "one-sqlite-database-per-physical-address",
        }

    central_app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origin_list,
        allow_credentials=False,
        allow_methods=["GET", "POST"],
        allow_headers=[
            "Content-Type",
            "X-MTChart-Bootstrap-Token",
            "X-MTChart-Machine-ID",
            "X-MTChart-Terminal-ID",
            "X-MTChart-Terminal-Key",
            "X-MTChart-Mobile-Token",
            "X-MTChart-Panel-Token",
        ],
    )
    central_app.include_router(router, prefix="/v1")
    # O prefixo dedicado evita que a nova API capture qualquer rota legada.
    app.mount("/api/mtchart", central_app)
    # Endereco publico usado pelo aplicativo mobile. O alias anterior continua
    # ativo para clientes que ja receberam a primeira URL da API.
    app.mount("/api/mtcrart", central_app)
