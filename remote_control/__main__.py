from __future__ import annotations

import argparse
import os
from pathlib import Path

from remote_control.api import create_server
from remote_control.audit import AuditLog
from remote_control.models import StationPolicy
from remote_control.service import RemoteControlService
from remote_control.station import SimulatedStationAdapter


def main() -> None:
    parser = argparse.ArgumentParser(description="Agente local exclusivo de controle remoto M231Pro")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument(
        "--development",
        action="store_true",
        help="usa somente a estacao simulada; nao representa hardware seguro",
    )
    parser.add_argument(
        "--enable-remote",
        action="store_true",
        help="habilita localmente o modo remoto apenas no simulador",
    )
    args = parser.parse_args()
    if not args.development:
        parser.error("O bootstrap de hardware deve ser feito pelo M231Pro; use --development para simular.")
    token = os.environ.get("M231_REMOTE_TOKEN", "")
    if len(token) < 24:
        parser.error("defina M231_REMOTE_TOKEN com pelo menos 24 caracteres")

    station = SimulatedStationAdapter()
    service = RemoteControlService(
        station,
        StationPolicy(),
        AuditLog(Path("data") / "remote-control-audit.jsonl"),
    )
    if args.enable_remote:
        service.set_local_enable(True)
    server = create_server(args.host, args.port, service, token)
    print(f"M231Pro remote development API em http://{args.host}:{args.port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
