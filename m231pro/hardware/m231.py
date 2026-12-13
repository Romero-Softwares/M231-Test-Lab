from __future__ import annotations

from dataclasses import dataclass, replace
import math
import os
from pathlib import Path
import struct
import sys
import threading
import time
from typing import Callable, Protocol
import uuid

from m231pro.core.simulation import Sample
from m231pro.hardware.backend import MachineState, MachineTelemetry
from m231pro.hardware.ftdi import D2xxConnectionSettings, D2xxTransport


FRAME_END = 0x0D
TELEMETRY_COMMAND = 0x7F
# TESTPro, captura de 12/12/2026. F longo consulta o perfil da controladora.
IDENTIFY = bytes.fromhex("41 c2 9a bf b7 8b 0d")
IDENTIFIED = bytes.fromhex("41 a2 db d1 f4 82 0d")
TESTPRO_PROFILE_QUERY = bytes.fromhex("46e4cceaf485d7f796fd80f4f5ccf184bbffd1fc810d")
# Apenas a primeira palavra identifica 0x2302. Os demais campos são da placa.
TESTPRO_PROFILE_PREFIX = bytes.fromhex("4697d9f8b983")
DISPLAY_UNITS = ("N", "kN", "lbf", "kgf")
LEGACY_PANEL_INIT_COMMAND = ord("H")
LEGACY_PANEL_DATA_COMMANDS = (ord("I"), ord("J"))
LEGACY_PANEL_WIDTH = 128
LEGACY_PANEL_HEIGHT = 64
LEGACY_PANEL_BYTES = LEGACY_PANEL_WIDTH * LEGACY_PANEL_HEIGHT // 8
ADC_FULL_SCALE = 8_388_592.0
PROTOCOL_LOG_FILENAME = "m231-comunicacao.log"


