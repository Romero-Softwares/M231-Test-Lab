"""Interface móvel do controle remoto M231Pro.

O processo local da estação continua sendo responsável pelo hardware. Este
aplicativo contém somente a interface, o pareamento e o cliente HTTP; nenhuma
importação do projeto Windows é feita em tempo de execução.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import secrets
import time
from typing import Any

import flet as ft
from flet.canvas import Canvas, Line as CanvasLine, Text as CanvasText
import flet_geolocator as ftg
from flet_compat import install_legacy_aliases


install_legacy_aliases()

REMOTE_STATUS_INTERVAL_S = 1.0
REMOTE_HEARTBEAT_INTERVAL_S = 15.0


def is_windows_desktop(page: ft.Page) -> bool:
    """Identifica o cliente Windows, onde nao existe biometria nativa no app."""
    return getattr(page, "platform", None) == ft.PagePlatform.WINDOWS


def format_remote_elapsed(elapsed_s: Any) -> str:
    """Formata o tempo recebido da estacao para o display remoto."""
    try:
        total_seconds = max(0.0, float(elapsed_s))
    except (TypeError, ValueError):
        total_seconds = 0.0
    if total_seconds < 60.0:
        return f"{total_seconds:.2f} s".replace(".", ",")
    whole_seconds = int(total_seconds)
    seconds = whole_seconds % 60
    total_minutes = whole_seconds // 60
    if total_minutes < 60:
        return f"{total_minutes} min {seconds:02d} s"
    minutes = total_minutes % 60
    hours = total_minutes // 60
    return f"{hours} h {minutes:02d} min {seconds:02d} s"


def format_remote_number(value: Any, unit: str) -> str:
    """Formata uma medicao remota sem deixar valores invalidos quebrar a UI."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        number = 0.0
    return f"{number:.2f} {unit}".replace(".", ",")


def format_remote_datetime(value: Any) -> str:
    """Exibe datas da estação no fuso horário local do dispositivo."""
    if not value:
        return "—"
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone().strftime("%d/%m/%Y %H:%M:%S")
    except (TypeError, ValueError):
        return str(value)


def remote_chart_dimensions(viewport_width: Any) -> tuple[float, float]:
    """Calcula dimensoes que cabem no dialogo em celulares e desktops."""
    try:
        available_width = float(viewport_width)
    except (TypeError, ValueError):
        available_width = 360.0
    if available_width <= 0:
        available_width = 360.0

    # O dialogo usa 12 px de margem em cada lado. A folga restante evita que
    # o Canvas seja cortado pelo padding do proprio dialogo no Android.
    chart_width = max(240.0, min(620.0, available_width - 48.0))
    chart_height = 280.0 if chart_width < 420.0 else 330.0
    return chart_width, chart_height


def remote_chart_shapes(
    samples: list[dict[str, Any]], width: float = 620, height: float = 330
) -> list[Any]:
    """Cria um gráfico leve de posição por tempo para o app remoto."""
    left, top, right, bottom = 58.0, 24.0, width - 18.0, height - 42.0
    shapes: list[Any] = [
        CanvasLine(left, top, left, bottom, paint=ft.Paint(color="#98A2B3", stroke_width=1)),
        CanvasLine(left, bottom, right, bottom, paint=ft.Paint(color="#98A2B3", stroke_width=1)),
        # Keep the axis title away from the maximum-value label on small canvases.
        CanvasText(8, height / 2 - 7, "Posição (mm)", style=ft.TextStyle(color="#475467", size=12)),
        CanvasText(right - 45, bottom + 12, "Tempo (s)", style=ft.TextStyle(color="#475467", size=12)),
    ]
    points: list[tuple[float, float, float]] = []
    for item in samples:
        try:
            points.append((float(item["time_s"]), float(item["position_mm"]), float(item.get("force_kn", 0.0))))
        except (KeyError, TypeError, ValueError):
            continue
    if not points:
        shapes.append(CanvasText(width / 2 - 95, height / 2, "Sem aquisições disponíveis", style=ft.TextStyle(color="#667085", size=14)))
        return shapes
    max_time = max(point[0] for point in points) or 1.0
    min_position = min(point[1] for point in points)
    max_position = max(point[1] for point in points)
    position_range = max_position - min_position or 1.0
    for index in range(1, 5):
        y = top + (bottom - top) * index / 5
        shapes.append(CanvasLine(left, y, right, y, paint=ft.Paint(color="#EAECF0", stroke_width=1)))
    for index in range(1, len(points)):
        previous = points[index - 1]
        current = points[index]
        x1 = left + (right - left) * previous[0] / max_time
        x2 = left + (right - left) * current[0] / max_time
        y1 = bottom - (bottom - top) * (previous[1] - min_position) / position_range
        y2 = bottom - (bottom - top) * (current[1] - min_position) / position_range
        shapes.append(CanvasLine(x1, y1, x2, y2, paint=ft.Paint(color="#175CD3", stroke_width=3)))
    shapes.extend(
        [
            CanvasText(left, bottom + 2, f"{min_position:.2f}".replace(".", ","), style=ft.TextStyle(color="#667085", size=10)),
            CanvasText(left, top - 14, f"{max_position:.2f}".replace(".", ","), style=ft.TextStyle(color="#667085", size=10)),
            CanvasText(right - 24, bottom + 2, f"{max_time:.1f}".replace(".", ","), style=ft.TextStyle(color="#667085", size=10)),
        ]
    )
    return shapes


