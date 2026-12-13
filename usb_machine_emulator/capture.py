"""Captura do canal UdeCx, sem usar o transporte compartilhado ou uma DLL auxiliar."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import time
from typing import TextIO

from usb_machine_emulator.control import MachinePanelController
from usb_machine_emulator.driver_transport import VirtualUsbDriver
from usb_machine_emulator.protocol import for_m223_usb


class CaptureDriver(VirtualUsbDriver):
    def __init__(self, stream: TextIO) -> None:
        super().__init__()
        self.stream = stream

    def record(self, event: str, **data: object) -> None:
        entry = {"time_ns": time.time_ns(), "event": event, **data}
        print(json.dumps(entry), file=self.stream, flush=True)

    def plug_in(self) -> None:
        if self.status_info().plugged_in:
            raise RuntimeError("USB virtual em uso. Encerre a outra sessão antes de capturar.")
        super().plug_in()

    def pull_host_bytes(self, maximum: int = 4096) -> bytes:
        payload = super().pull_host_bytes(maximum)
        if payload:
            self.record("host", hex=payload.hex())
        return payload

    def push_machine_bytes(self, payload: bytes) -> None:
        payload = for_m223_usb(payload)
        super().push_machine_bytes(payload)
        self.record("queued", hex=payload.hex())


def main() -> None:
    folder = Path(__file__).parent / ".runtime"
    folder.mkdir(exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    path = folder / f"usb-{stamp}.jsonl"
    with path.open("x", encoding="utf-8") as stream:
        driver = CaptureDriver(stream)
        controller = MachinePanelController(driver)
        controller.start()
        try:
            print(f"Captura USB ativa em {path.name}. Ctrl+C para encerrar.", flush=True)
            next_report = 0.0
            stop = path.with_suffix(".stop")
            while not stop.exists():
                snapshot = controller.tick()
                now = time.monotonic()
                if now >= next_report:
                    status = driver.status_info()
                    driver.record(
                        "status",
                        reads=status.host_read_count,
                        writes=status.host_write_count,
                        panel=snapshot.legacy_panel_state,
                        panel_text=snapshot.legacy_panel_text,
                        panel_bytes=snapshot.legacy_panel_bytes,
                        rejected=controller.legacy_panel_reject_count,
                        commands=dict(controller.command_counts),
                        observed_only=dict(controller.observed_only),
                        invalid_commands=controller.decoder.rejected,
                        pending_bytes=controller.decoder.pending_bytes,
                    )
                    next_report = now + 1.0
                time.sleep(0.02)
        except KeyboardInterrupt:
            pass
        finally:
            controller.close()


if __name__ == "__main__":
    main()