def application_directory() -> Path:
    """Retorna a pasta do executavel, inclusive em um pacote PyInstaller."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


def default_protocol_log_path() -> Path:
    """Define o log padrao ao lado do executavel, com override por ambiente."""
    configured = os.environ.get("M231_PROTOCOL_LOG", "").strip()
    if configured:
        return Path(configured).expanduser()
    return application_directory() / PROTOCOL_LOG_FILENAME


def start_application_protocol_trace() -> "M231ProtocolTrace":
    """Cria o arquivo de rastreio imediatamente ao iniciar o aplicativo."""
    trace = M231ProtocolTrace()
    trace.open()
    return trace


class ByteTransport(Protocol):
    @property
    def is_open(self) -> bool: ...

    def open(self, index: int = 0) -> None: ...

    def close(self) -> None: ...

    def write(self, payload: bytes) -> int: ...

    def read_available(self, maximum: int = 65536) -> bytes: ...


@dataclass(frozen=True)
class M231Calibration:
    """Escalas da maquina instalada, independentes do protocolo USB."""

    load_capacity_kn: float = 100.0
    load_adjustment_positive: float = 1.21269
    load_adjustment_negative: float = 1.21269
    adc_headroom: float = 1.05
    encoder_mm_per_count: float = 0.01
    position_direction: int = 1
    auto_zero_on_connect: bool = True
    # H/G no perfil TESTPro, H/I/J no painel gráfico anterior.
    legacy_panel_enabled: bool = False
    # O quadro H seleciona o medidor 3 no painel gráfico e 8 no de texto.
    legacy_panel_meter_id: int = 3
    legacy_panel_update_interval_s: float = 0.15
    # O TESTPro antigo aguardava 50 ms antes do primeiro bloco I, 200 ms
    # entre I e J e 100 ms entre pares. A controladora nao aceita a rajada
    # dos 32 blocos enviada pela implementacao anterior.
    legacy_panel_init_delay_s: float = 0.05
    legacy_panel_i_to_j_delay_s: float = 0.20
    legacy_panel_j_to_i_delay_s: float = 0.10
    # Algumas revisoes da controladora atualizam a telemetria antes do
    # encoder. Por padrao, a ausencia temporaria de avanço nao deve cortar um
    # movimento legitimo; a perda do quadro de telemetria continua sendo uma
    # parada de segurança em telemetry().
    motion_feedback_timeout_s: float | None = None
    # TESTPro/bo.d usa o 4º inteiro para posição e o 5º para grande deformação.
    m223_layout: bool = False
    testpro_session: bool = False

    @classmethod
    def for_testpro(cls) -> M231Calibration:
        """Perfil 0x2302. A descida positiva no TESTPro é negativa no eixo da máquina."""
        return cls(
            testpro_session=True,
            m223_layout=True,
            encoder_mm_per_count=0.0000234,
            position_direction=-1,
            auto_zero_on_connect=False,
            legacy_panel_enabled=True,
            legacy_panel_meter_id=8,
        )

    def counts_per_kn(self, value: float) -> float:
        adjustment = self.load_adjustment_positive if value >= 0 else self.load_adjustment_negative
        return ADC_FULL_SCALE / (self.adc_headroom * self.load_capacity_kn * adjustment)

    def validate(self) -> None:
        if self.load_capacity_kn <= 0:
            raise ValueError("A capacidade da celula de carga deve ser positiva.")
        if self.load_adjustment_positive <= 0 or self.load_adjustment_negative <= 0:
            raise ValueError("Os fatores de calibracao de carga devem ser positivos.")
        if self.adc_headroom <= 0 or self.encoder_mm_per_count <= 0:
            raise ValueError("As escalas de aquisicao devem ser positivas.")
        if self.position_direction not in (-1, 1):
            raise ValueError("A direcao do encoder deve ser -1 ou 1.")
        if not 0 <= self.legacy_panel_meter_id <= 0xFF:
            raise ValueError("O identificador do painel deve caber em um byte.")
        if self.legacy_panel_update_interval_s <= 0:
            raise ValueError("O intervalo de atualização do painel deve ser positivo.")
        if (
            self.legacy_panel_init_delay_s < 0
            or self.legacy_panel_i_to_j_delay_s < 0
            or self.legacy_panel_j_to_i_delay_s < 0
        ):
            raise ValueError
        if self.motion_feedback_timeout_s is not None and self.motion_feedback_timeout_s <= 0:
            raise ValueError("O tempo limite do feedback de movimento deve ser positivo.")


@dataclass(frozen=True)
class M231RawTelemetry:
    load_counts: int
    position_analog_counts: int
    extensometer_counts: int
    auxiliary_counts: int
    encoder_counts: int
    status_1: int
    status_2: int
    control_state: int
    limit_state: int


def encode_7bit_block(raw: bytes) -> bytes:
    """Codifica quatro bytes no formato de cinco bytes usado pela M231."""
    if len(raw) != 4:
        raise ValueError("Cada bloco M231 deve conter exatamente quatro bytes.")
    high_bits = 0x80
    encoded = bytearray(5)
    for index, value in enumerate(raw):
        encoded[index] = (value & 0x7F) | 0x80
        high_bits |= ((value >> 7) & 1) << index
    encoded[4] = high_bits
    return bytes(encoded)


def decode_7bit_block(encoded: bytes) -> bytes:
    if len(encoded) != 5:
        raise ValueError("Cada bloco M231 codificado deve conter cinco bytes.")
    high_bits = encoded[4]
    return bytes(
        (encoded[index] & 0x7F) | (((high_bits >> index) & 1) << 7)
        for index in range(4)
    )


def encode_command(command: int, payload: bytes) -> bytes:
    if not 0 <= command <= 0x7F:
        raise ValueError("O comando M231 deve caber em sete bits.")
    if len(payload) % 4:
        raise ValueError("O payload M231 deve ser multiplo de quatro bytes.")
    body = b"".join(
        encode_7bit_block(payload[offset : offset + 4])
        for offset in range(0, len(payload), 4)
    )
    return bytes((command,)) + body + bytes((FRAME_END,))


def motion_frames(speed_mm_min: float) -> tuple[bytes, bytes]:
    """Monta os dois canais de velocidade exigidos pela controladora."""
    if not math.isfinite(speed_mm_min):
        raise ValueError("A velocidade deve ser um numero finito.")
    payload = struct.pack("<f", float(speed_mm_min))
    return encode_command(ord("0"), payload), encode_command(ord("X"), payload)


_PANEL_FONT = {
    " ": (0, 0, 0, 0, 0, 0, 0),
    ".": (0, 0, 0, 0, 0, 0, 0b0010000),
    "-": (0, 0, 0b0011100, 0, 0, 0, 0),
    "/": (0b0000010, 0b0000100, 0b0001000, 0b0010000, 0b0100000, 0, 0),
    "0": (0b0111110, 0b1000001, 0b1000011, 0b1000101, 0b1001001, 0b1010001, 0b0111110),
    "1": (0b0001000, 0b0011000, 0b0101000, 0b0001000, 0b0001000, 0b0001000, 0b0111110),
    "2": (0b0111110, 0b1000001, 0b0000001, 0b0000110, 0b0011000, 0b1100000, 0b1111111),
    "3": (0b1111110, 0b0000001, 0b0000001, 0b0011110, 0b0000001, 0b0000001, 0b1111110),
    "4": (0b0000110, 0b0001010, 0b0010010, 0b0100010, 0b1111111, 0b0000010, 0b0000010),
    "5": (0b1111111, 0b1100000, 0b1100000, 0b1111110, 0b0000001, 0b0000001, 0b1111110),
    "6": (0b0011110, 0b0110000, 0b1100000, 0b1111110, 0b1000001, 0b1000001, 0b0111110),
    "7": (0b1111111, 0b0000001, 0b0000010, 0b0000100, 0b0001000, 0b0010000, 0b0010000),
    "8": (0b0111110, 0b1000001, 0b1000001, 0b0111110, 0b1000001, 0b1000001, 0b0111110),
    "9": (0b0111110, 0b1000001, 0b1000001, 0b0111111, 0b0000001, 0b0000010, 0b0111100),
    "A": (0b0111110, 0b1000001, 0b1000001, 0b1111111, 0b1000001, 0b1000001, 0b1000001),
    "C": (0b0111110, 0b1000001, 0b1100000, 0b1100000, 0b1100000, 0b1000001, 0b0111110),
    "D": (0b1111100, 0b1000010, 0b1000001, 0b1000001, 0b1000001, 0b1000010, 0b1111100),
    "E": (0b1111111, 0b1100000, 0b1100000, 0b1111110, 0b1100000, 0b1100000, 0b1111111),
    "F": (0b1111111, 0b1100000, 0b1100000, 0b1111110, 0b1100000, 0b1100000, 0b1100000),
    "I": (0b0111110, 0b0001000, 0b0001000, 0b0001000, 0b0001000, 0b0001000, 0b0111110),
    "K": (0b1100011, 0b1100110, 0b1101100, 0b1111000, 0b1101100, 0b1100110, 0b1100011),
    "L": (0b1100000, 0b1100000, 0b1100000, 0b1100000, 0b1100000, 0b1100000, 0b1111111),
    "M": (0b1000001, 0b1100011, 0b1010101, 0b1001001, 0b1000001, 0b1000001, 0b1000001),
    "N": (0b1000001, 0b1100001, 0b1010001, 0b1001001, 0b1000101, 0b1000011, 0b1000001),
    "O": (0b0111110, 0b1000001, 0b1000001, 0b1000001, 0b1000001, 0b1000001, 0b0111110),
    "P": (0b1111110, 0b1000001, 0b1000001, 0b1111110, 0b1100000, 0b1100000, 0b1100000),
    "R": (0b1111110, 0b1000001, 0b1000001, 0b1111110, 0b1101100, 0b1100110, 0b1100011),
    "S": (0b0111111, 0b1100000, 0b1100000, 0b0111110, 0b0000011, 0b0000011, 0b1111110),
    "T": (0b1111111, 0b0001000, 0b0001000, 0b0001000, 0b0001000, 0b0001000, 0b0001000),
    "U": (0b1000001, 0b1000001, 0b1000001, 0b1000001, 0b1000001, 0b1000001, 0b0111110),
    "X": (0b1000001, 0b0100010, 0b0010100, 0b0001000, 0b0010100, 0b0100010, 0b1000001),
}


def legacy_panel_init_frame(meter_id: int = 3) -> bytes:
    """Quadro H usado pelo painel legado para selecionar o medidor físico."""
    if not 0 <= meter_id <= 0xFF:
        raise ValueError("O identificador do painel deve caber em um byte.")
    payload = bytearray(b" " * 32)
    payload[7] = meter_id
    return encode_command(LEGACY_PANEL_INIT_COMMAND, bytes(payload))


def _panel_force(force_kn: float, unit: str) -> float:
    factors = {"kN": 1.0, "N": 1000.0, "lbf": 224.808943, "kgf": 101.971621}
    if unit not in factors:
        raise ValueError(f"Unidade de carga inválida: {unit}")
    return force_kn * factors[unit]


def testpro_panel_frame(force_kn: float, position_mm: float, speed: float, unit: str) -> bytes:
    """G contém três campos ASCII de oito bytes e oito bytes reservados."""
    def field(value: float, decimals: int, *, trim: bool = False) -> str:
        digits = len(str(int(abs(value))))
        for places in range(max(0, decimals + 1 - digits), -1, -1):
            text = f"{value or 0.0:.{places}f}"
            if trim and "." in text:
                text = text.rstrip("0").rstrip(".")
            if len(text) <= 8:
                return text.replace(".", ",").ljust(8)
        return "********"

    # O visor TESTPro mostra a descida positiva, como o contador bruto.
    text = field(_panel_force(force_kn, unit), 3) + field(-position_mm, 4)
    speed_text = field(abs(speed), 4, trim=True).rstrip()
    text += (" " + speed_text).ljust(8) if len(speed_text) < 8 else speed_text
    return encode_command(ord("G"), text.encode("ascii") + bytes(8))


def render_legacy_panel_bitmap(
    force_kn: float,
    extension_mm: float,
    speed_mm_min: float,
    unit: str = "kN",
) -> bytes:
    """Renderiza os três valores em 128x64, formato de páginas do painel."""
    shown_force, force_suffix = _panel_force(force_kn, unit), unit.upper()
    rows = (
        f"FORCE {shown_force:8.2f} {force_suffix}",
        f"EXTEN {extension_mm:8.2f} MM",
        f"SPEED {abs(speed_mm_min):8.2f} MM",
    )
    bitmap = bytearray(LEGACY_PANEL_BYTES)

    def pixel(x: int, y: int) -> None:
        if 0 <= x < LEGACY_PANEL_WIDTH and 0 <= y < LEGACY_PANEL_HEIGHT:
            page = y // 8
            bitmap[page * LEGACY_PANEL_WIDTH + x] |= 1 << (y % 8)

    for row, text in enumerate(rows):
        x = 2
        y = 2 + row * 20
        for char in text.upper():
            glyph = _PANEL_FONT.get(char, _PANEL_FONT[" "])
            for glyph_y, glyph_row in enumerate(glyph):
                for glyph_x in range(7):
                    if glyph_row & (1 << (6 - glyph_x)):
                        pixel(x + glyph_x, y + glyph_y)
            x += 8
            if x >= LEGACY_PANEL_WIDTH - 7:
                break
    return bytes(bitmap)


def legacy_panel_data_frames(bitmap: bytes) -> tuple[bytes, ...]:
    """Divide o bitmap nos comandos I/J exatamente como o software legado.

    O TESTPro envia o primeiro bloco com ``I`` e todos os 31 blocos restantes
    com ``J``. ``J`` e o comando de continuacao do bitmap; alternar I/J a cada
    64 bytes faz a controladora reiniciar a transferencia e deixa o painel
    vazio.
    """
    if len(bitmap) != LEGACY_PANEL_BYTES:
        raise ValueError("O bitmap do painel deve conter 1024 bytes.")
    frames: list[bytes] = []
    frames.append(
        encode_command(LEGACY_PANEL_DATA_COMMANDS[0], bitmap[:32])
    )
    for offset in range(32, LEGACY_PANEL_BYTES, 32):
        frames.append(
            encode_command(LEGACY_PANEL_DATA_COMMANDS[1], bitmap[offset : offset + 32])
        )
    return tuple(frames)


def decode_telemetry_frame(
    frame: bytes, *, m223_layout: bool = False, verify_checksum: bool = False
) -> M231RawTelemetry:
    """Decodifica o quadro 0x7F de sete blocos recebido continuamente."""
    if frame.endswith(bytes((FRAME_END,))):
        frame = frame[:-1]
    # A controladora instalada envia cinco inteiros e quatro bytes de estado.
    # Algumas versoes acrescentam uma palavra reservada de quatro bytes;
    # outras nao. Aceitar os dois comprimentos evita descartar toda a
    # telemetria real por uma diferenca de firmware.
    if len(frame) not in (31, 36) or frame[0] != TELEMETRY_COMMAND:
        raise ValueError("Quadro de telemetria M231 invalido.")
    encoded = frame[1:]
    if any(byte < 0x80 for byte in encoded) or any(byte > 0x8F for byte in encoded[4::5]):
        raise ValueError("Codificação de telemetria M231 inválida.")
    raw = b"".join(
        decode_7bit_block(encoded[offset : offset + 5])
        for offset in range(0, len(encoded), 5)
    )
    if verify_checksum and (len(raw) != 28 or raw[24] != sum(raw[:24]) & 0xFF):
        raise ValueError("Checksum inválido na telemetria M231.")
    values = struct.unpack_from("<iiiii", raw)
    if m223_layout:
        values = (*values[:3], values[4], values[3])
    return M231RawTelemetry(
        *values,
        status_1=raw[20],
        status_2=raw[21],
        control_state=raw[22],
        limit_state=raw[23],
    )


class M231FrameDecoder:
    """Separa quadros mesmo quando a D2XX entrega dados fragmentados."""

    def __init__(
        self, *, m223_layout: bool = False, testpro_session: bool = False,
    ) -> None:
        self.m223_layout = m223_layout
        self.verify_checksum = testpro_session
        self.awaiting_identification = testpro_session
        self.awaiting_profile = testpro_session
        self.profile_requested = False
        self._buffer = bytearray()
        self.invalid_frames: list[tuple[str, bytes]] = []

    def feed(self, data: bytes) -> list[M231RawTelemetry]:
        self._buffer.extend(data)
        telemetry: list[M231RawTelemetry] = []
        self.invalid_frames = []
        while FRAME_END in self._buffer:
            end = self._buffer.index(FRAME_END)
            frame = bytes(self._buffer[:end])
            del self._buffer[: end + 1]
            if self.awaiting_identification:
                if frame == IDENTIFIED[:-1]:
                    self.awaiting_identification = False
                continue
            if self.awaiting_profile:
                # A pode vir junto com telemetria do perfil anterior.
                if (
                    self.profile_requested and len(frame) == 21
                    and frame.startswith(TESTPRO_PROFILE_PREFIX)
                    and all(byte >= 0x80 for byte in frame[1:])
                    and all(byte <= 0x8F for byte in frame[5::5])
                ):
                    self.awaiting_profile = False
                continue
            if not frame:
                self.invalid_frames.append(("empty", frame))
                continue
            if frame[0] != TELEMETRY_COMMAND:
                self.invalid_frames.append(("unexpected_command", frame))
                continue
            try:
                telemetry.append(decode_telemetry_frame(
                    frame, m223_layout=self.m223_layout, verify_checksum=self.verify_checksum
                ))
            except ValueError:
                self.invalid_frames.append(("invalid_telemetry", frame))
                continue
        if len(self._buffer) > 4096:
            self.invalid_frames.append(("buffer_overflow", bytes(self._buffer)))
            self._buffer.clear()
        return telemetry


class M231ProtocolTrace:
    """Registro opcional e legível da conversa bruta com a controladora."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = (
            Path(path).expanduser()
            if path is not None
            else default_protocol_log_path()
        )
        self.session = uuid.uuid4().hex[:12]
        self._handle = None

    def open(self) -> None:
        if self.path is None or self._handle is not None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._handle = self.path.open("a", encoding="utf-8")
        except OSError:
            self._handle = None

    def write(self, event: str, **fields: object) -> None:
        if self._handle is None:
            return
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())
        millis = int(time.time() * 1000) % 1000
        details = " ".join(f"{key}={value!s}" for key, value in fields.items())
        line = f"{stamp}.{millis:03d} session={self.session} {event}"
        if details:
            line += " " + details
        try:
            self._handle.write(line + "\n")
            self._handle.flush()
        except OSError:
            try:
                self._handle.close()
            except OSError:
                pass
            finally:
                self._handle = None

    def close(self) -> None:
        if self._handle is None:
            return
        try:
            self._handle.close()
        except OSError:
            pass
        finally:
            self._handle = None


