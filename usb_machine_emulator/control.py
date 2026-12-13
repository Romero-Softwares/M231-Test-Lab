from __future__ import annotations

from collections import Counter, deque
from dataclasses import dataclass
import re
import time
from typing import Protocol

from usb_machine_emulator.driver_transport import DriverStatus
from usb_machine_emulator.protocol import (
    LEGACY_PANEL_BYTES,
    LEGACY_PANEL_DATA_COMMANDS,
    LEGACY_PANEL_INIT_COMMAND,
    CommandDecoder,
    DecodedCommand,
    MachineModel,
    legacy_identify_reply,
    legacy_info_mode,
    legacy_info_reply,
)


# O leitor D2XX do TESTPro configura 0x22 como mínimo para a leitura normal.
TESTPRO_READ_THRESHOLD = 34


class EmulatorDriver(Protocol):
    def open(self) -> None: ...
    def close(self) -> None: ...
    def plug_in(self) -> None: ...
    def plug_out(self) -> None: ...
    def pull_host_bytes(self, maximum: int = 4096) -> bytes: ...
    def push_machine_bytes(self, payload: bytes) -> None: ...
    def status_info(self) -> DriverStatus: ...


@dataclass(frozen=True)
class PanelSnapshot:
    synchronized: bool
    position_mm: float
    force_kn: float
    speed_mm_min: float
    frame_count: int
    command_source: str
    status_text: str
    compatibility_text: str
    queued_telemetry_bytes: int
    force_unit: str
    legacy_panel_state: str = "AGUARDANDO H"
    legacy_panel_bytes: int = 0
    legacy_panel_meter_id: int = 0
    legacy_panel_text: str = ""


def _stationary_display(payload: bytes) -> tuple[float, float] | None:
    """Campos de carga e posição do G do TESTPro Compress parado."""
    if len(payload) != 32 or payload[24:] != bytes(8):
        return None
    fields = [payload[i:i + 8].strip(b" ") for i in (0, 8, 16)]
    if not all(re.fullmatch(rb"[+-]?[0-9]+(?:[.,][0-9]+)?", field) for field in fields):
        return None
    return float(fields[0].replace(b",", b".")), float(fields[1].replace(b",", b"."))