async def main(page: ft.Page) -> None:
    page.title = "M231Pro • Controle remoto"
    page.padding = 0
    # A rolagem global deixa o `content_host` sem limite de altura quando a
    # NavigationBar troca para uma aba que tambem possui rolagem. No Android
    # isso aparece como um bloco infinito e pode empurrar os comandos da aba
    # Ensaio para fora da area visivel. Cada aba ja controla sua propria
    # rolagem, portanto a pagina raiz precisa permanecer limitada.
    page.scroll = None
    page.theme_mode = ft.ThemeMode.LIGHT
    page.bgcolor = "#F3F6FA"
    page.appbar = ft.AppBar(
        title=ft.Row(
            [
                ft.Image(
                    src="icon.png",
                    width=30,
                    height=30,
                    fit=ft.BoxFit.CONTAIN,
                ),
                ft.Column(
                    [
                        ft.Text("M231Pro", size=20, weight=ft.FontWeight.BOLD, color="#FFFFFF"),
                        ft.Text("Controle remoto seguro", size=11, color="#B8C7D9"),
                    ],
                    spacing=0,
                    tight=True,
                ),
            ],
            spacing=10,
        ),
        bgcolor="#0B1624",
        elevation=4,
        automatically_imply_leading=False,
        toolbar_height=68,
    )

    splash_message = ft.Text(
        "Iniciando controle remoto...",
        color=ft.Colors.BLUE_GREY_700,
        size=14,
        text_align=ft.TextAlign.CENTER,
    )
    splash_screen = ft.Container(
        expand=True,
        alignment=ft.alignment.center,
        bgcolor=ft.Colors.WHITE,
        content=ft.Column(
            [
                ft.Image(src="splash.png", width=180, height=180, fit=ft.BoxFit.CONTAIN),
                ft.Container(height=18),
                ft.ProgressRing(color=ft.Colors.BLUE_600, stroke_width=3, width=32, height=32),
                ft.Container(height=10),
                splash_message,
            ],
            alignment=ft.MainAxisAlignment.CENTER,
            horizontal_alignment=ft.CrossAxisAlignment.CENTER,
        ),
    )
    page.add(splash_screen)
    page.update()

    # O primeiro frame precisa aparecer mesmo que uma extensão ou um módulo
    # opcional falhe ao iniciar. Sem este guard, o Android fica apenas com a
    # janela vazia quando o erro ocorre antes da montagem da tela principal.
    await asyncio.sleep(0.15)
    try:
        from api.client import (
            DEFAULT_API_BASE,
            Pairing,
            RemoteApi,
            RemoteApiError,
            parse_pairing_uri,
            request_json,
            wait_command,
        )
        import flet_local_auth as local_auth_module
        import flet_secure_storage as fss
    except Exception as error:
        splash_message.value = f"Não foi possível iniciar o aplicativo.\n{error}"
        splash_message.color = ft.Colors.RED_700
        splash_screen.bgcolor = ft.Colors.RED_50
        page.update()
        return

    storage = fss.SecureStorage()
    # O token do pareamento continua no armazenamento seguro. O desbloqueio
    # do aparelho usa LocalAuthentication, separado do cofre: o caminho
    # biometrico do flutter_secure_storage 10.3.1 pode falhar depois que o
    # processo Android e encerrado e iniciado novamente.
    local_auth = local_auth_module.LocalAuthentication()
    device_lock_preferences = (
        ft.SharedPreferences() if is_windows_desktop(page) else None
    )
    device_unlocked = False
    unlock_in_progress = False
    lifecycle_generation = 0
    start_in_progress = False
    geo = ftg.Geolocator(
        configuration=ftg.GeolocatorConfiguration(
            accuracy=ftg.GeolocatorPositionAccuracy.HIGH,
        )
    )
    pairing: Pairing | None = None
    session_token = ""
    current_run_id = ""
    latest_run_data: dict[str, Any] = {}
    synced_recipe_digest = ""
    connection_enabled = True
    connection_task: asyncio.Task[None] | None = None
    last_connection_error = ""
    next_heartbeat_at = 0.0

    operator_field = ft.TextField(
        label="Operador",
        hint_text="Nome do operador responsável",
        width=340,
        border_radius=12,
        border_color="#D0D5DD",
        focused_border_color="#175CD3",
        filled=True,
        fill_color="#FFFFFF",
        content_padding=14,
    )
    api_field = ft.TextField(
        label="Servidor",
        value=DEFAULT_API_BASE,
        read_only=True,
        width=340,
        border_radius=12,
        border_color="#D0D5DD",
        focused_border_color="#175CD3",
        filled=True,
        fill_color="#FFFFFF",
        content_padding=14,
    )
    recipe_field = ft.TextField(
        label="Receita JSON",
        read_only=True,
        hint_text="Aguardando sincronização com a estação...",
        value="",
        multiline=True,
        min_lines=8,
        max_lines=14,
        border_radius=12,
        border_color="#D0D5DD",
        focused_border_color="#175CD3",
        filled=True,
        fill_color="#FFFFFF",
        content_padding=14,
    )
    status_text = ft.Text(
        "Nenhuma estação vinculada.",
        color="#344054",
        size=14,
        selectable=True,
    )
    feedback_text = ft.Text(
        "Pronto. Informe o operador e leia o QR Code da estação.",
        color="#175CD3",
        size=14,
        selectable=True,
    )
    feedback_title = ft.Text(
        "Tudo pronto",
        color="#175CD3",
        size=13,
        weight=ft.FontWeight.BOLD,
    )

    station_status_block = ft.Container(
        bgcolor="#F8FAFC",
        border=ft.border.all(1, "#E4E7EC"),
        border_radius=12,
        padding=12,
        content=ft.Row(
            [
                ft.Icon(ft.Icons.CHECK_CIRCLE_OUTLINE, color="#027A48", size=19),
                status_text,
            ],
            spacing=10,
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
        ),
    )

    feedback_block = ft.Container(
        bgcolor="#EFF8FF",
        border=ft.border.all(1, "#B2DDFF"),
        border_radius=14,
        padding=14,
        content=ft.Row(
            [
                ft.Container(
                    width=34,
                    height=34,
                    alignment=ft.alignment.center,
                    bgcolor="#D1E9FF",
                    border_radius=10,
                    content=ft.Icon(ft.Icons.INFO_OUTLINE, color="#175CD3", size=19),
                ),
                ft.Column([feedback_title, feedback_text], spacing=3, expand=True),
            ],
            spacing=12,
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
        ),
    )
    refresh_button = ft.OutlinedButton("Atualizar")
    connection_switch = ft.Switch(
        label="Conexão em tempo real",
        value=True,
    )
    release_button = ft.OutlinedButton("Liberar sessão")
    station_card = ft.Card(
        content=ft.Container(
            content=ft.Column(
                [
                    ft.Row(
                        [
                            ft.Icon(ft.Icons.SENSORS, color="#175CD3", size=22),
                            ft.Text(
                                "Estação vinculada",
                                size=18,
                                weight=ft.FontWeight.BOLD,
                                color="#101828",
                            ),
                        ],
                        spacing=8,
                    ),
                    station_status_block,
                    ft.Row(
                        [connection_switch, refresh_button, release_button],
                        wrap=True,
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    ),
                ],
                spacing=10,
            ),
            padding=18,
        ),
        elevation=2,
        visible=True,
    )
    recipe_actions = ft.Column([], spacing=10, visible=False)
    recipe_summary = ft.Text(
        "A receita vigente da estação será exibida aqui após a sincronização.",
        color="#667085",
        size=13,
    )
    machine_state_text = ft.Text(
        "Aguardando conexão com a estação",
        size=22,
        weight=ft.FontWeight.BOLD,
        color="#101828",
    )
    machine_connection_text = ft.Text(
        "Sem estação vinculada",
        size=13,
        color="#667085",
    )
    machine_run_text = ft.Text(
        "Nenhum ensaio preparado",
        size=13,
        color="#667085",
    )
    machine_timing_text = ft.Text("", size=13, color="#475467", selectable=True)
    chart_button = ft.IconButton(
        icon=ft.Icons.INSERT_CHART_OUTLINED,
        tooltip="Abrir gráfico do movimento",
        visible=False,
    )
    machine_load_text = ft.Text("0,00 kN", size=17, weight=ft.FontWeight.BOLD, color="#101828")
    machine_position_text = ft.Text("0,00 mm", size=17, weight=ft.FontWeight.BOLD, color="#101828")
    machine_displacement_text = ft.Text("0,00 mm", size=17, weight=ft.FontWeight.BOLD, color="#101828")
    machine_time_text = ft.Text("0,00 s", size=17, weight=ft.FontWeight.BOLD, color="#101828")

    def metric_block(label: str, value: ft.Text) -> ft.Container:
        return ft.Container(
            bgcolor="#F8FAFC",
            border=ft.border.all(1, "#E4E7EC"),
            border_radius=10,
            padding=10,
            col={"xs": 6, "md": 3},
            content=ft.Column(
                [ft.Text(label, size=12, color="#667085"), value],
                spacing=3,
                tight=True,
            ),
        )

    machine_metrics = ft.ResponsiveRow(
        [
            metric_block("Carga", machine_load_text),
            metric_block("Posi\u00e7\u00e3o", machine_position_text),
            metric_block("Deslocamento", machine_displacement_text),
            metric_block("Tempo", machine_time_text),
        ],
        spacing=8,
        run_spacing=8,
    )
    machine_display = ft.Container(
        bgcolor="#FFFFFF",
        border=ft.border.all(1, "#D0D5DD"),
        border_radius=18,
        padding=18,
        content=ft.Column(
            [
                ft.Row(
                    [
                        ft.Icon(ft.Icons.MONITOR_HEART_OUTLINED, color="#175CD3", size=24),
                        ft.Text(
                            "Display da máquina",
                            size=17,
                            weight=ft.FontWeight.BOLD,
                            color="#101828",
                        ),
                    ],
                    spacing=8,
                ),
                ft.Divider(height=1, color="#E4E7EC"),
                machine_state_text,
                machine_connection_text,
                ft.Row(
                    [
                        ft.Column(
                            [machine_run_text, machine_timing_text],
                            spacing=2,
                            expand=True,
                        ),
                        chart_button,
                    ],
                    vertical_alignment=ft.CrossAxisAlignment.CENTER,
                ),
                machine_metrics,
            ],
            spacing=9,
            tight=True,
        ),
    )

    def make_tab_status(tab_name: str) -> tuple[ft.Text, ft.Container]:
        value = ft.Text(
            "Nenhuma ação executada.",
            color="#475467",
            size=12,
            selectable=True,
            expand=True,
        )
        block = ft.Container(
            bgcolor="#F8FAFC",
            border=ft.border.all(1, "#E4E7EC"),
            border_radius=12,
            padding=10,
            content=ft.Row(
                [
                    ft.Icon(ft.Icons.INFO_OUTLINE, color="#667085", size=18),
                    ft.Column(
                        [
                            ft.Text(
                                f"Status da aba {tab_name}",
                                color="#344054",
                                size=12,
                                weight=ft.FontWeight.BOLD,
                            ),
                            value,
                        ],
                        spacing=2,
                        expand=True,
                    ),
                ],
                spacing=8,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
            ),
        )
        return value, block

    setup_action_status, setup_status_block = make_tab_status("Conectar")
    station_action_status, station_action_status_block = make_tab_status("Estação")
    run_action_status, run_action_status_block = make_tab_status("Ensaio")
    recipe_action_status, recipe_action_status_block = make_tab_status("Receita")
    tab_status_texts = [
        setup_action_status,
        station_action_status,
        run_action_status,
        recipe_action_status,
    ]

    def show_feedback(message: str, *, error: bool = False) -> None:
        for tab_status in tab_status_texts:
            tab_status.value = message
        feedback_text.value = message
        if error:
            feedback_title.value = "Atenção"
            feedback_title.color = "#B42318"
            feedback_text.color = "#B42318"
            feedback_block.bgcolor = "#FEF3F2"
            feedback_block.border = ft.border.all(1, "#FDA29B")
            feedback_block.content.controls[0].bgcolor = "#FEE4E2"
            feedback_block.content.controls[0].content = ft.Icon(
                ft.Icons.ERROR_OUTLINE, color="#B42318", size=19
            )
        else:
            feedback_title.value = "Atualização"
            feedback_title.color = "#027A48"
            feedback_text.color = "#027A48"
            feedback_block.bgcolor = "#ECFDF3"
            feedback_block.border = ft.border.all(1, "#ABEFC6")
            feedback_block.content.controls[0].bgcolor = "#D1FADF"
            feedback_block.content.controls[0].content = ft.Icon(
                ft.Icons.CHECK_CIRCLE_OUTLINE, color="#027A48", size=19
            )

    def update_status(payload: dict[str, Any]) -> None:
        nonlocal synced_recipe_digest, latest_run_data
        station_status = payload.get("status", {})
        if not isinstance(station_status, dict):
            station_status = {}
        state = station_status.get("state", "desconhecido")
        online = "online" if payload.get("online") else "offline"
        station_id = payload.get("station_id", pairing.station_id if pairing else "")
        machine_state_text.value = f"Estado da máquina: {state}"
        machine_connection_text.value = (
            f"Estação {station_id or 'não vinculada'} · conexão {online}"
        )
        run_id = payload.get("run_id") or station_status.get("run_id") or current_run_id
        run_data = station_status.get("run")
        if not isinstance(run_data, dict):
            run_data = payload.get("run")
        if isinstance(run_data, dict):
            latest_run_data = run_data
        run_state = str(latest_run_data.get("state", state)) if latest_run_data else str(state)
        if run_state == "completed":
            machine_run_text.value = f"Ensaio concluído: {run_id or latest_run_data.get('id', '—')}"
        elif run_state in {"cancelled", "faulted"}:
            machine_run_text.value = f"Ensaio encerrado ({run_state}): {run_id or '—'}"
        else:
            machine_run_text.value = (
                f"Ensaio em acompanhamento: {run_id}"
                if run_id
                else "Nenhum ensaio preparado"
            )
        if latest_run_data:
            started_at = format_remote_datetime(latest_run_data.get("started_at"))
            finished_at = format_remote_datetime(latest_run_data.get("finished_at"))
            if latest_run_data.get("finished_at"):
                machine_timing_text.value = f"Início: {started_at}  •  Término: {finished_at}"
            else:
                machine_timing_text.value = f"Início: {started_at}"
            chart_button.visible = bool(
                latest_run_data.get("finished_at") and latest_run_data.get("samples")
            )
        else:
            machine_timing_text.value = ""
            chart_button.visible = False
        if run_state == "completed":
            machine_state_text.value = "Estado da máquina: Ensaio concluído"
        elif run_state == "faulted":
            machine_state_text.value = "Estado da máquina: Ensaio interrompido"
        telemetry = station_status.get("telemetry")
        if not isinstance(telemetry, dict):
            telemetry = payload.get("telemetry")
        if not isinstance(telemetry, dict):
            telemetry = {}
        machine_load_text.value = format_remote_number(telemetry.get("force_kn", 0.0), "kN")
        machine_position_text.value = format_remote_number(telemetry.get("position_mm", 0.0), "mm")
        machine_displacement_text.value = format_remote_number(
            telemetry.get("displacement_mm", 0.0), "mm"
        )
        machine_time_text.value = format_remote_elapsed(telemetry.get("elapsed_s", 0.0))
        status_text.value = (
            f"ID: {station_id}\n"
            f"Conexão: {online} • Estado: {state}\n"
            f"Operador na estação: {payload.get('operator') or 'nenhum'}"
        )

        has_station_recipe = "recipe" in station_status
        station_recipe = station_status.get("recipe")
        envelope_recipe = payload.get("recipe")
        recipe_data = (
            station_recipe
            if isinstance(station_recipe, dict)
            else envelope_recipe
            if isinstance(envelope_recipe, dict)
            else None
        )
        if has_station_recipe and recipe_data is None:
            recipe_field.value = ""
            recipe_summary.value = "Nenhuma receita remota compatível disponível."
            synced_recipe_digest = ""
        elif isinstance(recipe_data, dict) and isinstance(recipe_data.get("steps"), list):
            recipe_digest = station_status.get("recipe_digest") or payload.get("recipe_digest")
            try:
                recipe_field.value = json.dumps(
                    recipe_data,
                    ensure_ascii=False,
                    indent=2,
                )
                recipe_summary.value = (
                    f"{recipe_data.get('name', 'Receita sem nome')} • "
                    f"{len(recipe_data['steps'])} etapa(s)"
                )
                synced_recipe_digest = (
                    str(recipe_digest) if isinstance(recipe_digest, str) else ""
                )
                status_text.value += "\nReceita sincronizada"
                if isinstance(recipe_digest, str) and recipe_digest:
                    status_text.value += f" ({recipe_digest[:12]}...)"
            except (TypeError, ValueError):
                pass

        location_guard = payload.get("location_guard", {})
        if isinstance(location_guard, dict):
            if location_guard.get("configured"):
                status_text.value += (
                    f"\nGeocerca: ativa ({float(location_guard.get('radius_m', 0)):.0f} m)"
                )
            else:
                status_text.value += "\nGeocerca: nao configurada"

    async def current_location() -> dict[str, Any]:
        if not await geo.is_location_service_enabled():
            raise RemoteApiError(
                "Ative a localização do celular para iniciar o ensaio."
            )
        permission = await geo.request_permission()
        permission_name = getattr(permission, "name", str(permission)).upper()
        if permission_name in {"DENIED", "DENIED_FOREVER", "UNABLE", "UNKNOWN"}:
            raise RemoteApiError(
                "Permita localização precisa para iniciar o ensaio."
            )
        position = await geo.get_current_position()
        accuracy_m = float(position.accuracy or 0.0)
        if accuracy_m <= 0:
            raise RemoteApiError("O celular não forneceu a precisão do GPS.")
        timestamp = position.timestamp
        if isinstance(timestamp, datetime):
            if timestamp.tzinfo is None:
                timestamp = timestamp.replace(tzinfo=timezone.utc)
            captured_at = timestamp.timestamp()
        else:
            captured_at = time.time()
        return {
            "latitude": float(position.latitude),
            "longitude": float(position.longitude),
            "accuracy_m": accuracy_m,
            "captured_at": captured_at,
            "mocked": bool(getattr(position, "mocked", False)),
        }

    async def refresh_status(
        _: ft.Event | None = None,
        *,
        automatic: bool = False,
    ) -> None:
        if pairing is None:
            return
        try:
            payload = await asyncio.to_thread(RemoteApi(pairing).status)
            update_status(payload)
            if not automatic:
                show_feedback("Status atualizado.")
        except RemoteApiError as error:
            show_feedback(str(error), error=True)
        page.update()

    async def sync_connection_once() -> None:
        nonlocal session_token, last_connection_error, next_heartbeat_at
        if not device_unlocked or not connection_enabled or pairing is None:
            return
        try:
            api = RemoteApi(pairing)
            payload = await asyncio.to_thread(api.status)
            update_status(payload)
            if session_token and time.monotonic() >= next_heartbeat_at:
                await asyncio.to_thread(api.heartbeat, session_token)
                next_heartbeat_at = time.monotonic() + REMOTE_HEARTBEAT_INTERVAL_S
            last_connection_error = ""
            page.update()
        except RemoteApiError as error:
            if error.status_code == 401 and session_token:
                session_token = ""
                await storage.set("session_token", "")
            message = str(error)
            if message != last_connection_error:
                last_connection_error = message
                show_feedback(message, error=True)
                page.update()

    async def connection_loop() -> None:
        while True:
            await asyncio.sleep(REMOTE_STATUS_INTERVAL_S)
            await sync_connection_once()

    async def toggle_connection(_: ft.Event | None = None) -> None:
        nonlocal connection_enabled, next_heartbeat_at
        connection_enabled = bool(connection_switch.value)
        if connection_enabled:
            next_heartbeat_at = 0.0
            show_feedback("Conexao em tempo real ativada.")
            await sync_connection_once()
        else:
            show_feedback("Conexao em tempo real desligada; atualizacoes pausadas.")
            page.update()

    async def release_session(_: ft.Event | None = None) -> None:
        nonlocal session_token
        if pairing is None or not session_token:
            return
        try:
            await asyncio.to_thread(RemoteApi(pairing).release, session_token)
            session_token = ""
            await storage.set("session_token", "")
            show_feedback("Sessão liberada.")
        except RemoteApiError as error:
            show_feedback(str(error), error=True)
        page.update()

    async def acquire_session(_: ft.Event | None = None) -> None:
        nonlocal session_token
        if pairing is None:
            return
        try:
            if session_token:
                await asyncio.to_thread(RemoteApi(pairing).heartbeat, session_token)
                mark_command_button("session")
                show_feedback("Sessão exclusiva já está ativa.")
                page.update()
                return
            payload = await asyncio.to_thread(RemoteApi(pairing).acquire)
            session_token = str(payload.get("session_token", ""))
            if not session_token:
                raise RemoteApiError("A estação não retornou uma sessão válida.")
            await storage.set("session_token", session_token)
            mark_command_button("session")
            show_feedback("Sessão exclusiva adquirida.")
        except RemoteApiError as error:
            show_feedback(str(error), error=True)
        page.update()

    command_button_by_action: dict[str, Any] = {}
    command_button_colors = {
        "session": "#7F56D9",
        "start": "#12B76A",
        "pause": "#F79009",
        "resume": "#039855",
        "cancel": "#D92D20",
    }

    def command_button_style(action: str, active: bool = False) -> ft.ButtonStyle:
        active_color = command_button_colors.get(action, "#175CD3")
        if active:
            return ft.ButtonStyle(
                color="#FFFFFF",
                bgcolor=active_color,
                side=ft.BorderSide(width=1, color=active_color),
            )
        if action == "start":
            return ft.ButtonStyle(
                color="#FFFFFF",
                bgcolor="#175CD3",
                side=ft.BorderSide(width=1, color="#175CD3"),
            )
        return ft.ButtonStyle(
            color="#344054",
            bgcolor="#FFFFFF",
            side=ft.BorderSide(width=1, color="#D0D5DD"),
        )

    def mark_command_button(action: str) -> None:
        for button_action, button in command_button_by_action.items():
            button.style = command_button_style(
                button_action,
                active=button_action == action,
            )

    async def submit_command(action: str, payload: dict[str, Any]) -> None:
        nonlocal current_run_id
        if pairing is None or not session_token:
            show_feedback("Adquira a sessão antes de enviar comandos.", error=True)
            page.update()
            return
        try:
            api = RemoteApi(pairing)
            command_id = await asyncio.to_thread(api.submit, session_token, action, payload)
            result = await wait_command(api, session_token, command_id)
            current_run_id = str(result.get("run_id", current_run_id))
            update_status(result)
            mark_command_button(action)
            show_feedback(f"Comando {action} concluído.")
        except (RemoteApiError, ValueError, json.JSONDecodeError) as error:
            show_feedback(str(error), error=True)
        page.update()

    async def validate_recipe(_: ft.Event) -> None:
        show_feedback(
            "A receita é configurada na estação e apenas sincronizada neste app.",
            error=True,
        )
        page.update()

    async def prepare_recipe(_: ft.Event) -> None:
        show_feedback(
            "Prepare a receita na estação; o app somente sincroniza e executa.",
            error=True,
        )
        page.update()

    def close_recipe_dialog(_: ft.Event | None = None) -> None:
        page.close(recipe_dialog)

    def open_recipe_dialog(_: ft.Event | None = None) -> None:
        page.show_dialog(recipe_dialog)

    initial_chart_width, initial_chart_height = remote_chart_dimensions(
        getattr(page, "width", None)
    )
    chart_canvas = Canvas(
        shapes=remote_chart_shapes([]),
        width=initial_chart_width,
        height=initial_chart_height,
    )

    def close_chart_dialog(_: ft.Event | None = None) -> None:
        page.close(chart_dialog)

    def open_chart_dialog(_: ft.Event | None = None) -> None:
        samples = latest_run_data.get("samples", []) if latest_run_data else []
        chart_width, chart_height = remote_chart_dimensions(getattr(page, "width", None))
        chart_canvas.width = chart_width
        chart_canvas.height = chart_height
        chart_canvas.shapes = remote_chart_shapes(
            samples if isinstance(samples, list) else [],
            width=chart_width,
            height=chart_height,
        )
        chart_container.height = chart_height
        chart_container.width = chart_width
        chart_content.height = chart_height + 28
        chart_content.width = chart_width
        page.show_dialog(chart_dialog)

    chart_container = ft.Container(
        width=initial_chart_width,
        height=initial_chart_height,
        content=chart_canvas,
    )
    chart_content = ft.Container(
        width=initial_chart_width,
        height=initial_chart_height + 28,
        content=ft.Column(
            [
                ft.Text(
                    "Posição em função do tempo durante o ensaio.",
                    color="#667085",
                    size=13,
                ),
                chart_container,
            ],
            spacing=10,
            horizontal_alignment=ft.CrossAxisAlignment.CENTER,
            tight=True,
        ),
    )
    chart_dialog = ft.AlertDialog(
        modal=True,
        bgcolor="#FFFFFF",
        elevation=8,
        shape=ft.RoundedRectangleBorder(radius=22),
        inset_padding=ft.Padding.symmetric(horizontal=12, vertical=24),
        content_padding=ft.Padding.symmetric(horizontal=12, vertical=8),
        title=ft.Row(
            [
                ft.Icon(ft.Icons.INSERT_CHART_OUTLINED, color="#175CD3", size=24),
                ft.Text(
                    "Movimento da máquina",
                    size=20,
                    weight=ft.FontWeight.BOLD,
                    color="#101828",
                ),
            ],
            spacing=10,
        ),
        content=chart_content,
        actions=[ft.TextButton("Fechar", on_click=close_chart_dialog)],
        actions_alignment=ft.MainAxisAlignment.END,
    )
    chart_button.on_click = open_chart_dialog

    recipe_dialog = ft.AlertDialog(
        modal=True,
        bgcolor="#FFFFFF",
        elevation=8,
        shape=ft.RoundedRectangleBorder(radius=22),
        title=ft.Row(
            [
                ft.Icon(ft.Icons.RECEIPT_LONG_OUTLINED, color="#175CD3", size=24),
                ft.Text(
                    "Receita do ensaio",
                    size=20,
                    weight=ft.FontWeight.BOLD,
                    color="#101828",
                ),
            ],
            spacing=10,
        ),
        content=ft.Container(
            width=620,
            content=ft.Column(
                [
                    ft.Text(
                        "Somente leitura: esta receita vem da estação e não pode ser editada no celular.",
                        color="#667085",
                        size=13,
                    ),
                    recipe_field,
                ],
                spacing=12,
                scroll=ft.ScrollMode.AUTO,
            ),
        ),
        actions=[
            ft.TextButton("Fechar", on_click=close_recipe_dialog),
        ],
        actions_alignment=ft.MainAxisAlignment.END,
    )

    start_buttons: list[ft.Control] = []

    async def start_run(_: ft.Event) -> None:
        nonlocal start_in_progress
        if start_in_progress:
            return
        if not synced_recipe_digest:
            show_feedback("Sincronize uma receita configurada na estação antes de iniciar.", error=True)
            page.update()
            return
        start_in_progress = True
        for button in start_buttons:
            button.disabled = True
        page.update()
        try:
            show_feedback("Desbloqueie com a biometria para confirmar o início...")
            page.update()
            authenticated_at = time.monotonic()
            if not await unlock_device(force=True) or not device_unlocked:
                show_feedback("O início foi cancelado: autenticação não confirmada.", error=True)
                return
            show_feedback("Autenticação confirmada. Preparando o ensaio...")
            page.update()
            location = await current_location()
            remaining_delay = 2.0 - (time.monotonic() - authenticated_at)
            if remaining_delay > 0:
                await asyncio.sleep(remaining_delay)
            await submit_command(
                "start",
                {
                    "recipe_digest": synced_recipe_digest,
                    "operator_confirmed": True,
                    "location": location,
                },
            )
        except (RemoteApiError, RuntimeError, ValueError) as error:
            show_feedback(str(error), error=True)
            page.update()
        finally:
            start_in_progress = False
            for button in start_buttons:
                button.disabled = False
            page.update()

    async def run_action(action: str, _: ft.Event) -> None:
        if not current_run_id:
            show_feedback("Não há ensaio preparado.", error=True)
            page.update()
            return
        await submit_command(action, {"run_id": current_run_id})

    async def handle_scan(raw_value: str) -> None:
        nonlocal pairing
        await remove_operator_focus()
        try:
            values = parse_pairing_uri(raw_value)
            operator = (operator_field.value or "").strip()
            if not operator:
                raise ValueError("Informe o nome do operador antes de ler o QR Code.")
            controller_id = f"m231-tablet-{secrets.token_hex(4)}"
            result = await asyncio.to_thread(
                request_json,
                "POST",
                f"{values['api_base']}/pairing/claim",
                body={
                    "station_id": values["station_id"],
                    "pairing_id": values["pairing_id"],
                    "pairing_code": values["pairing_code"],
                    "controller_id": controller_id,
                    "operator": operator,
                },
            )
            pairing = Pairing(
                api_base=values["api_base"],
                station_id=values["station_id"],
                access_token=str(result["access_token"]),
                controller_id=controller_id,
                operator=operator,
            )
            await storage.set("api_base", pairing.api_base)
            await storage.set("station_id", pairing.station_id)
            await storage.set("access_token", pairing.access_token)
            await storage.set("controller_id", pairing.controller_id)
            await storage.set("operator", pairing.operator)
            api_field.value = pairing.api_base
            station_card.visible = True
            recipe_actions.visible = True
            await refresh_status()
            select_tab(1)
            show_feedback("Estação vinculada com sucesso; o QR não pode ser reutilizado.")
        except (ValueError, KeyError, RemoteApiError) as error:
            show_feedback(str(error), error=True)
        page.update()

    def start_scanner(_: ft.Event) -> None:
        page.run_task(remove_operator_focus)
        try:
            from gui.qr_camera import abrir_camera_qr
        except Exception as error:
            show_feedback(f"Câmera indisponível nesta instalação: {error}", error=True)
            page.update()
            return

        def handle_camera_error(message: str) -> None:
            show_feedback(message, error=True)
            page.update()

        opened = abrir_camera_qr(
            page,
            on_decoded=lambda value: page.run_task(handle_scan, value),
            on_error=handle_camera_error,
        )
        if opened:
            show_feedback("Câmera pronta para leitura.")
        page.update()

    connection_switch.on_change = toggle_connection
    refresh_button.on_click = refresh_status
    release_button.on_click = release_session
    recipe_actions.controls = [
        ft.Row(
            [
                ft.Icon(ft.Icons.TUNE, color="#175CD3", size=22),
                ft.Text(
                    "Operação",
                    size=18,
                    weight=ft.FontWeight.BOLD,
                    color="#101828",
                ),
            ],
            spacing=8,
        ),
        ft.Container(
            bgcolor="#FFFFFF",
            border=ft.border.all(1, "#E4E7EC"),
            border_radius=16,
            padding=16,
            content=ft.Column(
                [
                    ft.Text(
                        "Receita vigente",
                        size=14,
                        weight=ft.FontWeight.BOLD,
                        color="#344054",
                    ),
                    recipe_summary,
                    ft.OutlinedButton(
                        "Abrir receita do ensaio",
                        icon=ft.Icons.RECEIPT_LONG_OUTLINED,
                        on_click=open_recipe_dialog,
                    ),
                ],
                spacing=10,
            ),
        ),
        ft.Row(
            [
                ft.OutlinedButton("Adquirir sessão", on_click=acquire_session),
            ],
            wrap=True,
        ),
        ft.Row(
            [
                ft.FilledButton("Iniciar", on_click=start_run),
                ft.OutlinedButton("Pausar", on_click=lambda e: run_action("pause", e)),
                ft.OutlinedButton("Retomar", on_click=lambda e: run_action("resume", e)),
                ft.OutlinedButton("Cancelar", on_click=lambda e: run_action("cancel", e)),
            ],
            wrap=True,
        ),
    ]

    run_session_button = ft.OutlinedButton(
        "Adquirir sessão",
        style=command_button_style("session"),
        on_click=acquire_session,
    )
    run_start_button = ft.FilledButton(
        "Iniciar ensaio",
        style=command_button_style("start"),
        on_click=start_run,
    )
    run_pause_button = ft.OutlinedButton(
        "Pausar",
        style=command_button_style("pause"),
        on_click=lambda e: run_action("pause", e),
    )
    run_resume_button = ft.OutlinedButton(
        "Retomar",
        style=command_button_style("resume"),
        on_click=lambda e: run_action("resume", e),
    )
    run_cancel_button = ft.OutlinedButton(
        "Cancelar",
        style=command_button_style("cancel"),
        on_click=lambda e: run_action("cancel", e),
    )
    command_button_by_action.update(
        {
            "session": run_session_button,
            "start": run_start_button,
            "pause": run_pause_button,
            "resume": run_resume_button,
            "cancel": run_cancel_button,
        }
    )
    start_buttons.extend(
        [
            recipe_actions.controls[-1].controls[0],
            run_start_button,
        ]
    )
    run_actions = ft.Column(
        [
            ft.Container(
                bgcolor="#FFFFFF",
                border=ft.border.all(1, "#E4E7EC"),
                border_radius=16,
                padding=16,
                content=ft.Column(
                    [
                        ft.Text(
                            "Comandos do ensaio",
                            size=16,
                            weight=ft.FontWeight.BOLD,
                            color="#101828",
                        ),
                        ft.Row(
                            [run_session_button, run_start_button],
                            wrap=True,
                        ),
                        ft.Row(
                            [run_pause_button, run_resume_button, run_cancel_button],
                            wrap=True,
                        ),
                    ],
                    spacing=10,
                    tight=True,
                ),
            ),
        ],
        spacing=12,
        tight=True,
    )

    saved_configuration_loaded = False

    async def load_saved() -> None:
        nonlocal pairing, saved_configuration_loaded
        if not device_unlocked or saved_configuration_loaded:
            return
        try:
            # Leituras individuais e sequenciais evitam readAll no backend
            # Windows e impedem que um token de sessao da instancia anterior
            # seja reutilizado depois de o aplicativo ser encerrado.
            saved: dict[str, str] = {}
            for key in (
                "api_base",
                "station_id",
                "access_token",
                "controller_id",
                "operator",
            ):
                saved[key] = str(await storage.get(key) or "")
            if not saved.get("station_id") or not saved.get("access_token"):
                saved_configuration_loaded = True
                return
            pairing = Pairing(
                api_base=saved.get("api_base", DEFAULT_API_BASE),
                station_id=saved["station_id"],
                access_token=saved["access_token"],
                controller_id=saved.get("controller_id", "m231-tablet-saved"),
                operator=saved.get("operator", ""),
            )
            # A sessao ja nasce vazia em cada processo. Nao a zere aqui:
            # esta funcao tambem pode ser alcancada durante uma reautenticacao
            # e o token atual precisa sobreviver a confirmacao do inicio.
            saved_configuration_loaded = True
            api_field.value = pairing.api_base
            operator_field.value = pairing.operator
            station_card.visible = True
            recipe_actions.visible = True
            await refresh_status()
        except Exception as error:
            show_feedback(f"Não foi possível carregar o vínculo salvo: {error}", error=True)
        page.update()

    def notification_block(
        message: str,
        *,
        title: str,
        icon: str,
        background: str,
        foreground: str,
        border_color: str,
    ) -> ft.Container:
        return ft.Container(
            bgcolor=background,
            border=ft.border.all(1, border_color),
            border_radius=14,
            padding=14,
            content=ft.Row(
                [
                    ft.Container(
                        width=34,
                        height=34,
                        alignment=ft.alignment.center,
                        bgcolor=border_color,
                        border_radius=10,
                        content=ft.Icon(icon, color=foreground, size=19),
                    ),
                    ft.Column(
                        [
                            ft.Text(
                                title,
                                color=foreground,
                                size=13,
                                weight=ft.FontWeight.BOLD,
                            ),
                            ft.Text(message, color=foreground, size=13),
                        ],
                        spacing=3,
                        expand=True,
                    ),
                ],
                spacing=12,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
            ),
        )

    secure_note = ft.Container(
        bgcolor="#F8F9FC",
        border=ft.border.all(1, "#E4E7EC"),
        border_radius=12,
        padding=12,
        content=ft.Row(
            [
                ft.Icon(ft.Icons.LOCK_OUTLINE, color="#667085", size=18),
                ft.Text(
                    "O vínculo fica salvo com segurança neste dispositivo.",
                    color="#667085",
                    size=13,
                    expand=True,
                ),
            ],
            spacing=8,
        ),
    )

    unlock_button = ft.FilledButton(
        "Autenticar novamente",
        icon=ft.Icons.FINGERPRINT,
    )
    lock_screen = ft.Container(
        expand=True,
        bgcolor="#F3F6FA",
        alignment=ft.alignment.center,
        padding=24,
        content=ft.Column(
            [
                ft.Icon(ft.Icons.LOCK_OUTLINE, color="#175CD3", size=38),
                unlock_button,
            ],
            horizontal_alignment=ft.CrossAxisAlignment.CENTER,
            spacing=14,
        ),
    )
    page.overlay.append(lock_screen)

    async def unlock_device(
        _: ft.Event | None = None,
        *,
        force: bool = False,
    ) -> bool:
        nonlocal device_unlocked, unlock_in_progress, lifecycle_generation
        if (device_unlocked and not force) or unlock_in_progress:
            return device_unlocked
        was_unlocked = device_unlocked
        lifecycle_generation += 1
        unlock_in_progress = True
        unlock_button.disabled = True
        if force:
            lock_screen.visible = True
        page.update()
        try:
            if device_lock_preferences is not None:
                probe = await device_lock_preferences.get("device_auth_probe")
                if probe is None:
                    await device_lock_preferences.set(
                        "device_auth_probe", "m231pro-device-lock-v1"
                    )
            else:
                authenticated = await local_auth.authenticate(
                    "Desbloquear M231Pro",
                    biometric_only=False,
                    sensitive_transaction=True,
                    persist_across_backgrounding=False,
                )
                if not authenticated:
                    raise RuntimeError("A autenticação do aparelho foi cancelada.")
            device_unlocked = True
            lock_screen.visible = False
            await load_saved()
            return True
        except Exception:
            device_unlocked = was_unlocked
            lock_screen.visible = not device_unlocked
            return False
        finally:
            unlock_in_progress = False
            unlock_button.disabled = False
            page.update()

    def handle_lifecycle(event: ft.AppLifecycleStateChangeEvent) -> None:
        nonlocal lifecycle_generation
        state = getattr(getattr(event, "state", None), "name", str(getattr(event, "state", ""))).lower()
        if state in {"paused", "inactive", "hidden"}:
            lifecycle_generation += 1
            if not unlock_in_progress:
                page.run_task(relock_device, lifecycle_generation)
        elif state == "resumed" and not device_unlocked:
            page.run_task(unlock_device)

    async def relock_device(generation: int) -> None:
        nonlocal device_unlocked
        if unlock_in_progress or generation != lifecycle_generation:
            return
        device_unlocked = False
        lock_screen.visible = True
        page.update()

    unlock_button.on_click = unlock_device
    page.on_app_lifecycle_state_change = handle_lifecycle

    async def remove_operator_focus() -> None:
        """Move o foco para um controle sem teclado antes de trocar de tela."""
        try:
            await scan_station_button.focus()
        except Exception:
            # O foco não pode impedir o pareamento em plataformas sem foco nativo.
            return

    scan_station_button = ft.FilledButton(
        "Ler QR Code da estação",
        icon=ft.Icons.QR_CODE_SCANNER,
        on_click=start_scanner,
    )
    setup_view = ft.Column(
        [
            notification_block(
                "Informe o operador e conecte uma estação lendo o QR Code.",
                title="Comece por aqui",
                icon=ft.Icons.LINK,
                background="#FFFFFF",
                foreground="#344054",
                border_color="#D0D5DD",
            ),
            ft.Container(
                bgcolor="#FFFFFF",
                border=ft.border.all(1, "#E4E7EC"),
                border_radius=16,
                padding=16,
                content=ft.Column(
                    [
                        ft.Text(
                            "Configuração",
                            size=17,
                            weight=ft.FontWeight.BOLD,
                            color="#101828",
                        ),
                        ft.Row(
                            [operator_field, api_field],
                            wrap=True,
                            spacing=12,
                            run_spacing=8,
                        ),
                        scan_station_button,
                        secure_note,
                    ],
                    spacing=12,
                ),
            ),
            setup_status_block,
        ],
        spacing=14,
        expand=True,
        scroll=ft.ScrollMode.AUTO,
    )

    station_view = ft.Column(
        [
            ft.Text(
                "Estação",
                size=22,
                weight=ft.FontWeight.BOLD,
                color="#101828",
            ),
            ft.Text(
                "Acompanhe a comunicação e atualize o estado da máquina.",
                color="#667085",
                size=13,
            ),
            station_card,
            station_action_status_block,
        ],
        spacing=12,
        expand=True,
        scroll=ft.ScrollMode.AUTO,
    )

    recipe_view = ft.Column(
        [
            ft.Text(
                "Receita do ensaio",
                size=22,
                weight=ft.FontWeight.BOLD,
                color="#101828",
            ),
            ft.Text(
                "A estação configura a receita; o app apenas sincroniza e executa.",
                color="#667085",
                size=13,
            ),
            ft.Container(
                bgcolor="#FFFFFF",
                border=ft.border.all(1, "#E4E7EC"),
                border_radius=16,
                padding=16,
                content=ft.Column(
                    [
                        ft.Row(
                            [
                                ft.Icon(ft.Icons.RECEIPT_LONG_OUTLINED, color="#175CD3"),
                                ft.Text(
                                    "Receita vigente",
                                    size=17,
                                    weight=ft.FontWeight.BOLD,
                                    color="#101828",
                                ),
                            ],
                            spacing=8,
                        ),
                        recipe_summary,
                        ft.Row(
                            [
                                ft.OutlinedButton(
                                    "Ver receita sincronizada",
                                    icon=ft.Icons.RECEIPT_LONG_OUTLINED,
                                    on_click=open_recipe_dialog,
                                ),
                                ft.OutlinedButton(
                                    "Atualizar sincronização",
                                    icon=ft.Icons.SYNC,
                                    on_click=refresh_status,
                                ),
                            ],
                            wrap=True,
                        ),
                    ],
                    spacing=12,
                ),
            ),
            recipe_action_status_block,
        ],
        spacing=12,
        expand=True,
        scroll=ft.ScrollMode.AUTO,
    )

    run_view = ft.Column(
        [
            ft.Text(
                "Acompanhamento do ensaio",
                size=22,
                weight=ft.FontWeight.BOLD,
                color="#101828",
            ),
            machine_display,
            run_actions,
            run_action_status_block,
            feedback_block,
        ],
        spacing=12,
        expand=True,
        scroll=ft.ScrollMode.AUTO,
    )

    tab_views = [setup_view, station_view, run_view, recipe_view]
    # A aba precisa receber uma altura finita antes de ativar a rolagem. O
    # host e um Container flexivel dentro de uma Column flexivel; assim o
    # Column rolavel da aba Ensaio nao pode crescer infinitamente nem empurrar
    # os comandos para fora da janela.
    content_host = ft.Container(
        expand=True,
        padding=16,
        alignment=ft.Alignment.TOP_LEFT,
    )
    safe_content = ft.Column(
        [content_host],
        expand=True,
        spacing=0,
    )
    navigation_bar = ft.NavigationBar(
        destinations=[
            ft.NavigationBarDestination(
                icon=ft.Icons.SETTINGS_OUTLINED,
                selected_icon=ft.Icons.SETTINGS,
                label="Conectar",
            ),
            ft.NavigationBarDestination(
                icon=ft.Icons.SENSORS_OUTLINED,
                selected_icon=ft.Icons.SENSORS,
                label="Estação",
            ),
            ft.NavigationBarDestination(
                icon=ft.Icons.MONITOR_HEART_OUTLINED,
                selected_icon=ft.Icons.MONITOR_HEART,
                label="Ensaio",
            ),
            ft.NavigationBarDestination(
                icon=ft.Icons.RECEIPT_LONG_OUTLINED,
                selected_icon=ft.Icons.RECEIPT_LONG,
                label="Receita",
            ),
        ],
        selected_index=0,
        bgcolor="#FFFFFF",
        indicator_color="#D1E9FF",
    )

    def select_tab(index: int) -> None:
        if index < 0 or index >= len(tab_views):
            return
        navigation_bar.selected_index = index
        content_host.content = tab_views[index]
        page.update()

    def handle_tab_change(event: ft.Event) -> None:
        select_tab(int(event.control.selected_index))

    navigation_bar.on_change = handle_tab_change
    page.navigation_bar = navigation_bar
    content_host.content = tab_views[0]
    page.add(ft.SafeArea(content=safe_content, minimum_padding=0, expand=True))

    splash_screen.visible = False
    page.update()
    page.run_task(unlock_device)
    page.run_task(connection_loop)


if __name__ == "__main__":
    ft.run(main, assets_dir="assets")