TransportFactory = Callable[[str | Path, D2xxConnectionSettings], ByteTransport]


class NativeM231Backend:
    """Controle direto da M231 por D2XX, sem processos auxiliares."""

    is_physical = True

    def __init__(
        self,
        dll_path: str | Path,
        device_index: int = 0,
        device_serial_number: str | None = None,
        calibration: M231Calibration | None = None,
        transport_factory: TransportFactory | None = None,
        connect_timeout_s: float = 2.0,
        protocol_log_path: str | Path | None = None,
    ):
        self.dll_path = Path(dll_path)
        self.device_index = device_index
        self.device_serial_number = device_serial_number or ""
        self.calibration = calibration or M231Calibration()
        self.calibration.validate()
        self.connect_timeout_s = connect_timeout_s
        factory = transport_factory or (
            lambda path, settings: D2xxTransport(
                path,
                settings,
                serial_number=self.device_serial_number,
            )
        )
        self.transport = factory(self.dll_path, D2xxConnectionSettings())
        self.position_min_mm = -100.0
        self.position_max_mm = 100.0
        self.force_limit_kn = math.inf
        self._decoder = M231FrameDecoder(m223_layout=self.calibration.m223_layout)
        self._lock = threading.RLock()
        self._raw: M231RawTelemetry | None = None
        # A posição é relativa à conexão. A tara de carga depende da calibração.
        self._load_zero_counts: int | None = None
        self._position_zero_counts: int | None = None
        self._return_target_mm: float | None = None
        self._return_direction = 0
        self._commanded_speed = 0.0
        self._paused_speed = 0.0
        self._traction_target_force_kn: float | None = None
        self._traction_target_reached = False
        self._last_plan_sample: Sample | None = None
        self._last_frame_monotonic = 0.0
        self._last_motion_position: float | None = None
        self._last_motion_progress_monotonic = 0.0
        self._initial_limit_state: int | None = None
        self._received_byte_count = 0
        self._received_preview = bytearray()
        self._alarm_latched = False
        self._display_unit = "kN"
        self._panel_initialized = False
        self._last_panel_update_monotonic = 0.0
        self._last_panel_bitmap: bytes | None = None
        self._panel_tx_queue: list[tuple[bytes, str]] = []
        self._panel_tx_bitmap: bytes | None = None
        self._panel_next_frame_monotonic = 0.0
        self._telemetry = MachineTelemetry(time.time(), speed_mm_min=0.0)
        self._protocol_trace = M231ProtocolTrace(protocol_log_path)

    def __del__(self) -> None:
        # Alguns consumidores mantêm o backend até o encerramento do processo
        # sem chamar disconnect(); não deixe a alça do arquivo de diagnóstico
        # aberta nesse caso. O transporte físico não é encerrado aqui.
        try:
            self._protocol_trace.close()
        except (AttributeError, OSError):
            pass

    @property
    def mode_name(self) -> str:
        return "Controlador M231 FTDI nativo (USB)"

    def connect(self) -> None:
        self.calibration.validate()
        self._decoder = M231FrameDecoder(
            m223_layout=self.calibration.m223_layout,
            testpro_session=self.calibration.testpro_session,
        )
        self._received_byte_count = 0
        self._received_preview.clear()
        self._protocol_trace.open()
        with self._lock:
            # Reabrir/reconectar inicia uma sessao limpa: nenhum offset,
            # alvo de retorno ou velocidade manual atravessa a fronteira.
            self._raw = None
            self._load_zero_counts = None
            self._position_zero_counts = None
            self._return_target_mm = None
            self._return_direction = 0
            self._commanded_speed = 0.0
            self._paused_speed = 0.0
            self._traction_target_force_kn = None
            self._traction_target_reached = False
            self._last_plan_sample = None
            self._last_frame_monotonic = 0.0
            self._last_motion_position = None
            self._last_motion_progress_monotonic = 0.0
            self._initial_limit_state = None
            self._panel_initialized = False
            self._last_panel_update_monotonic = 0.0
            self._last_panel_bitmap = None
            self._panel_tx_queue.clear()
            self._panel_tx_bitmap = None
            self._panel_next_frame_monotonic = 0.0
            self._telemetry = replace(
                self._telemetry,
                timestamp=time.time(),
                force_kn=0.0,
                position_mm=0.0,
                displacement_mm=0.0,
                speed_mm_min=0.0,
                state=MachineState.OFFLINE,
                hardware_connected=False,
                alarm="",
            )
            try:
                self.transport.open(self.device_index)
            except Exception as error:
                self._trace("ERROR", operation="open", detail=repr(error))
                self._protocol_trace.close()
                raise
            try:
                self._start_session()
            except Exception as error:
                self._trace("ERROR", operation="connect", detail=str(error))
                self.transport.close()
                self._protocol_trace.close()
                raise

    def _start_session(self) -> None:
        if not self.calibration.testpro_session and self.calibration.legacy_panel_enabled:
            self._activate_legacy_panel()
        deadline = time.monotonic() + self.connect_timeout_s
        retry_at = 0.0
        while time.monotonic() < deadline:
            if self._decoder.awaiting_profile:
                now = time.monotonic()
                if self._decoder.awaiting_identification:
                    if now >= retry_at:
                        self._transport_write(IDENTIFY, "identify")
                        retry_at = now + 0.11
                elif not self._decoder.profile_requested or now >= retry_at:
                    self._transport_write(TESTPRO_PROFILE_QUERY, "profile")
                    self._decoder.profile_requested = True
                    retry_at = now + 0.11
            if self._read_hardware():
                self._alarm_latched = False
                self._telemetry = replace(
                    self._telemetry,
                    timestamp=time.time(),
                    state=MachineState.IDLE,
                    hardware_connected=True,
                    alarm="",
                )
                return
            time.sleep(0.01)
        self._trace("CONNECT_TIMEOUT", bytes_received=self._received_byte_count)
        if self._decoder.awaiting_identification:
            detail = "A controladora não confirmou a identificação A da nova sessão."
        elif self._decoder.awaiting_profile:
            detail = "A controladora não confirmou o perfil TESTPro 0x2302 (F)."
        elif self._received_byte_count:
            preview = self._received_preview.hex(" ")
            detail = (
                f"Foram recebidos {self._received_byte_count} bytes em formato inesperado; "
                f"amostra hexadecimal: {preview}."
            )
        else:
            detail = "Nenhum byte foi recebido da controladora."
        raise TimeoutError(
            "A FTDI abriu, mas a controladora M231 nao enviou telemetria valida. "
            + detail
        )

    def disconnect(self) -> None:
        with self._lock:
            if self.transport.is_open:
                try:
                    self._write_speed(0.0)
                finally:
                    self.transport.close()
            self._panel_tx_queue.clear()
            self._panel_tx_bitmap = None
            self._panel_next_frame_monotonic = 0.0
            self._telemetry = replace(
                self._telemetry,
                timestamp=time.time(),
                state=MachineState.OFFLINE,
                hardware_connected=False,
            )
        self._protocol_trace.close()

    def _trace(self, event: str, **fields: object) -> None:
        self._protocol_trace.write(event, **fields)

    def _transport_write(self, payload: bytes, operation: str) -> int:
        self._trace(
            "TX",
            operation=operation,
            length=len(payload),
            hex=payload.hex(" "),
        )
        try:
            written = self.transport.write(payload)
        except Exception as error:
            self._trace("ERROR", operation=f"TX:{operation}", detail=repr(error))
            raise
        return written

    def _activate_legacy_panel(self) -> None:
        """Seleciona as unidades do painel de texto ou o medidor gráfico."""
        if self.calibration.testpro_session:
            units = f"  {self._display_unit:<5}".encode("ascii")
            units += bytes([self.calibration.legacy_panel_meter_id]) + b"  mm    mm/min          "
            frame = encode_command(ord("H"), units)
        else:
            frame = legacy_panel_init_frame(self.calibration.legacy_panel_meter_id)
        self._transport_write(frame, "panel_init")
        self._panel_initialized = True
        self._panel_next_frame_monotonic = (
            time.monotonic() + self.calibration.legacy_panel_init_delay_s
        )

    def configure_limits(self, minimum_mm: float, maximum_mm: float) -> None:
        if minimum_mm >= maximum_mm:
            raise ValueError("O limite minimo deve ser menor que o limite maximo.")
        with self._lock:
            self.position_min_mm = minimum_mm
            self.position_max_mm = maximum_mm

    def configure_safety(self, force_limit_kn: float) -> None:
        if force_limit_kn <= 0:
            raise ValueError("O limite de carga deve ser maior que zero.")
        with self._lock:
            self.force_limit_kn = force_limit_kn

    def configure_target_force(self, target_force_kn: float | None) -> None:
        if target_force_kn is not None and target_force_kn < 0:
            raise ValueError("A carga-alvo nao pode ser negativa.")
        with self._lock:
            self._traction_target_force_kn = target_force_kn
            self._traction_target_reached = False

    def set_display_unit(self, unit: str) -> None:
        """Sincroniza a unidade do painel sem alterar a unidade interna kN."""
        with self._lock:
            if unit not in DISPLAY_UNITS:
                raise ValueError(f"Unidade de carga inválida: {unit}")
            self._display_unit = unit
            if self.transport.is_open:
                if self.calibration.testpro_session:
                    self._activate_legacy_panel()
                if self._raw is not None and self.calibration.legacy_panel_enabled:
                    force, position, _displacement = self._engineering_values(self._raw)
                    self._send_legacy_panel(
                        force,
                        position,
                        self._commanded_speed,
                        force_update=True,
                    )

    def _write_speed(self, speed_mm_min: float) -> None:
        if not self.transport.is_open:
            raise RuntimeError("A controladora M231 nao esta conectada.")
        first, second = motion_frames(speed_mm_min)
        self._transport_write(first, "motion_primary")
        self._transport_write(second, "motion_mirror")
        self._commanded_speed = float(speed_mm_min)
        self._telemetry = replace(
            self._telemetry,
            timestamp=time.time(),
            speed_mm_min=self._commanded_speed,
        )

    def _engineering_values(
        self, raw: M231RawTelemetry
    ) -> tuple[float, float, float]:
        if self._position_zero_counts is None:
            self._position_zero_counts = raw.encoder_counts
        if self._load_zero_counts is None:
            self._load_zero_counts = (
                raw.load_counts if self.calibration.auto_zero_on_connect else 0
            )
        load_delta = raw.load_counts - self._load_zero_counts
        force_kn = load_delta / self.calibration.counts_per_kn(load_delta)
        position_mm = (
            (raw.encoder_counts - self._position_zero_counts)
            * self.calibration.encoder_mm_per_count
            * self.calibration.position_direction
        )
        return force_kn, position_mm, position_mm

    def _read_hardware(self) -> bool:
        with self._lock:
            if not self.transport.is_open:
                return False
            try:
                chunk = self.transport.read_available()
            except Exception as error:
                self._trace("ERROR", operation="RX", detail=repr(error))
                raise
            if chunk:
                self._trace("RX", length=len(chunk), hex=chunk.hex(" "))
                self._received_byte_count += len(chunk)
                preview_space = 64 - len(self._received_preview)
                if preview_space > 0:
                    self._received_preview.extend(chunk[:preview_space])
            frames = self._decoder.feed(chunk) if chunk else []
            for raw in frames:
                self._raw = raw
                self._last_frame_monotonic = time.monotonic()
                force, position, displacement = self._engineering_values(raw)
                now = time.monotonic()
                if self._initial_limit_state is None:
                    self._initial_limit_state = raw.limit_state
                elif (
                    self._commanded_speed
                    and raw.limit_state != self._initial_limit_state
                ):
                    self._stop_from_feedback(
                        "Parada pelo sensor de proximidade/limite da máquina"
                    )
                feedback_timeout = self.calibration.motion_feedback_timeout_s
                if self._commanded_speed and feedback_timeout is not None:
                    if (
                        self._last_motion_position is None
                        or abs(position - self._last_motion_position)
                        > max(self.calibration.encoder_mm_per_count * 0.5, 1e-6)
                    ):
                        self._last_motion_position = position
                        self._last_motion_progress_monotonic = now
                    elif (
                        self._last_motion_progress_monotonic
                        and now - self._last_motion_progress_monotonic
                        >= feedback_timeout
                    ):
                        self._stop_from_feedback(
                            "Parada de segurança: a máquina não confirmou movimento"
                        )
                self._telemetry = replace(
                    self._telemetry,
                    timestamp=time.time(),
                    force_kn=force,
                    position_mm=position,
                    displacement_mm=displacement,
                    speed_mm_min=self._commanded_speed,
                    hardware_connected=True,
                )
                if self.calibration.legacy_panel_enabled:
                    self._send_legacy_panel(force, position, self._commanded_speed)
            if self.calibration.legacy_panel_enabled:
                self._flush_legacy_panel(time.monotonic())
            return bool(frames)

    def _flush_legacy_panel(self, now: float) -> None:
        if not self._panel_tx_queue or now < self._panel_next_frame_monotonic:
            return
        frame, frame_kind = self._panel_tx_queue.pop(0)
        self._transport_write(frame, f"panel_{frame_kind}")
        if frame_kind == "init":
            self._panel_initialized = True
            self._panel_next_frame_monotonic = (
                now + self.calibration.legacy_panel_init_delay_s
            )
        elif frame[0] == LEGACY_PANEL_DATA_COMMANDS[0]:
            self._panel_next_frame_monotonic = (
                now + self.calibration.legacy_panel_i_to_j_delay_s
            )
        else:
            self._panel_next_frame_monotonic = (
                now + self.calibration.legacy_panel_j_to_i_delay_s
            )
        if not self._panel_tx_queue:
            self._last_panel_bitmap = self._panel_tx_bitmap
            self._last_panel_update_monotonic = now
            self._panel_tx_bitmap = None

    def _send_legacy_panel(
        self,
        force_kn: float,
        position_mm: float,
        speed_mm_min: float,
        *,
        force_update: bool = False,
    ) -> None:
        if not self.transport.is_open or not self.calibration.legacy_panel_enabled:
            return
        now = time.monotonic()
        if self.calibration.testpro_session:
            if not self._panel_initialized:
                self._activate_legacy_panel()
            if (
                force_update or not self._last_panel_update_monotonic
                or now - self._last_panel_update_monotonic >= self.calibration.legacy_panel_update_interval_s
            ):
                frame = testpro_panel_frame(force_kn, position_mm, speed_mm_min, self._display_unit)
                self._transport_write(frame, "panel_text")
                self._last_panel_update_monotonic = now
            return
        bitmap = render_legacy_panel_bitmap(
            force_kn,
            position_mm,
            speed_mm_min,
            self._display_unit,
        )
        if self._panel_tx_queue:
            self._flush_legacy_panel(now)
            return
        if (
            not force_update
            and self._last_panel_bitmap == bitmap
            and self._panel_initialized
        ):
            return
        if (
            not force_update
            and self._panel_initialized
            and now - self._last_panel_update_monotonic
            < self.calibration.legacy_panel_update_interval_s
        ):
            return
        queue: list[tuple[bytes, str]] = []
        if not self._panel_initialized:
            queue.append(
                (
                    legacy_panel_init_frame(self.calibration.legacy_panel_meter_id),
                    "init",
                )
            )
        queue.extend((frame, "data") for frame in legacy_panel_data_frames(bitmap))
        self._panel_tx_queue = queue
        self._panel_tx_bitmap = bitmap
        self._panel_next_frame_monotonic = now
        self._flush_legacy_panel(now)

    def _stop_from_feedback(self, reason: str) -> None:
        """Interrompe o comando quando a M231 confirma uma parada externa."""
        if self._commanded_speed:
            self._write_speed(0.0)
        self._return_target_mm = None
        self._return_direction = 0
        self._telemetry = replace(
            self._telemetry,
            timestamp=time.time(),
            speed_mm_min=self._commanded_speed,
            state=MachineState.STOPPED,
            alarm=reason,
        )

    def telemetry(self) -> MachineTelemetry:
        self._read_hardware()
        with self._lock:
            telemetry = self._telemetry
            if (
                self._commanded_speed
                and self._last_frame_monotonic
                and time.monotonic() - self._last_frame_monotonic > 0.75
            ):
                self.emergency_stop("Telemetria da M231 interrompida durante o movimento")
                return self._telemetry
            if (
                telemetry.hardware_connected
                and time.monotonic() - self._last_frame_monotonic > 3.0
            ):
                raise TimeoutError("A controladora M231 deixou de enviar telemetria válida.")
            if abs(telemetry.force_kn) > self.force_limit_kn:
                self.emergency_stop(
                    f"Limite de carga excedido: {telemetry.force_kn:.3f} kN"
                )
                return self._telemetry
            if (
                self._traction_target_force_kn is not None
                # O alvo é do ensaio. O limite de segurança vale também no modo manual.
                and telemetry.state == MachineState.RUNNING
                and self._commanded_speed > 0
                and telemetry.force_kn >= self._traction_target_force_kn
            ):
                self._write_speed(0.0)
                self._traction_target_reached = True
                self._telemetry = replace(
                    self._telemetry,
                    timestamp=time.time(),
                    state=MachineState.RUNNING,
                    alarm="Carga-alvo atingida; tracao mantida.",
                )
                return self._telemetry
            upper_limit_reached = (
                self._commanded_speed > 0
                and telemetry.position_mm >= self.position_max_mm
            )
            lower_limit_reached = (
                self._commanded_speed < 0
                and telemetry.position_mm <= self.position_min_mm
            )
            if upper_limit_reached or lower_limit_reached:
                limit_name = "superior" if upper_limit_reached else "inferior"
                limit_value = (
                    self.position_max_mm if upper_limit_reached else self.position_min_mm
                )
                self._write_speed(0.0)
                self._return_target_mm = None
                self._return_direction = 0
                self._telemetry = replace(
                    self._telemetry,
                    timestamp=time.time(),
                    state=MachineState.STOPPED,
                    alarm=(
                        f"Limite {limit_name} de curso atingido: "
                        f"{limit_value:g} mm"
                    ),
                )
                return self._telemetry
            target = self._return_target_mm
            reached = target is not None and (
                (self._return_direction > 0 and telemetry.position_mm >= target)
                or (self._return_direction < 0 and telemetry.position_mm <= target)
            )
            if reached:
                self._write_speed(0.0)
                self._return_target_mm = None
                self._return_direction = 0
                self._telemetry = replace(
                    self._telemetry, timestamp=time.time(), state=MachineState.IDLE
                )
            return self._telemetry

    def tick(self, delta_s: float | None = None) -> MachineTelemetry:
        return self.telemetry()

    def jog(self, direction: int, speed_mm_min: float) -> None:
        if direction not in (-1, 1):
            raise ValueError("A direcao deve ser -1 ou 1.")
        if speed_mm_min <= 0:
            raise ValueError("A velocidade manual deve ser maior que zero.")
        with self._lock:
            if self._alarm_latched:
                raise RuntimeError("Alarme travado; reconecte a M231 apos verificar a maquina.")
            current_position = self._telemetry.position_mm
            if direction > 0 and current_position >= self.position_max_mm:
                raise ValueError("A maquina ja esta no limite superior de curso.")
            if direction < 0 and current_position <= self.position_min_mm:
                raise ValueError("A maquina ja esta no limite inferior de curso.")
            self._return_target_mm = None
            self._return_direction = 0
            self._write_speed(direction * speed_mm_min)
            self._last_motion_position = current_position
            self._last_motion_progress_monotonic = time.monotonic()
            state = MachineState.JOG_UP if direction > 0 else MachineState.JOG_DOWN
            self._telemetry = replace(
                self._telemetry, timestamp=time.time(), state=state, alarm=""
            )

    def return_position(self, target_position_mm: float, speed_mm_min: float) -> None:
        if speed_mm_min <= 0:
            raise ValueError("A velocidade de retorno deve ser maior que zero.")
        if not self.position_min_mm <= target_position_mm <= self.position_max_mm:
            raise ValueError("A posicao inicial fica fora dos limites configurados.")
        current = self.telemetry().position_mm
        with self._lock:
            if self._alarm_latched:
                raise RuntimeError("Alarme travado; reconecte a M231 apos verificar a maquina.")
            if abs(target_position_mm - current) <= 1e-6:
                self._write_speed(0.0)
                self._telemetry = replace(self._telemetry, state=MachineState.IDLE)
                return
            self._return_target_mm = target_position_mm
            self._return_direction = 1 if target_position_mm > current else -1
            self._write_speed(self._return_direction * speed_mm_min)
            self._last_motion_position = current
            self._last_motion_progress_monotonic = time.monotonic()
            self._telemetry = replace(
                self._telemetry,
                timestamp=time.time(),
                state=MachineState.RETURNING,
                alarm="",
            )

    def _sync_testpro_reading(self) -> None:
        # A tara é a transição entre dois valores G em repouso. A atualização
        # periódica pode ainda não ter exibido a última leitura após a parada.
        self._send_legacy_panel(
            self._telemetry.force_kn, self._telemetry.position_mm,
            self._commanded_speed, force_update=True,
        )

    def zero_position(self) -> None:
        self._read_hardware()
        with self._lock:
            if self._raw is None:
                raise RuntimeError("Nao ha leitura da M231 para zerar a posicao.")
            # Zerar durante jog/retorno deve congelar a máquina na nova
            # referência; caso contrário a próxima telemetria sobrescreve o
            # zero e o mostrador volta a deslocar.
            if self._commanded_speed:
                self._write_speed(0.0)
            if self.calibration.testpro_session and self._telemetry.position_mm:
                self._sync_testpro_reading()
            self._return_target_mm = None
            self._return_direction = 0
            self._position_zero_counts = self._raw.encoder_counts
            self._telemetry = replace(
                self._telemetry,
                position_mm=0.0,
                displacement_mm=0.0,
                state=MachineState.STOPPED,
            )
            if self.calibration.testpro_session:
                self._sync_testpro_reading()

    def zero_force(self) -> None:
        self._read_hardware()
        with self._lock:
            if self._raw is None:
                raise RuntimeError("Nao ha leitura da M231 para zerar a carga.")
            if self.calibration.testpro_session and self._telemetry.force_kn:
                self._sync_testpro_reading()
            self._load_zero_counts = self._raw.load_counts
            self._telemetry = replace(self._telemetry, force_kn=0.0)
            if self.calibration.testpro_session:
                self._sync_testpro_reading()

    def begin_test(self, traction_speed_mm_min: float | None = None) -> None:
        with self._lock:
            if self._alarm_latched:
                raise RuntimeError("Alarme travado; reconecte a M231 apos verificar a maquina.")
            self._last_plan_sample = None
            self._traction_target_reached = False
            if traction_speed_mm_min is not None:
                if traction_speed_mm_min <= 0:
                    raise ValueError("A velocidade de tracao deve ser maior que zero.")
                self._write_speed(traction_speed_mm_min)
            self._telemetry = replace(
                self._telemetry,
                timestamp=time.time(),
                elapsed_s=0.0,
                state=MachineState.RUNNING,
                alarm="",
            )

    def checkpoint_state(self) -> dict[str, object]:
        """Retorna referências físicas necessárias para retomar após reconexão."""
        self._read_hardware()
        with self._lock:
            force = position = displacement = None
            if self._raw is not None:
                force, position, displacement = self._engineering_values(self._raw)
            return {
                "checkpoint_version": 2,
                "position_zero_counts": self._position_zero_counts,
                "load_zero_counts": self._load_zero_counts,
                "raw_encoder_counts": (
                    self._raw.encoder_counts if self._raw is not None else None
                ),
                "raw_load_counts": (
                    self._raw.load_counts if self._raw is not None else None
                ),
                "force_kn": force,
                "position_mm": position,
                "displacement_mm": displacement,
                "captured_at": time.time(),
            }

    def restore_checkpoint(self, state: dict[str, object] | None) -> None:
        """Restaura os zeros absolutos sem fabricar uma leitura de carga/posição."""
        if not state:
            return
        self._read_hardware()
        with self._lock:
            if self._raw is None:
                raise RuntimeError("Nao ha telemetria para restaurar o ensaio M231.")
            position_zero = state.get("position_zero_counts")
            load_zero = state.get("load_zero_counts")
            saved_load = state.get("raw_load_counts")
            saved_encoder = state.get("raw_encoder_counts")
            if position_zero is not None:
                self._position_zero_counts = int(position_zero)
            if load_zero is not None:
                self._load_zero_counts = int(load_zero)
            force, position, displacement = self._engineering_values(self._raw)
            expected_force = state.get("force_kn")
            expected_position = state.get("position_mm")
            if expected_force is None and expected_position is None:
                if saved_load is not None and saved_encoder is not None:
                    load_delta = int(saved_load) - int(self._load_zero_counts or 0)
                    expected_force = load_delta / self.calibration.counts_per_kn(load_delta)
                    expected_position = (
                        (int(saved_encoder) - int(self._position_zero_counts or 0))
                        * self.calibration.encoder_mm_per_count
                        * self.calibration.position_direction
                    )
            if expected_force is not None and expected_position is not None:
                force_tolerance = max(0.05, abs(float(expected_force)) * 0.05)
                position_tolerance = max(0.05, self.calibration.encoder_mm_per_count * 2)
                # A controladora reiniciada pode devolver zero (ou poucos
                # counts) mesmo com o corpo ainda tracionado. Essa detecção
                # precisa ocorrer antes da tolerância: 32 N = 0,032 kN e a
                # tolerância mínima de 0,05 kN não pode transformar o reset
                # em uma leitura válida.
                counters_were_reset = (
                    (saved_load is not None
                     and abs(int(self._raw.load_counts)) <= 1000
                     and abs(int(saved_load)) > 1000)
                    or (saved_encoder is not None
                        and abs(int(self._raw.encoder_counts)) <= 1000
                        and abs(int(saved_encoder)) > 1000)
                )
                if counters_were_reset:
                    if saved_load is not None and abs(int(self._raw.load_counts)) <= 1000:
                        target_delta = self._load_delta_for_force(float(expected_force))
                        self._load_zero_counts = int(self._raw.load_counts) - target_delta
                    if saved_encoder is not None and abs(int(self._raw.encoder_counts)) <= 1000:
                        target_counts = round(
                            float(expected_position)
                            / self.calibration.encoder_mm_per_count
                            / self.calibration.position_direction
                        )
                        self._position_zero_counts = int(self._raw.encoder_counts) - target_counts
                    force, position, displacement = self._engineering_values(self._raw)
                elif (
                    abs(force - float(expected_force)) > force_tolerance
                    or abs(position - float(expected_position)) > position_tolerance
                ):
                    self._write_speed(0.0)
                    self._telemetry = replace(
                        self._telemetry,
                        timestamp=time.time(),
                        force_kn=force,
                        position_mm=position,
                        displacement_mm=displacement,
                        state=MachineState.PAUSED,
                        alarm="Retomada bloqueada: carga/posicao divergente do checkpoint",
                        hardware_connected=True,
                    )
                    raise RuntimeError(
                        "Retomada bloqueada por seguranca: a carga ou a posicao "
                        "reais nao coincidem com o ultimo checkpoint. "
                        "Verifique o pino/mola antes de continuar."
                    )
            self._telemetry = replace(
                self._telemetry,
                timestamp=time.time(),
                force_kn=force,
                position_mm=position,
                displacement_mm=displacement,
                hardware_connected=True,
            )
            # A controladora reiniciada pode voltar com os contadores em zero
            # enquanto a celula continua tracionada. A carga e a posicao do
            # checkpoint sao reapresentadas antes de qualquer movimento.
            if (
                self._traction_target_force_kn is not None
                and force >= self._traction_target_force_kn
            ):
                self._traction_target_reached = True

    def _load_delta_for_force(self, force_kn: float) -> int:
        return round(force_kn * self.calibration.counts_per_kn(force_kn))

    def resume_test(self, sample: Sample, speed_mm_min: float | None) -> None:
        """Rearma a etapa interrompida mantendo a posição real da máquina."""
        with self._lock:
            self._last_plan_sample = sample
            if self._traction_target_reached:
                self._write_speed(0.0)
            elif speed_mm_min is not None and abs(speed_mm_min) > 0:
                self._write_speed(speed_mm_min)
            self._telemetry = replace(
                self._telemetry,
                timestamp=time.time(),
                state=MachineState.RUNNING,
                alarm="",
            )

    def apply_sample(self, sample: Sample) -> None:
        """Converte a trajetoria validada da UI em velocidade fisica assinada."""
        with self._lock:
            if self._alarm_latched:
                return
            # Uma parada confirmada pela controladora nao pode ser rearmada
            # pela proxima amostra do agendador da UI. O operador pode iniciar
            # um novo ensaio explicitamente por begin_test()/jog().
            if self._telemetry.state in (MachineState.STOPPED, MachineState.ALARM):
                return
            previous = self._last_plan_sample
            self._last_plan_sample = sample
            desired_speed = (
                self._commanded_speed
                if previous is None or sample.action == "tracao"
                else 0.0
            )
            if self._traction_target_reached and sample.action == "tracao":
                desired_speed = 0.0
            # A velocidade da tracao e um parametro do programa, nao uma
            # velocidade calculada entre aquisicoes. Como o intervalo pode
            # ser muito maior que o tempo de movimento, usar os pontos da
            # amostra aqui faria 1,3 mm/min, por exemplo, virar 1,0 mm/min.
            # O comando enviado no inicio da tracao deve permanecer ativo ate
            # a carga-alvo, quebra, limite ou parada de seguranca.
            if previous is not None and sample.action in ("compressao", "descompressao"):
                delta_time = sample.time_s - previous.time_s
                if delta_time > 1e-9:
                    desired_speed = (
                        (sample.position_mm - previous.position_mm) / delta_time * 60.0
                    )
            if abs(desired_speed - self._commanded_speed) > 1e-3:
                self._write_speed(desired_speed)
            self._telemetry = replace(
                self._telemetry,
                timestamp=time.time(),
                elapsed_s=sample.time_s,
                state=MachineState.RUNNING,
            )

    def pause(self) -> None:
        with self._lock:
            if self._alarm_latched:
                return
            self._paused_speed = self._commanded_speed
            self._write_speed(0.0)
            self._telemetry = replace(self._telemetry, state=MachineState.PAUSED)

    def resume(self) -> None:
        with self._lock:
            if self._alarm_latched:
                return
            self._write_speed(self._paused_speed)
            self._paused_speed = 0.0
            self._telemetry = replace(self._telemetry, state=MachineState.RUNNING)

    def complete(self) -> None:
        with self._lock:
            self._write_speed(0.0)
            self._telemetry = replace(self._telemetry, state=MachineState.IDLE)

    def stop(self) -> None:
        with self._lock:
            if self.transport.is_open:
                self._write_speed(0.0)
            self._return_target_mm = None
            self._return_direction = 0
            self._telemetry = replace(
                self._telemetry, timestamp=time.time(), state=MachineState.STOPPED
            )

    def emergency_stop(self, reason: str) -> None:
        with self._lock:
            if self.transport.is_open:
                self._write_speed(0.0)
            self._alarm_latched = True
            self._return_target_mm = None
            self._return_direction = 0
            self._telemetry = replace(
                self._telemetry,
                timestamp=time.time(),
                state=MachineState.ALARM,
                alarm=reason,
            )
