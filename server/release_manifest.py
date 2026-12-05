"""Manifesto atomico de releases para o atualizador do MTChart Pro."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
from urllib.parse import urlparse
from uuid import uuid4


ARTIFACT_NAME = re.compile(
    r"^MTChart_Pro-(?P<version>\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?)\.exe$"
)
MANIFEST_FILENAME = "mtchart-latest.json"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def publish_latest_manifest(
    directory: str | Path,
    artifact: str | Path,
    public_base_url: str,
    notes: str = "",
) -> dict[str, object]:
    """Cria ``mtchart-latest.json`` por troca atomica no diretorio publico."""

    artifact_path = Path(artifact).resolve()
    match = ARTIFACT_NAME.fullmatch(artifact_path.name)
    if not match or not artifact_path.is_file():
        raise ValueError("Artefato de release MTChart Pro invalido.")

    base_url = str(public_base_url or "").strip().rstrip("/")
    if urlparse(base_url).scheme.lower() != "https":
        raise ValueError("RELEASE_PUBLIC_BASE_URL deve usar HTTPS.")

    target_directory = Path(directory).resolve()
    if artifact_path.parent != target_directory:
        raise ValueError("O instalador precisa estar no diretorio publico configurado.")
    artifact_sha256 = _sha256(artifact_path)
    payload: dict[str, object] = {
        "version": match.group("version"),
        "url": f"{base_url}/download/{artifact_path.name}?v={artifact_sha256[:16]}",
        "sha256": artifact_sha256,
        "size": artifact_path.stat().st_size,
        "published_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "notes": str(notes or "").strip(),
    }
    target_directory.mkdir(parents=True, exist_ok=True)
    manifest_path = target_directory / MANIFEST_FILENAME
    temporary_path = target_directory / f".{MANIFEST_FILENAME}.{uuid4().hex}.tmp"
    try:
        temporary_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary_path.replace(manifest_path)
    finally:
        temporary_path.unlink(missing_ok=True)
    return payload


def load_latest_manifest(directory: str | Path) -> dict[str, object] | None:
    """Retorna o manifesto publicado, sem expor arquivos temporarios."""

    manifest_path = Path(directory).resolve() / MANIFEST_FILENAME
    if not manifest_path.is_file():
        return None
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None
