from __future__ import annotations

from dataclasses import dataclass, field
import math
import struct
from typing import NamedTuple


FRAME_END = 0x0D
TELEMETRY_COMMAND = 0x7F
ENCODER_MM_PER_COUNT = 0.01
# Perfil da cópia TESTPro Compress da bancada, ajustado pela captura de
# 12/12/2026: 326106 contagens corresponderam a 4,802 kN no TESTPro.
# Não usar como calibração física.
COMPRESS_MM_PER_COUNT = 0.0000234
COMPRESS_COUNTS_PER_KN = 67_913.0
DISPLAY_UNIT_COMMAND = ord("U")
LEGACY_IDENTIFY_COMMAND = ord("A")
LEGACY_INFO_COMMAND = ord("F")
LEGACY_SESSION_RESET_COMMAND = ord("R")
LEGACY_PANEL_INIT_COMMAND = ord("H")
LEGACY_PANEL_TEXT_COMMAND = ord("G")
LEGACY_PANEL_DATA_COMMANDS = (ord("I"), ord("J"))
LEGACY_PANEL_WIDTH = 128
LEGACY_PANEL_HEIGHT = 64
LEGACY_PANEL_BYTES = LEGACY_PANEL_WIDTH * LEGACY_PANEL_HEIGHT // 8
VIRTUAL_ZERO_POSITION_COMMAND = ord("P")
VIRTUAL_ZERO_FORCE_COMMAND = ord("F")
VIRTUAL_SESSION_RESET_COMMAND = ord("R")
VIRTUAL_POSITION_ZERO_STATUS = 0x80
VIRTUAL_FORCE_ZERO_STATUS = 0x40

# TESTPro, classe bo. Os métodos de movimento repetem o quadro com código +40.
MOTION_MIRRORS = {str(i): chr(ord("0") + i + 40) for i in range(10)}
MOTION_PRIMARY = {mirror: primary for primary, mirror in MOTION_MIRRORS.items()}
LEGACY_PAYLOAD_SIZES = {
    "A": 4, "0": 4, **dict.fromkeys("12345678", 8), "9": 36,
    ":": 16, **dict.fromkeys("<=>?@AB", 4), "C": 68, "F": 16,
    **dict.fromkeys("GHIJ", 32),
}
LEGACY_PAYLOAD_SIZES.update({
    mirror: LEGACY_PAYLOAD_SIZES[primary] for primary, mirror in MOTION_MIRRORS.items()
})


def encode_7bit_block(raw: bytes) -> bytes:
    if len(raw) != 4:
        raise ValueError("O bloco M231 deve conter quatro bytes.")
    high_bits = 0x80
    encoded = bytearray(5)
    for index, value in enumerate(raw):
        encoded[index] = (value & 0x7F) | 0x80
        high_bits |= ((value >> 7) & 1) << index
    encoded[4] = high_bits
    return bytes(encoded)


def decode_7bit_block(encoded: bytes) -> bytes:
    if len(encoded) != 5:
        raise ValueError("O bloco M231 codificado deve conter cinco bytes.")
    high_bits = encoded[4]
    return bytes(
        (encoded[index] & 0x7F) | (((high_bits >> index) & 1) << 7)
        for index in range(4)
    )


def encode_frame(command: int, payload: bytes) -> bytes:
    if not 0 <= command <= 0x7F:
        raise ValueError("Comando M231 invalido.")
    if len(payload) % 4:
        raise ValueError("O payload deve ser multiplo de quatro bytes.")
    body = b"".join(
        encode_7bit_block(payload[offset : offset + 4])
        for offset in range(0, len(payload), 4)
    )
    return bytes((command,)) + body + bytes((FRAME_END,))