class MachinePanelController:
    """Estado compartilhado pelo USB virtual e pelo painel manual da maquina."""

    def __init__(
        self,
        driver: EmulatorDriver,
        model: MachineModel | None = None,
        synchronization_timeout_s: float = 3.0,
        allow_manual_when_unsynced: bool = False,
        compatibility_text: str = "M231Pro",
    ) -> None:
        self.driver = driver
        self.model = model or MachineModel()
        self.decoder = CommandDecoder()
        self.synchronization_timeout_s = synchronization_timeout_s
        self.allow_manual_when_unsynced = allow_manual_when_unsynced
        self.compatibility_text = compatibility_text
        self._started = False
        self._previous_time = 0.0
        self._last_host_activity = 0.0
        self._last_host_read_count = 0
        self._last_host_write_count = 0
        self._frame_count = 0
        self._queued_telemetry_bytes = 0
        self._command_source = "AGUARDANDO SOFTWARE"
        self._force_unit = "kN"
        self._legacy_panel_initialized = False
        self._legacy_panel_ready = False
        self._legacy_panel_meter_id = 0
        self._legacy_panel_bitmap = bytearray(LEGACY_PANEL_BYTES)
        self._legacy_panel_bytes = 0
        self._legacy_panel_last_command = ""
        self._legacy_panel_reject_count = 0
        self._legacy_panel_text = ""
        self._pending_replies: deque[bytes] = deque()
        self._testpro_mode: int | None = None
        self._last_testpro_command = 0.0
        self._reset_display_references()
        self.command_counts: Counter[str] = Counter()
        self.observed_only: Counter[str] = Counter()

    def _reset_display_references(self) -> None:
        self._last_stopped_display: tuple[float, float] | None = None
        self._display_force_zero_kn = 0.0
        self._display_position_zero_mm = 0.0

    def _reset_legacy_panel(self) -> None:
        self._testpro_mode = None
        self._last_testpro_command = 0.0
        self.model.testpro_compress = False
        self._reset_display_references()
        self._legacy_panel_text = ""
        self._legacy_panel_initialized = False
        self._legacy_panel_ready = False
        self._legacy_panel_meter_id = 0
        self._legacy_panel_bitmap = bytearray(LEGACY_PANEL_BYTES)
        self._legacy_panel_bytes = 0
        self._legacy_panel_last_command = ""
        self._legacy_panel_reject_count = 0

    @property
    def testpro_active(self) -> bool:
        return self._testpro_mode is not None or self.model.testpro_compress

    def _apply_legacy_panel_command(self, command: DecodedCommand) -> None:
        if command.channel == "G":
            # Na reconexão, o TESTPro pode retomar o texto sem repetir A/F.
            if self._testpro_mode is None and not self._legacy_panel_initialized:
                self.model.testpro_compress = True
            self._legacy_panel_text = command.payload[:24].rstrip(b"\x00 ").decode("ascii", "replace")
            self._sync_display_zeros(command.payload)
            self._legacy_panel_last_command = "G"
            return
        if command.channel == chr(LEGACY_PANEL_INIT_COMMAND):
            if len(command.payload) != 32:
                self._legacy_panel_reject_count += 1
                return
            self._legacy_panel_initialized = True
            self._legacy_panel_ready = False
            self._legacy_panel_meter_id = command.payload[7]
            if self._testpro_mode is None:
                self.model.testpro_compress = self._legacy_panel_meter_id == 8
                if not self.model.testpro_compress:
                    self._reset_display_references()
            unit = command.payload[:7].strip().decode("ascii", "replace")
            if unit in ("N", "kN", "lbf", "kgf"):
                self._force_unit = unit
            self._legacy_panel_bitmap[:] = b"\x00" * LEGACY_PANEL_BYTES
            self._legacy_panel_bytes = 0
            self._legacy_panel_last_command = "H"
            return
        if command.channel not in (chr(value) for value in LEGACY_PANEL_DATA_COMMANDS):
            return
        if (
            not self._legacy_panel_initialized
            or len(command.payload) != 32
            or command.channel == "I" and self._legacy_panel_bytes != 0
            or command.channel == "J" and self._legacy_panel_bytes == 0
            or self._legacy_panel_bytes + 32 > LEGACY_PANEL_BYTES
        ):
            self._legacy_panel_reject_count += 1
            return
        offset = self._legacy_panel_bytes
        self._legacy_panel_bitmap[offset : offset + 32] = command.payload
        self._legacy_panel_bytes += 32
        self._legacy_panel_last_command = command.channel
        self._legacy_panel_ready = self._legacy_panel_bytes == LEGACY_PANEL_BYTES

    def _sync_display_zeros(self, payload: bytes) -> None:
        # O TESTPro já subtrai a tara antes de enviar G. Alterar o sensor
        # bruto aqui descontaria a mesma referência duas vezes no host.
        previous = self._last_stopped_display
        current = None if self.model.speed_mm_min else _stationary_display(payload)
        self._last_stopped_display = current
        if previous is None or current is None:
            return
        axes = []
        if previous[0] != 0 and current[0] == 0:
            self._display_force_zero_kn = self.model.force_kn
            axes.append("CARGA")
        if previous[1] != 0 and current[1] == 0:
            self._display_position_zero_mm = self.model.position_mm
            axes.append("POSICAO")
        if axes:
            self._command_source = f"ZERO DE {' E '.join(axes)} (TESTPro)"

    @property
    def legacy_panel_bitmap(self) -> bytes:
        return bytes(self._legacy_panel_bitmap)

    @property
    def legacy_panel_reject_count(self) -> int:
        return self._legacy_panel_reject_count

    def start(self, now: float | None = None) -> None:
        if self._started:
            return
        # Reabrir o painel no mesmo processo inicia uma maquina virtual limpa.
        self.model.reset_session()
        self._reset_legacy_panel()
        self._pending_replies.clear()
        self._command_source = "AGUARDANDO SOFTWARE"
        self.command_counts.clear()
        self.observed_only.clear()
        self.decoder = CommandDecoder()
        self.driver.open()
        try:
            self.driver.plug_in()
        except Exception:
            self.driver.close()
            raise
        # Os contadores do driver podem sobreviver a uma sessao anterior.
        # Atividade anterior a este start nao deve sincronizar o painel novo.
        baseline = self.driver.status_info()
        self._last_host_read_count = baseline.host_read_count
        self._last_host_write_count = baseline.host_write_count
        self._last_host_activity = 0.0
        self._previous_time = time.monotonic() if now is None else now
        self._started = True

    def close(self) -> None:
        if not self._started:
            return
        self.model.set_speed(0.0)
        try:
            self.driver.plug_out()
        finally:
            self.driver.close()
            self._started = False

    def _observe_host(
        self,
        status: DriverStatus,
        commands: list[tuple[str, float]],
        now: float,
    ) -> None:
        # Somente uma leitura feita pelo software externo confirma que ele
        # recebeu a telemetria. O contador de escrita pode mudar quando o
        # proprio painel publica um quadro no transporte compartilhado.
        if status.host_read_count != self._last_host_read_count:
            self._last_host_read_count = status.host_read_count
            self._last_host_write_count = status.host_write_count
            self._last_host_activity = now

    def is_synchronized(self, now: float | None = None) -> bool:
        moment = time.monotonic() if now is None else now
        return bool(
            self._started
            and self._last_host_activity
            and moment - self._last_host_activity <= self.synchronization_timeout_s
        )

    def _ensure_manual_allowed(self, now: float | None = None) -> None:
        if not self.allow_manual_when_unsynced and not self.is_synchronized(now):
            raise RuntimeError(
                "Controle bloqueado: abra o M231Pro e aguarde a sincronizacao."
            )

    def tick(self, now: float | None = None) -> PanelSnapshot:
        if not self._started:
            raise RuntimeError("O painel da maquina ainda nao foi iniciado.")
        moment = time.monotonic() if now is None else now
        commands = self.decoder.feed_frames(self.driver.pull_host_bytes())
        status = self.driver.status_info()
        self._queued_telemetry_bytes = status.rx_bytes_queued
        if (
            self.testpro_active
            and not self.is_synchronized(moment)
            and moment - self._last_testpro_command > self.synchronization_timeout_s
        ):
            self._reset_legacy_panel()
        self._observe_host(status, commands, moment)

        for command in commands:
            channel, speed = command.channel, command.value
            self.command_counts[channel] += 1
            if channel == "A":
                self._pending_replies.append(legacy_identify_reply(command.payload))
            elif channel == "F" and len(command.payload) == 16:
                mode = legacy_info_mode(command.payload)
                if mode != self._testpro_mode:
                    self._reset_legacy_panel()
                self._testpro_mode = mode
                self._last_testpro_command = moment
                self.model.testpro_compress = mode == 2
                self._pending_replies.append(legacy_info_reply(command.payload))
            elif channel == "U":
                self._force_unit = ("N", "kN", "lbf", "kgf")[round(speed)]
            elif channel in ("G", "H", "I", "J"):
                self._last_testpro_command = moment
                self._apply_legacy_panel_command(command)
            elif channel == "P":
                self._zero_position()
            elif channel == "F":
                self._zero_force()
            elif channel == "R":
                # FT_ResetDevice da DLL virtual inicia uma sessao nova do
                # emulador; nao basta limpar as filas do transporte porque o
                # estado fisico simulado vive neste processo.
                self.model.reset_session()
                self._reset_legacy_panel()
                self._pending_replies.clear()
            elif command.primary == "0":
                self.model.apply_command(channel, speed)
            elif command.primary in ("7", "8"):
                self.model.move_to_load(speed, command.targets[0])
            else:
                self.observed_only[channel] += 1
                # Não prolongar um movimento anterior ao receber uma modalidade
                # que o modelo de contato ainda não consegue representar.
                if command.primary in "1234569":
                    self.model.set_speed(0.0)
            if self.model.speed_mm_min:
                self._last_stopped_display = None
        if any(cmd.primary in "0123456789" or cmd.channel in "PR"
               or (cmd.channel == "F" and not cmd.payload) for cmd in commands):
            self._command_source = "SOFTWARE"

        if (
            not self.allow_manual_when_unsynced
            and not self.is_synchronized(moment)
            and self.model.speed_mm_min
        ):
            self.model.set_speed(0.0)
            self._command_source = "BLOQUEIO DE SEGURANCA"

        delta_s = max(0.0, moment - self._previous_time)
        self._previous_time = moment
        self.model.step(delta_s)

        if self._pending_replies:
            push_reply = getattr(self.driver, "push_machine_reply", None)
            if push_reply is not None:
                while self._pending_replies:
                    push_reply(self._pending_replies[0])
                    self._pending_replies.popleft()
            elif status.rx_bytes_queued == 0:
                self.driver.push_machine_bytes(self._pending_replies[0])
                self._pending_replies.popleft()
        elif status.rx_bytes_queued < TESTPRO_READ_THRESHOLD:
            # A (7 B) e F (22 B) isolados ficam abaixo do mínimo de leitura.
            # Complete a fila com uma amostra normal, depois das respostas.
            self.driver.push_machine_bytes(self.model.frame())
            self._frame_count += 1
        self._queued_telemetry_bytes = self.driver.status_info().rx_bytes_queued

        return self.snapshot(moment)

    def snapshot(self, now: float | None = None) -> PanelSnapshot:
        synchronized = self.is_synchronized(now)
        return PanelSnapshot(
            synchronized=synchronized,
            position_mm=self.model.position_mm - self._display_position_zero_mm,
            force_kn=self.model.force_kn - self._display_force_zero_kn,
            speed_mm_min=self.model.speed_mm_min,
            frame_count=self._frame_count,
            command_source=self._command_source,
            status_text="SINCRONIZADA" if synchronized else "AGUARDANDO SOFTWARE",
            compatibility_text="TESTPro" if self.testpro_active else self.compatibility_text,
            queued_telemetry_bytes=self._queued_telemetry_bytes,
            force_unit=self._force_unit,
            legacy_panel_state=(
                "TEXTO"
                if self._legacy_panel_last_command == "G"
                else "PRONTO"
                if self._legacy_panel_ready
                else "RECEBENDO"
                if self._legacy_panel_initialized
                else "AGUARDANDO H"
            ),
            legacy_panel_bytes=self._legacy_panel_bytes,
            legacy_panel_meter_id=self._legacy_panel_meter_id,
            legacy_panel_text=self._legacy_panel_text,
        )

    def manual_jog(
        self, direction: int, speed_mm_min: float, now: float | None = None
    ) -> None:
        if direction not in (-1, 1):
            raise ValueError("A direcao manual deve ser -1 ou 1.")
        if speed_mm_min <= 0:
            raise ValueError("A velocidade manual deve ser maior que zero.")
        self._ensure_manual_allowed(now)
        self.model.set_speed(direction * speed_mm_min)
        self._last_stopped_display = None
        self._command_source = "PAINEL MANUAL"

    def manual_stop(self, now: float | None = None) -> None:
        self._ensure_manual_allowed(now)
        self.model.set_speed(0.0)
        self._command_source = "PAINEL MANUAL"

    def zero_position(self, now: float | None = None) -> None:
        self._ensure_manual_allowed(now)
        self._zero_position()
        self._command_source = "ZERO DE POSICAO"

    def zero_force(self, now: float | None = None) -> None:
        self._ensure_manual_allowed(now)
        self._zero_force()
        self._command_source = "ZERO DE CARGA"

    def _zero_position(self) -> None:
        self._display_position_zero_mm = 0.0
        self._last_stopped_display = None
        self.model.zero_position()

    def _zero_force(self) -> None:
        self._display_force_zero_kn = 0.0
        self._last_stopped_display = None
        self.model.zero_force()
