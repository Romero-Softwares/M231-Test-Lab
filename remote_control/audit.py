from __future__ import annotations

import hashlib
import json
from pathlib import Path
import threading
import time
from typing import Any


class AuditLog:
    """Registro append-only encadeado por hash para evidenciar alteracoes."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._previous_hash = self._load_last_hash()

    def _load_last_hash(self) -> str:
        if not self.path.exists():
            return "0" * 64
        last = ""
        with self.path.open("r", encoding="utf-8") as handle:
            for line in handle:
                if line.strip():
                    last = line
        if not last:
            return "0" * 64
        return str(json.loads(last)["hash"])

    def append(self, event: str, **data: Any) -> dict[str, Any]:
        with self._lock:
            record = {
                "timestamp": time.time(),
                "event": event,
                "data": data,
                "previous_hash": self._previous_hash,
            }
            canonical = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            record["hash"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
            with self.path.open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
                handle.flush()
            self._previous_hash = record["hash"]
            return record

    def verify(self) -> tuple[bool, int]:
        """Valida a cadeia completa e informa quantos registros foram lidos."""

        previous_hash = "0" * 64
        count = 0
        if not self.path.exists():
            return True, count
        with self.path.open("r", encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                record = json.loads(line)
                stored_hash = str(record.pop("hash", ""))
                if record.get("previous_hash") != previous_hash:
                    return False, count
                canonical = json.dumps(
                    record,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                )
                calculated_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
                if stored_hash != calculated_hash:
                    return False, count
                previous_hash = stored_hash
                count += 1
        return True, count
