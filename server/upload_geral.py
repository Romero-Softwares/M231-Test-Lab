"""Endpoint FastAPI universal para receber qualquer arquivo (seguindo o mesmo padrão do release_upload)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Optional, Union
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request, status

DEFAULT_MAX_BYTES = 500 * 1024 * 1024
UPLOAD_MAX_BYTES_ENV = "UPLOAD_MAX_BYTES"
DOWNLOAD_DIR_ENV = "DOWNLOAD_DIR"


def _max_upload_bytes() -> int:
    value = os.environ.get(UPLOAD_MAX_BYTES_ENV, str(DEFAULT_MAX_BYTES))
    try:
        maximum = int(value)
    except ValueError as error:
        raise RuntimeError(f"{UPLOAD_MAX_BYTES_ENV} deve ser um numero inteiro.") from error
    if maximum <= 0:
        raise RuntimeError(f"{UPLOAD_MAX_BYTES_ENV} deve ser maior que zero.")
    return maximum


def install_universal_upload_endpoint(
    app: FastAPI,
    download_directory: Optional[Union[Path, str]] = None,
) -> None:
    """Registra PUT /api/files/upload com gravacao atomica em assets/ aceitando qualquer arquivo."""

    # Usa exatamente o mesmo diretório e variável de ambiente da API original
    target_directory = Path(
        download_directory
        or os.environ.get(
            DOWNLOAD_DIR_ENV,
            Path(__file__).resolve().parent / "assets/files",
        )
    ).resolve()

    @app.put("/api/files/upload", status_code=status.HTTP_201_CREATED)
    async def upload_universal_file(request: Request) -> dict[str, Union[str, int]]:
        raw_filename = request.headers.get("x-release-filename", "")

        # Limpeza segura: extrai apenas o nome base, aceitando qualquer extensão (.txt, .zip, .json, .exe, etc.)
        filename = Path(raw_filename).name
        if not filename or filename.startswith('.'):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Nome de arquivo invalido.",
            )

        content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if content_type != "application/octet-stream":
            raise HTTPException(
                status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
                detail="Envie o arquivo como binario.",
            )

        declared_size = request.headers.get("content-length")
        maximum = _max_upload_bytes()
        if declared_size:
            try:
                if int(declared_size) > maximum:
                    raise HTTPException(
                        status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                        detail="Arquivo excede o limite.",
                    )
            except ValueError as error:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Content-Length invalido.",
                ) from error

        target_directory.mkdir(parents=True, exist_ok=True)
        destination = target_directory / filename
        temporary = target_directory / f".{filename}.{uuid4().hex}.upload"
        size = 0
        try:
            with temporary.open("xb") as output:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > maximum:
                        raise HTTPException(
                            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                            detail="Arquivo excede o limite.",
                        )
                    output.write(chunk)
            temporary.replace(destination)
        except HTTPException:
            temporary.unlink(missing_ok=True)
            raise
        except OSError as error:
            temporary.unlink(missing_ok=True)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Falha ao gravar arquivo.",
            ) from error

        return {"filename": filename, "bytes": size, "status": "uploaded"}
