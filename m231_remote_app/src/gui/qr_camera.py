"""Leitor QR nativo; os frames são processados localmente no dispositivo."""

from __future__ import annotations

import base64
import binascii
from collections.abc import Callable

try:
    import cv2
    import numpy as np
except ImportError:  # pragma: no cover - permite diagnóstico no PC sem extras
    cv2 = None
    np = None

try:
    import flet as ft
    import flet_camera as fc
    from flet_compat import install_legacy_aliases

    install_legacy_aliases()
except ImportError:  # pragma: no cover - o build instala essas dependências
    ft = None
    fc = None

try:
    import flet_permission_handler as fph
except ImportError:  # pragma: no cover - permissão pode ser concedida pelo SO
    fph = None


def camera_qr_supported(page: object) -> bool:
    if cv2 is None or np is None or fc is None or ft is None:
        return False
    platform = getattr(page, "platform", None)
    platform_name = getattr(platform, "name", str(platform)).upper()
    return bool(getattr(page, "web", False)) or platform_name in {
        "ANDROID",
        "IOS",
        "WEB",
    }


def abrir_camera_qr(
    page: object,
    on_decoded: Callable[[str], None],
    on_error: Callable[[str], None],
) -> bool:
    """Abre a câmera e chama ``on_decoded`` sem enviar imagens para a nuvem."""

    if not camera_qr_supported(page):
        on_error("Câmera nativa indisponível nesta instalação do aplicativo.")
        return False

    state = {
        "closed": False,
        "streaming": False,
        "processing": False,
        "sensor_orientation": 0,
    }
    # No celular usado em produção, o CameraPreview nativo chega invertido
    # mesmo com a orientação de captura bloqueada em retrato. A rotação é
    # aplicada somente à imagem e não à camada do overlay; em 180 graus a
    # área ocupada permanece 300x533 e não cria faixa lateral.
    detector = cv2.QRCodeDetector()

    viewport_width = 300
    viewport_height = 400
    default_surface_height = viewport_width * (16 / 9)
    preview_surface = ft.Container(
        width=viewport_width,
        height=default_surface_height,
        top=(viewport_height - default_surface_height) / 2,
    )

    camera_overlay = ft.Container(
        width=viewport_width,
        height=viewport_height,
        alignment=ft.alignment.center,
        content=ft.Column(
            [
                ft.Container(
                    bgcolor="#CC0B1624",
                    border_radius=12,
                    padding=10,
                    content=ft.Row(
                        [
                            ft.Icon(ft.Icons.QR_CODE_SCANNER, color="#BAE6FD", size=18),
                            ft.Text(
                                "Aponte para o QR Code",
                                size=13,
                                weight=ft.FontWeight.BOLD,
                                color=ft.Colors.WHITE,
                            ),
                        ],
                        spacing=8,
                    ),
                ),
                ft.Container(
                    width=250,
                    height=250,
                    border=ft.border.all(2, "#7DD3FC"),
                    border_radius=18,
                    shadow=ft.BoxShadow(
                        blur_radius=18,
                        spread_radius=2,
                        color="#66000000",
                    ),
                ),
                ft.Container(
                    bgcolor="#99000000",
                    border_radius=12,
                    padding=10,
                    content=ft.Text(
                        "Centralize o código dentro da moldura",
                        size=12,
                        color=ft.Colors.WHITE,
                        text_align=ft.TextAlign.CENTER,
                    ),
                ),
            ],
            spacing=14,
            horizontal_alignment=ft.CrossAxisAlignment.CENTER,
        ),
    )
    preview = fc.Camera(
        width=viewport_width,
        height=default_surface_height,
        preview_enabled=True,
    )
    # O CameraPreview do pacote já corrige a orientação do sensor no Android.
    # Não aplicar outra rotação aqui: em aparelhos compatíveis isso duplica a
    # correção e deixa a prévia novamente de cabeça para baixo.
    preview_surface.content = preview

    # CameraPreview mantém a proporção nativa do sensor. Em retrato, uma
    # câmera 16:9 precisa de 300x533 dentro do viewport 300x400; expandir a
    # câmera diretamente para 300x400 cria a faixa preta na lateral. A
    # superfície é dimensionada pela proporção real e o viewport recorta o
    # excesso, como um ImageFit.COVER.
    camera_viewport = ft.Stack(
        width=viewport_width,
        height=viewport_height,
        controls=[preview_surface, camera_overlay],
        clip_behavior=ft.ClipBehavior.ANTI_ALIAS,
    )

    dialog = ft.AlertDialog(
        modal=True,
        bgcolor="#FFFFFF",
        elevation=8,
        shape=ft.RoundedRectangleBorder(radius=22),
        title=ft.Row(
            [
                ft.Container(
                    width=34,
                    height=34,
                    alignment=ft.alignment.center,
                    bgcolor="#E0F2FE",
                    border_radius=10,
                    content=ft.Icon(ft.Icons.QR_CODE_SCANNER, color="#0284C7", size=20),
                ),
                ft.Column(
                    [
                        ft.Text(
                            "Ler QR Code",
                            size=20,
                            weight=ft.FontWeight.BOLD,
                            color="#101828",
                        ),
                        ft.Text(
                            "Vincule uma estação com segurança",
                            size=12,
                            color="#667085",
                        ),
                    ],
                    spacing=1,
                    expand=True,
                ),
            ],
            spacing=10,
        ),
        content=ft.Container(
            width=viewport_width,
            height=viewport_height,
            bgcolor=ft.Colors.BLACK,
            border_radius=18,
            clip_behavior=ft.ClipBehavior.ANTI_ALIAS,
            content=camera_viewport,
        ),
        actions=[
            ft.TextButton("Cancelar", on_click=lambda _: page.run_task(close)),
        ],
        actions_alignment=ft.MainAxisAlignment.END,
    )

    async def close() -> None:
        if state["closed"]:
            return
        state["closed"] = True
        if state["streaming"]:
            try:
                await preview.stop_image_stream()
            except Exception:
                pass
            state["streaming"] = False
        try:
            await preview.unlock_capture_orientation()
        except Exception:
            pass
        page.close(dialog)

    async def fail(message: str) -> None:
        await close()
        on_error(message)

    async def complete(raw_value: str) -> None:
        if state["closed"]:
            return
        await close()
        on_decoded(raw_value)

    def decode_frame(data: object) -> str | None:
        if isinstance(data, str):
            try:
                data = base64.b64decode(data)
            except (ValueError, binascii.Error):
                return None
        if not isinstance(data, (bytes, bytearray, memoryview)):
            return None
        frame = cv2.imdecode(np.frombuffer(bytes(data), dtype=np.uint8), cv2.IMREAD_COLOR)
        if frame is None:
            return None
        rotation = state["sensor_orientation"]
        # O mesmo dispositivo que entrega o preview de ponta-cabeça também
        # pode entregar os frames do stream invertidos. Mantenha 180° como
        # candidato fixo, além das orientações informadas pelo sensor.
        rotations = [0, 180]
        if rotation in {90, 180, 270}:
            rotations.extend([rotation, (360 - rotation) % 360])
        for angle in dict.fromkeys(rotations):
            candidate = frame
            if angle == 90:
                candidate = cv2.rotate(frame, cv2.ROTATE_90_CLOCKWISE)
            elif angle == 180:
                candidate = cv2.rotate(frame, cv2.ROTATE_180)
            elif angle == 270:
                candidate = cv2.rotate(frame, cv2.ROTATE_90_COUNTERCLOCKWISE)
            raw_value, _, _ = detector.detectAndDecode(candidate)
            if raw_value:
                return raw_value.strip()
        return None

    def on_stream_image(event: object) -> None:
        if state["closed"] or state["processing"]:
            return
        state["processing"] = True
        try:
            raw_value = decode_frame(getattr(event, "bytes", None))
            if raw_value:
                page.run_task(complete, raw_value)
                return
            state["processing"] = False
        except Exception as exc:
            state["processing"] = False
            page.run_task(fail, f"Não foi possível ler o QR Code: {exc}")

    def on_camera_state(event: object) -> None:
        # O evento informa a proporção do buffer antes do primeiro frame.
        # Como o preview fica travado em retrato, a proporção exibida é a
        # inversa da proporção paisagem entregue pelo sensor.
        sensor_ratio = getattr(event, "aspect_ratio", None)
        try:
            sensor_ratio = float(sensor_ratio)
        except (TypeError, ValueError):
            return
        if sensor_ratio <= 0:
            return
        surface_height = viewport_width * sensor_ratio
        preview.width = viewport_width
        preview.height = surface_height
        preview_surface.width = viewport_width
        preview_surface.height = surface_height
        preview_surface.top = (viewport_height - surface_height) / 2
        page.update()

    preview.on_stream_image = on_stream_image
    preview.on_state_change = on_camera_state

    async def start() -> None:
        try:
            if fph is not None:
                permission_status = await fph.PermissionHandler().request(
                    fph.Permission.CAMERA
                )
                if getattr(permission_status, "name", "") not in {"GRANTED", "LIMITED"}:
                    await fail("A permissão da câmera não foi concedida.")
                    return
            cameras = await preview.get_available_cameras()
            if not cameras:
                await fail("Nenhuma câmera disponível no dispositivo.")
                return
            camera = next(
                (
                    item
                    for item in cameras
                    if str(
                        getattr(
                            getattr(item, "lens_direction", None),
                            "value",
                            getattr(item, "lens_direction", ""),
                        )
                    ).lower().rsplit(".", 1)[-1]
                    == "back"
                ),
                cameras[0],
            )
            sensor_orientation = int(getattr(camera, "sensor_orientation", 0) or 0) % 360
            state["sensor_orientation"] = sensor_orientation
            await preview.initialize(
                description=camera,
                resolution_preset=fc.ResolutionPreset.MEDIUM,
                enable_audio=False,
                image_format_group=fc.ImageFormatGroup.JPEG,
            )
            try:
                await preview.lock_capture_orientation(ft.DeviceOrientation.PORTRAIT_UP)
            except Exception:
                pass
            # O plugin já entrega a prévia orientada pelo dispositivo. Girar o
            # controle aqui também gira o overlay e deixa a moldura desalinhada.
            # A orientação do sensor é usada somente no decodificador acima.
            if not await preview.supports_image_streaming():
                await fail("A câmera não oferece leitura de imagem neste dispositivo.")
                return
            await preview.start_image_stream()
            state["streaming"] = True
            page.update()
        except Exception as exc:
            await fail(f"Não foi possível iniciar a câmera: {exc}")

    page.open(dialog)
    page.run_task(start)
    return True