def legacy_identify_reply(request: bytes) -> bytes:
    """Responde ao quadro de identificação A do TESTPro no USB emulado."""
    if len(request) != 4:
        raise ValueError("A identificação requer quatro bytes.")
    # A requisição transporta um identificador, mês, dia e byte de mistura.
    # A resposta devolve o identificador e os dois bytes de modelo 'ld'.
    mixed_id, _, _, mix = bytes(a ^ b for a, b in zip(request, b"\x75\xdb\x7e\xfa"))
    reply = bytes((mixed_id, ord("l") ^ mix, ord("d") ^ mix, mix))
    return encode_frame(
        LEGACY_IDENTIFY_COMMAND,
        bytes(a ^ b for a, b in zip(reply, b"\x95\xfa\x78\x39")),
    )


def legacy_info_mode(request: bytes) -> int:
    if len(request) != 16:
        raise ValueError("A consulta de perfil requer 16 bytes.")
    return (request[0] ^ 0x7D) ^ (request[3] ^ 0xEF)


def legacy_info_reply(request: bytes) -> bytes:
    """Informa o perfil solicitado, sem simular valores auxiliares desconhecidos."""
    mode = legacy_info_mode(request)
    # O componente isolado usa 10. A janela Compress seleciona o modo 2
    # e espera a família 0x23 no byte alto.
    profile = struct.pack("<IIII", 0x2300 + mode if mode else 10, 0, 0, 0)
    mask = bytes.fromhex("95 fa 78 39 9a 78 56 34 ab 89 67 45 bc 9a 78 56")
    return encode_frame(LEGACY_INFO_COMMAND, bytes(a ^ b for a, b in zip(profile, mask)))


def virtual_zero_frame(kind: str) -> bytes:
    """Monta um comando de zeragem aceito somente pelo emulador USB."""
    commands = {
        "position": VIRTUAL_ZERO_POSITION_COMMAND,
        "force": VIRTUAL_ZERO_FORCE_COMMAND,
    }
    try:
        command = commands[kind]
    except KeyError as error:
        raise ValueError("Tipo de zeragem virtual invalido.") from error
    return encode_frame(command, b"\x00\x00\x00\x00")


def virtual_session_reset_frame() -> bytes:
    """Solicita uma sessao virtual nova sem alterar o protocolo fisico."""
    return encode_frame(VIRTUAL_SESSION_RESET_COMMAND, b"\x00\x00\x00\x00")


def for_m223_usb(frame: bytes) -> bytes:
    """M223Pro usa posição no bloco 4 e grande deformação no 5.

    O transporte compartilhado original do M231 usa a ordem inversa.
    Cada bloco já codificado tem cinco bytes, incluindo sua máscara.
    """
    if len(frame) == 37 and frame[0] == TELEMETRY_COMMAND:
        return frame[:16] + frame[21:26] + frame[16:21] + frame[26:]
    return frame


def telemetry_frame(
    *,
    load_counts: int,
    encoder_counts: int,
    position_analog_counts: int = 0,
    extensometer_counts: int = 0,
    auxiliary_counts: int = 0,
    status_1: int = 0,
    status_2: int = 0,
    control_state: int = 0,
    limit_state: int = 0,
) -> bytes:
    """Cria o quadro 0x7f/37 bytes que o backend fisico ja decodifica."""
    payload = struct.pack(
        "<iiiiiBBBB",
        load_counts,
        position_analog_counts,
        extensometer_counts,
        auxiliary_counts,
        encoder_counts,
        status_1,
        status_2,
        control_state,
        limit_state,
    )
    # TESTPro soma os 24 bytes decodificados antes de aceitar a amostra.
    # A troca dos blocos de posição no USB não altera essa soma.
    trailer = struct.pack("<B3x", sum(payload) & 0xFF)
    return encode_frame(TELEMETRY_COMMAND, payload + trailer)


class DecodedCommand(NamedTuple):
    """Comando M231 decodificado, incluindo o payload do painel legado."""

    channel: str
    value: float
    payload: bytes = b""

    @property
    def primary(self) -> str:
        return MOTION_PRIMARY.get(self.channel, self.channel)

    @property
    def targets(self) -> tuple[int, ...]:
        if self.primary in "123456789":
            return struct.unpack("<8i" if self.primary == "9" else "<i", self.payload[4:])
        if self.channel == ":":
            return struct.unpack("<4i", self.payload)
        return ()


def decode_host_frame(frame: bytes) -> DecodedCommand | None:
    """Decodifica um quadro sem CR, distinguindo o F virtual pelo tamanho."""
    if not frame:
        return None
    channel = chr(frame[0])
    size = LEGACY_PAYLOAD_SIZES.get(channel)
    if channel in "PRU" or (channel == "F" and len(frame) == 6):
        size = 4
    if size is None or len(frame) != 1 + size // 4 * 5:
        return None
    if any(byte < 0x80 for byte in frame[1:]) or any(byte > 0x8F for byte in frame[5::5]):
        return None
    raw = b"".join(decode_7bit_block(frame[i:i + 5]) for i in range(1, len(frame), 5))
    primary = MOTION_PRIMARY.get(channel, channel)
    value = 0.0
    if primary in MOTION_MIRRORS:
        value = struct.unpack_from("<f", raw)[0]
        if not math.isfinite(value):
            return None
    elif channel in "<=>?@U":
        value = float(struct.unpack("<i", raw)[0])
        if channel == "U" and value not in range(4):
            return None
    elif channel in "PRF" and size == 4:
        # Uma consulta F truncada não pode zerar a célula de carga.
        if raw != bytes(4):
            return None
        return DecodedCommand(channel, 0.0)
    elif channel == "B":
        value = float(raw[0])
    return DecodedCommand(channel, value, raw)


class CommandDecoder:
    """Separa comandos de controle e do painel enviados pela D2XX."""

    def __init__(self) -> None:
        self._buffer = bytearray()
        self.rejected = 0

    @property
    def pending_bytes(self) -> int:
        return len(self._buffer)

    def feed_frames(self, data: bytes) -> list[DecodedCommand]:
        self._buffer.extend(data)
        commands: list[DecodedCommand] = []
        while FRAME_END in self._buffer:
            end = self._buffer.index(FRAME_END)
            frame = bytes(self._buffer[:end])
            del self._buffer[: end + 1]
            # TESTPro às vezes envia os sete primeiros bytes de G e repete
            # o quadro completo. Só descarte o prefixo se for idêntico.
            if (
                len(frame) == 7 + 41  # G de 42 bytes sem o terminador
                and frame[0] == LEGACY_PANEL_TEXT_COMMAND
                and frame[:7] == frame[7:14]
            ):
                frame = frame[7:]
            command = decode_host_frame(frame)
            if command is None:
                self.rejected += 1
            else:
                commands.append(command)
        if len(self._buffer) > 4096:
            self._buffer.clear()
            self.rejected += 1
        return commands

    def feed(self, data: bytes) -> list[tuple[str, float]]:
        """API legada: retorna apenas canal e valor dos comandos."""
        return [(command.channel, command.value) for command in self.feed_frames(data)]


@dataclass
class MachineModel:
    position_mm: float = 0.0
    encoder_position_mm: float = 0.0
    force_kn: float = 0.0
    speed_mm_min: float = 0.0
    stiffness_kn_mm: float = 0.05
    # A compressao da M231 desce e aparece como encoder negativo.
    contact_position_mm: float = -1.0
    load_counts_per_kn: float = 65_000.0
    testpro_compress: bool = field(default=False, init=False)

    _pending_status_1: int = 0
    _position_zero_encoder_mm: float = field(default=0.0, init=False, repr=False)
    _configured_contact_position_mm: float = field(default=-1.0, init=False, repr=False)
    _contact_encoder_mm: float = field(default=-1.0, init=False, repr=False)
    _compression_direction: int = field(default=-1, init=False, repr=False)
    _target_encoder_mm: float | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        self._configured_contact_position_mm = self.contact_position_mm
        self._contact_encoder_mm = self.contact_position_mm
        self._compression_direction = -1 if self.contact_position_mm < 0 else 1

    def reset_session(self) -> None:
        """Descarta posicao, carga e velocidade da sessao anterior."""
        self.position_mm = 0.0
        self.encoder_position_mm = 0.0
        self.force_kn = 0.0
        self.speed_mm_min = 0.0
        self._position_zero_encoder_mm = 0.0
        self.contact_position_mm = self._configured_contact_position_mm
        self._contact_encoder_mm = self._configured_contact_position_mm
        self._compression_direction = -1 if self._configured_contact_position_mm < 0 else 1
        self._pending_status_1 = 0
        self.testpro_compress = False
        self._target_encoder_mm = None

    def set_speed(self, speed_mm_min: float) -> None:
        if not math.isfinite(speed_mm_min):
            raise ValueError("A velocidade deve ser um numero finito.")
        self._target_encoder_mm = None
        self.speed_mm_min = speed_mm_min

    def move_to_load(self, speed_mm_min: float, target_counts: int) -> None:
        """Projeção linear do alvo 7/8 no modelo virtual de contato unilateral."""
        self.set_speed(0.0)
        scale = self.stiffness_kn_mm * self.active_load_counts_per_kn
        if target_counts < 0 or scale <= 0 or target_counts == self.load_counts:
            return
        target = self._contact_encoder_mm + self._compression_direction * target_counts / scale
        if (target - self.encoder_position_mm) * speed_mm_min <= 0:
            return
        self.set_speed(speed_mm_min)
        self._target_encoder_mm = target

    def apply_command(self, channel: str, speed_mm_min: float) -> None:
        if channel in ("0", "X"):
            self.set_speed(speed_mm_min)

    def zero_position(self) -> None:
        self._position_zero_encoder_mm = self.encoder_position_mm
        self.position_mm = 0.0
        self.contact_position_mm = self._contact_encoder_mm - self._position_zero_encoder_mm
        # A zeragem muda a referência exibida, não o contador físico do
        # encoder. Isso mantém o valor bruto coerente com o software host.
        self.set_speed(0.0)
        self._pending_status_1 |= VIRTUAL_POSITION_ZERO_STATUS

    def zero_force(self) -> None:
        if self._target_encoder_mm is not None:
            self.set_speed(0.0)
        self._contact_encoder_mm = self.encoder_position_mm
        self.contact_position_mm = self.position_mm
        self.force_kn = 0.0
        self._pending_status_1 |= VIRTUAL_FORCE_ZERO_STATUS

    def step(self, delta_s: float) -> None:
        if delta_s < 0:
            raise ValueError("O intervalo nao pode ser negativo.")
        displacement = self.speed_mm_min * delta_s / 60.0
        next_encoder = self.encoder_position_mm + displacement
        target = self._target_encoder_mm
        if target is not None and (next_encoder - target) * self.speed_mm_min >= 0:
            next_encoder = target
            self.set_speed(0.0)
        next_position = next_encoder - self._position_zero_encoder_mm
        self.encoder_position_mm = next_encoder
        self.position_mm = next_position
        if self._compression_direction < 0:
            compression = max(0.0, self._contact_encoder_mm - self.encoder_position_mm)
        else:
            compression = max(0.0, self.encoder_position_mm - self._contact_encoder_mm)
        self.force_kn = compression * self.stiffness_kn_mm

    @property
    def encoder_counts(self) -> int:
        # O TESTPro apresenta o sentido oposto ao eixo interno do emulador.
        # Descida negativa precisa ser enviada como movimento positivo ao host.
        if self.testpro_compress:
            return round(-self.position_mm / COMPRESS_MM_PER_COUNT)
        return round(-self.encoder_position_mm / ENCODER_MM_PER_COUNT)

    @property
    def active_load_counts_per_kn(self) -> float:
        return COMPRESS_COUNTS_PER_KN if self.testpro_compress else self.load_counts_per_kn

    @property
    def load_counts(self) -> int:
        return round(self.force_kn * self.active_load_counts_per_kn)

    def frame(self) -> bytes:
        frame = telemetry_frame(
            load_counts=self.load_counts,
            encoder_counts=self.encoder_counts,
            status_1=self._pending_status_1,
        )
        self._pending_status_1 = 0
        return frame
