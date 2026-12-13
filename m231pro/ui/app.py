from __future__ import annotations

import csv
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import queue
import secrets
import threading
import time
import tempfile
import tkinter as tk
import tkinter.font as tkfont
from tkinter import filedialog, messagebox, ttk

from PIL import Image, ImageColor, ImageDraw, ImageTk

from m231pro.config import (
    APP_ICON,
    DATA_ROOT,
    DRIVER_ROOT,
    LAST_IMPORTED_PROGRAM,
    PROJECT_ROOT,
    RESULTS_DATABASE,
)
from m231pro.core.reporting import (
    ReportPreviewPage,
    generate_run_report_pdf,
    report_filename,
    report_preview_pages,
)
from m231pro.core.process_control import terminate_other_m231pro_processes
from m231pro.core.storage import ResultsRepository
from m231pro.hardware.backend import (
    LocalMachineBackend,
    MachineController,
    MachineState,
    MachineTelemetry,
)
from m231pro.hardware.ftdi import (
    FT_FLAGS_OPENED,
    FtdiProbeResult,
    probe_project_ftdi,
    select_m231_device,
)
from m231pro.hardware.m231 import M231Calibration, NativeM231Backend
from m231pro.i18n import available_languages, get_language, language_name, set_language, tr
from remote_control.identity import machine_credential, station_id
from remote_control.pairing import (
    STATION_HEARTBEAT_INTERVAL_S,
    complete_station_command,
    fetch_station_command,
    render_qr_png,
    request_pairing,
    send_station_heartbeat,
)
from remote_control.models import Recipe, StationPolicy

from m231pro.core.simulation import (
    FORCE_UNITS,
    Sample,
    SimulationEngine,
    TractionEngine,
    SPECIMEN_TYPES,
    TestProgram,
    TestStep,
    compression_return_template,
    cyclic_template,
    traction_pin_template,
    traction_spring_template,
    force_from_kn,
    force_to_kn,
    motion_target_position,
    displacement_for_display,
    position_for_display,
    oriented_displacement,
)


ACTION_LABELS = {
    "compressao": "Compressão",
    "tracao": "Tração",
    "descompressao": "Descompressão/retorno",
    "manter": "Manter posição",
    "aguardar_descompressao": "Espera antes da descompressão",
    "aguardar_etapa": "Espera após a etapa",
    "limite_seguranca": "PARADA POR CARGA",
}
SPECIMEN_LABELS = {
    "compressao": "Compressão",
    "tracao_pino": "Tração — pino",
    "tracao_mola": "Tração — mola",
}
LABEL_ACTIONS = {
    label: action
    for action, label in ACTION_LABELS.items()
    if action not in ("aguardar_descompressao", "aguardar_etapa", "limite_seguranca")
}


def specimen_label(value: str) -> str:
    return tr(SPECIMEN_LABELS.get(value, value))


def specimen_key(value: str) -> str:
    for key, label in SPECIMEN_LABELS.items():
        if value in (key, label, tr(label)):
            return key
    return value

AUTO_CONNECT_INITIAL_DELAY_MS = 250
AUTO_CONNECT_RETRY_MS = 3000
CONNECT_RESULT_POLL_MS = 50
REMOTE_HEARTBEAT_INTERVAL_MS = int(STATION_HEARTBEAT_INTERVAL_S * 1000)
REMOTE_COMMAND_POLL_MS = 500


def apply_application_icon(window: tk.Misc) -> None:
    """Aplica o icone do produto e o herda nas novas janelas Tk."""
    if not APP_ICON.is_file():
        return
    try:
        window.wm_iconbitmap(default=str(APP_ICON))
    except (OSError, tk.TclError):
        # Mantem a interface utilizavel em plataformas sem suporte a arquivos ICO.
        pass


@dataclass(frozen=True)
class HardwareConnectionAttempt:
    probe: FtdiProbeResult
    backend: NativeM231Backend | None = None
    error: Exception | None = None


def machine_connection_presentation(
    result: FtdiProbeResult | None,
) -> tuple[str, str]:
    """Separa o estado da maquina da disponibilidade do sistema local."""
    if result is not None and result.devices:
        selected = select_m231_device(result.devices)
        if selected is None or selected.flags & FT_FLAGS_OPENED:
            return tr("Máquina offline"), result.message
        return (tr("Conex\u00e3o OK"), tr("Conex\u00e3o OK"))

    diagnostic = result.message if result is not None else tr("Nenhuma maquina conectada.")
    return (
        tr("MÁQUINA OFFLINE - sistema disponível"),
        f"{diagnostic} {tr('O sistema continua funcionando normalmente em modo local.')}",
    )


def current_machine_connection_presentation(machine: object | None) -> tuple[str, str]:
    """Retorna o estado exibido sem perder uma conexao ja estabelecida."""
    backend = getattr(machine, "backend", None)
    if getattr(backend, "is_physical", False):
        return tr("Conex\u00e3o OK"), tr("Conex\u00e3o OK")
    return machine_connection_presentation(None)


def remaining_delay_ms(sample_time_s: float, started_at: float, now: float) -> int:
    """Retorna quanto falta para exibir uma amostra no tempo real correto."""
    return max(0, math.ceil((started_at + sample_time_s - now) * 1000))


def format_acquisition_interval(program: TestProgram) -> str:
    if program.specimen_type == "compressao":
        return f"{program.acquisition_interval_mm:g} mm"
    return f"{program.acquisition_interval_s:g} s"


def format_distance_mm(value: float) -> str:
    number = f"{value:.2f}".replace(".", ",")
    return "0,00 mm" if number == "-0,00" else f"{number} mm"


def format_csv_number(value: float) -> str:
    """Formata medições sem zeros decimais artificiais ou -0."""
    rounded = round(float(value), 6)
    if abs(rounded) < 1e-12:
        rounded = 0.0
    return f"{rounded:.6f}".rstrip("0").rstrip(".")


def format_duration_display(duration_h: float) -> str:
    """Exibe durações curtas em segundos e as demais em horas."""
    duration_h = float(duration_h)
    if 0 <= duration_h < 1:
        return f"{format_csv_number(duration_h * 3600.0)} s"
    return f"{format_csv_number(duration_h)} h"


def format_elapsed_display(elapsed_s: float) -> str:
    """Exibe o tempo do ensaio com unidades progressivas e legíveis."""
    total_seconds = max(0.0, float(elapsed_s))
    if total_seconds < 60.0:
        return f"{total_seconds:.2f} s".replace(".", ",")

    total_whole_seconds = int(total_seconds)
    seconds = total_whole_seconds % 60
    total_minutes = total_whole_seconds // 60
    if total_minutes < 60:
        return f"{total_minutes} min {seconds:02d} s"

    minutes = total_minutes % 60
    hours = total_minutes // 60
    return f"{hours} h {minutes:02d} min {seconds:02d} s"


def format_local_datetime(value: object) -> str:
    """Converte timestamps persistidos em UTC para o fuso local do sistema."""
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone().strftime("%d/%m/%Y %H:%M:%S")
    except (TypeError, ValueError):
        return str(value)


def format_stage_status(cycle: int, cycles: int, action: str, step: int) -> str:
    """Exibe o estado sem tratar a amostra inicial como etapa programada."""
    status = f"{tr('Ciclo')} {cycle}/{cycles} · {tr(ACTION_LABELS.get(action, 'Início'))}"
    if action == "inicio" or step <= 0:
        return status
    return f"{status} · {tr('etapa')} {step}"


def format_force(value_kn: float, unit: str = "kN", decimals: int | None = None) -> str:
    """Formata uma carga interna em kN na unidade selecionada."""
    converted = force_from_kn(value_kn, unit)
    if decimals is None:
        number = format_csv_number(converted)
    else:
        number = f"{converted:.{decimals}f}".replace(".", ",")
    return f"{number} {unit}"


def format_chart_force(value: float, unit: str = "kN") -> str:
    """Formata a carga que acompanha cada ponto de aquisicao no grafico."""
    return format_force(value, unit)


def acquired_samples(samples: list[Sample]) -> list[Sample]:
    """Mantém uma única definição dos pontos exibidos e exportados."""
    return [sample for sample in samples if sample.acquired]


def chart_position_marks(
    samples: list[Sample], actions: set[str] | None = None
) -> list[float]:
    """Retorna posições únicas, permitindo separar compressão e retorno."""
    return sorted(
        {
            round(float(sample.position_mm), 6)
            for sample in samples
            if actions is None or sample.action in actions
        }
    )


def spaced_chart_marks(
    positions: list[float],
    position_min: float,
    position_max: float,
    plot_height: float,
    min_spacing_px: float = 22.0,
) -> list[float]:
    """Reduz apenas os rótulos do eixo para que textos vizinhos não se sobreponham."""
    unique_positions = sorted({round(float(position), 6) for position in positions})
    if len(unique_positions) <= 1 or position_max <= position_min or plot_height <= 0:
        return unique_positions

    minimum_position_gap = min_spacing_px * (position_max - position_min) / plot_height
    selected = [unique_positions[0]]
    for position in unique_positions[1:-1]:
        if position - selected[-1] >= minimum_position_gap:
            selected.append(position)

    final_position = unique_positions[-1]
    if final_position - selected[-1] >= minimum_position_gap:
        selected.append(final_position)
    elif len(selected) == 1:
        selected[0] = final_position
    else:
        selected[-1] = final_position
    return selected


def maximize_main_window(window: tk.Tk) -> None:
    """Abre a janela principal maximizada no Windows."""
    window.state("zoomed")


def center_window_on_screen(window: tk.Misc) -> None:
    """Centraliza uma janela usando o tamanho solicitado pelos seus controles."""
    window.update_idletasks()
    width = window.winfo_reqwidth()
    height = window.winfo_reqheight()
    x = max(0, (window.winfo_screenwidth() - width) // 2)
    y = max(0, (window.winfo_screenheight() - height) // 2)
    window.geometry(f"{width}x{height}+{x}+{y}")


def _preview_color(color: tuple[float, float, float]) -> str:
    values = [max(0, min(255, round(component * 255))) for component in color]
    return "#" + "".join(f"{value:02x}" for value in values)


def draw_report_preview_page(canvas: tk.Canvas, page: ReportPreviewPage) -> None:
    """Desenha no Tk a mesma página vetorial usada para gerar o PDF."""
    canvas.delete("all")
    canvas_width = max(canvas.winfo_width(), 1)
    canvas_height = max(canvas.winfo_height(), 1)
    padding = 24.0
    available_width = max(canvas_width - 2 * padding, 1)
    available_height = max(canvas_height - 2 * padding, 1)
    scale = min(available_width / page.width, available_height / page.height)
    origin_x = (canvas_width - page.width * scale) / 2
    origin_y = (canvas_height - page.height * scale) / 2

    def point(x: float, y: float) -> tuple[float, float]:
        return origin_x + x * scale, origin_y + (page.height - y) * scale

    canvas.create_rectangle(
        origin_x,
        origin_y,
        origin_x + page.width * scale,
        origin_y + page.height * scale,
        fill="white",
        outline="#aeb4ba",
    )
    for command in page.commands:
        color = _preview_color(command.color)
        if command.kind == "text":
            x, y = point(*command.coordinates)
            anchor = {"left": "sw", "center": "s", "right": "se"}[command.align]
            font_size = max(5, round(command.size * scale))
            weight = "bold" if command.bold else "normal"
            text_options = {
                "text": command.text,
                "fill": color,
                "anchor": anchor,
            }
            if command.preview_width is not None:
                available_width = max(1, round(command.preview_width * scale))
                while font_size > 4:
                    measured_font = tkfont.Font(
                        family="Arial",
                        size=font_size,
                        weight=weight,
                    )
                    if measured_font.measure(command.text) <= available_width:
                        break
                    font_size -= 1
                text_options["width"] = available_width
                if command.align == "center":
                    text_options["justify"] = "center"
                elif command.align == "right":
                    text_options["justify"] = "right"
                else:
                    text_options["justify"] = "left"
            text_options["font"] = ("Arial", font_size, weight)
            canvas.create_text(x, y, **text_options)
        elif command.kind in ("line", "polyline"):
            coordinates = command.coordinates
            points = []
            for index in range(0, len(coordinates), 2):
                points.extend(point(coordinates[index], coordinates[index + 1]))
            line_width = max(1.0, command.width * scale)
            if command.kind == "polyline" and len(points) == 2:
                x, y = points
                radius = max(1.5, line_width)
                canvas.create_oval(
                    x - radius,
                    y - radius,
                    x + radius,
                    y + radius,
                    fill=color,
                    outline=color,
                )
            else:
                canvas.create_line(*points, fill=color, width=line_width)
        elif command.kind in ("fill_rect", "stroke_rect"):
            x, y, width, height = command.coordinates
            left, bottom = point(x, y)
            right, top = point(x + width, y + height)
            options = (
                {"fill": color, "outline": color}
                if command.kind == "fill_rect"
                else {
                    "fill": "",
                    "outline": color,
                    "width": max(1.0, command.width * scale),
                }
            )
            canvas.create_rectangle(left, top, right, bottom, **options)


def write_results_csv(
    path: str | Path,
    samples: list[Sample],
    program: TestProgram,
) -> None:
    """Grava aquisições e dados suficientes para conferir tempo e velocidade."""
    samples_to_export = acquired_samples(samples)
    force_unit = program.force_unit
    force_column = f"carga_{force_unit.lower()}"
    with open(path, "w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.writer(handle, delimiter=";")
        headers = [
                "tempo_s",
                "delta_tempo_s",
                force_column,
                "posicao_mm",
                "deslocamento_mm",
                "variacao_posicao_mm",
                "velocidade_calculada_mm_min",
                "ciclo",
                "etapa",
                "acao",
                "intervalo_aquisicao_configurado_mm",
                "espera_configurada_s",
        ]
        if program.specimen_type != "compressao":
            headers[11:11] = [
                "tipo_corpo_de_prova",
                "norma_procedimento",
                "duracao_configurada_h",
                "intervalo_aquisicao_configurado_s",
            ]
        writer.writerow(headers)
        previous: Sample | None = None
        for sample in samples_to_export:
            delta_time = sample.time_s - previous.time_s if previous else 0.0
            shown_position = position_for_display(
                program.initial_position_mm,
                sample.position_mm,
                program.specimen_type,
            )
            previous_position = (
                position_for_display(
                    program.initial_position_mm,
                    previous.position_mm,
                    program.specimen_type,
                )
                if previous
                else shown_position
            )
            delta_position = shown_position - previous_position if previous else 0.0
            calculated_speed = (
                abs(delta_position) / delta_time * 60.0
                if delta_time > 1e-12
                else 0.0
            )
            values = [
                    format_csv_number(sample.time_s),
                    format_csv_number(delta_time),
                    format_csv_number(force_from_kn(sample.force_kn, force_unit)),
                    format_csv_number(shown_position),
                    format_csv_number(
                        displacement_for_display(
                            program.initial_position_mm,
                            sample.position_mm,
                            sample.action,
                            program.specimen_type,
                        )
                    ),
                    format_csv_number(delta_position),
                    format_csv_number(calculated_speed),
                    sample.cycle,
                    sample.step,
                    sample.action,
                    format_csv_number(program.acquisition_interval_mm),
                    format_csv_number(program.wait_before_decompression_s),
            ]
            if program.specimen_type != "compressao":
                values[11:11] = [
                    program.specimen_type,
                    program.standard,
                    format_csv_number(program.duration_h),
                    format_csv_number(program.acquisition_interval_s),
                ]
            writer.writerow(values)
            previous = sample


class TestProLabApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        apply_application_icon(self)
        self.title(tr("M231 Test Lab — Programador de Ensaios"))
        self.geometry("1240x760")
        self.minsize(1040, 650)
        maximize_main_window(self)
        self.program = compression_return_template()
        try:
            if LAST_IMPORTED_PROGRAM.exists():
                self.program = TestProgram.load(LAST_IMPORTED_PROGRAM)
        except (OSError, ValueError, KeyError, TypeError):
            # Um arquivo persistido inválido não impede a abertura do software.
            self.program = compression_return_template()
        self.samples: list[Sample] = []
        self._result_program: TestProgram | None = None
        self._engine: SimulationEngine | None = None
        self._sample_iter = None
        self._pending_sample: Sample | None = None
        self._started_monotonic = 0.0
        self._pause_started_monotonic: float | None = None
        self._clock_job: str | None = None
        self._chart_job: str | None = None
        self._running = False
        self._paused = False
        self._return_direction = 0
        self._last_machine_position: float | None = None
        self._last_force_kn = 0.0
        self._last_machine_telemetry: MachineTelemetry | None = None
        self._live_chart_sample: Sample | None = None
        self._last_machine_state: MachineState | None = None
        self._steps_window: tk.Toplevel | None = None
        self.tree: ttk.Treeview | None = None
        self.run_list_tree: ttk.Treeview | None = None
        self._session_runs: list[dict[str, object]] = []
        self._current_run_started_at = ""
        self._current_run_started_at_epoch = 0.0
        self._current_run_finished_at = ""
        self._auto_connect_job: str | None = None
        self._controller_serial: str | None = None
        self._connection_poll_job: str | None = None
        self._connection_thread: threading.Thread | None = None
        self._connection_results: queue.Queue[HardwareConnectionAttempt] = queue.Queue()
        self._connection_cancelled = threading.Event()
        self._telemetry_results: queue.Queue[tuple[str, object]] = queue.Queue()
        self._telemetry_stop = threading.Event()
        self._telemetry_thread: threading.Thread | None = None
        self._physical_telemetry_async = False
        self._remote_presence_enabled = False
        self._remote_presence_job: str | None = None
        self._remote_presence_thread: threading.Thread | None = None
        self._remote_presence_results: queue.Queue[tuple[str, object]] = queue.Queue()
        self._remote_command_enabled = False
        self._remote_command_job: str | None = None
        self._remote_command_thread: threading.Thread | None = None
        self._remote_command_results: queue.Queue[tuple[str, object]] = queue.Queue()
        self._remote_prepared_runs: dict[str, TestProgram] = {}
        self._remote_recipe_data: dict[str, object] | None = None
        self._remote_next_run_id = ""
        self._remote_run_id = ""
        self._remote_run_started_at = ""
        self._remote_run_finished_at = ""
        self._remote_run_status = ""
        self._remote_run_samples: list[dict[str, object]] = []
        self._remote_run_last_sample_at = -1.0
        self._remote_server_url = ""
        self._remote_station_id = ""
        self._remote_authorization = ""
        self._closing = False
        self.machine = MachineController()
        self.repository = ResultsRepository(RESULTS_DATABASE)
        self._build_style()
        self._build_ui()
        self._load_program_to_ui()
        self._sync_remote_recipe_from_program()
        self.protocol("WM_DELETE_WINDOW", self._terminate_old_processes)
        self.after(0, self._recover_checkpoint)
        self.after(100, self._poll_machine)
        self.status_var.set(tr("Procurando a máquina automaticamente..."))
        self._schedule_auto_connect(AUTO_CONNECT_INITIAL_DELAY_MS)

    def _build_style(self) -> None:
        style = ttk.Style(self)
        if "clam" in style.theme_names():
            style.theme_use("clam")
        style.configure("Title.TLabel", font=("Segoe UI", 16, "bold"))
        style.configure("Status.TLabel", font=("Segoe UI", 11, "bold"))
        style.configure("Danger.TButton", foreground="#a40000")
        style.configure(
            "Print.TButton",
            font=("Segoe UI Emoji", 18),
            padding=(8, 5),
        )
        style.configure(
            "Machine.TLabel", font=("Segoe UI", 13, "bold"), anchor="center",
            background="#18344f", foreground="white", padding=(8, 3),
        )
        self._build_control_styles(style)

    def _build_control_styles(self, style: ttk.Style) -> None:
        self._control_images = []

        def face(top, bottom, outline, brightness=1.0):
            # Render once at 4x for smooth corners. Tk stretches only the middle.
            size = 120
            image = Image.new("RGBA", (size, size))
            draw = ImageDraw.Draw(image)
            start, end = ImageColor.getrgb(top), ImageColor.getrgb(bottom)
            for y in range(size):
                t = y / (size - 1)
                color = tuple(min(255, round((a + (b - a) * t) * brightness))
                              for a, b in zip(start, end))
                draw.line((0, y, size, y), fill=color)
            mask = Image.new("L", image.size)
            bounds = (0, 0, size - 1, size - 1)
            ImageDraw.Draw(mask).rounded_rectangle(bounds, 32, fill=255)
            image.putalpha(mask)
            draw.rounded_rectangle(bounds, 32, outline=outline, width=4)
            photo = ImageTk.PhotoImage(image.resize((30, 30), Image.Resampling.LANCZOS), master=self)
            self._control_images.append(photo)
            return photo

        disabled = face("#f4f5f6", "#e0e3e6", "#b7bec5")
        names = {
            "Run": ("Run",), "Control": ("Control", "Movement"),
            "Stop": ("Stop", "MovementStop"), "Up": ("MovementUpActive",),
            "Down": ("MovementDownActive",), "StopActive": ("MovementStopActive",),
        }
        palettes = {
            "Run": ("#2278bd", "#104d89", "#103f71", "white"),
            "Control": ("#ffffff", "#d3e0ed", "#899eb2", "#163552"),
            "Stop": ("#fffafa", "#f7cece", "#cc8585", "#961717"),
            "Up": ("#188252", "#095335", "#06452a", "white"),
            "Down": ("#ba570d", "#833405", "#6f3008", "white"),
            "StopActive": ("#cb3026", "#921811", "#791711", "white"),
        }
        for name, (top, bottom, outline, foreground) in palettes.items():
            element = f"Panel{name}.face"
            style.element_create(
                element, "image", face(top, bottom, outline),
                ("disabled", disabled),
                ("pressed", face(bottom, top, outline, 0.92)),
                ("active", face(top, bottom, outline, 1.08)),
                border=(9, 14, 9, 14), padding=0, sticky="nsew",
            )
            label = ("Button.label", {"sticky": "nsew"})
            padding = ("Button.padding", {"sticky": "nsew", "children": [label]})
            focus = ("Button.focus", {"sticky": "nsew", "children": [padding]})
            for variant in names[name]:
                button = f"{variant}.TButton"
                style.layout(button, [(element, {"sticky": "nsew", "children": [focus]})])
                style.configure(button, foreground=foreground, padding=(8, 5))
                if variant.startswith("Movement"):
                    style.configure(button, font=("Segoe UI Symbol", 10, "bold"))
                style.map(button, foreground=[("disabled", "#687481")])

    def _on_language_changed(self, _event=None) -> None:
        selected = self.language_var.get()
        language = next(
            (code for code in available_languages() if language_name(code) == selected),
            get_language(),
        )
        if language == get_language():
            return
        set_language(language)
        self._refresh_ui_language()

    def _refresh_ui_language(self) -> None:
        """Aplica o idioma escolhido imediatamente na janela principal."""
        was_running = self._running
        was_paused = self._paused

        for attribute in ("_settings_window", "_steps_window", "_pairing_window"):
            window = getattr(self, attribute, None)
            if window is not None and window.winfo_exists():
                window.destroy()
            setattr(self, attribute, None)
        self.tree = None

        for child in self.winfo_children():
            child.destroy()

        self.title(tr("M231 Test Lab — Programador de Ensaios"))
        self._build_ui()
        self._load_program_to_ui()
        self._draw_chart()
        self._refresh_run_list()
        if was_running:
            self._paused = was_paused
            self._update_execution_controls()
        self.status_var.set(tr("Idioma alterado."))

    def _build_ui(self) -> None:
        toolbar = ttk.Frame(self, padding=10)
        toolbar.pack(fill="x")
        ttk.Label(toolbar, text=tr("M231 Test Lab"), style="Title.TLabel").pack(side="left")
        ttk.Button(toolbar, text=tr("Novo"), command=self._new_program).pack(side="left", padx=(20, 4))
        ttk.Button(toolbar, text=tr("Abrir"), command=self._open_program).pack(side="left", padx=4)
        ttk.Button(toolbar, text=tr("Salvar"), command=self._save_program).pack(side="left", padx=4)
        ttk.Button(toolbar, text=tr("Exportar CSV"), command=self._export_csv).pack(side="left", padx=4)
        ttk.Button(
            toolbar,
            text=tr("Histórico permanente / Relatórios"),
            command=self._show_history,
        ).pack(side="left", padx=4)
        ttk.Button(
            toolbar,
            text=tr("Configurações do ensaio"),
            command=self._show_test_settings,
        ).pack(side="left", padx=4)
        ttk.Button(
            toolbar,
            text=tr("Controle remoto"),
            command=self._show_app_pairing,
        ).pack(side="left", padx=4)
        ttk.Label(toolbar, text=tr("Idioma:")).pack(side="left", padx=(12, 4))
        self.language_var = tk.StringVar(value=language_name(get_language()))
        self.language_box = ttk.Combobox(
            toolbar,
            textvariable=self.language_var,
            values=[language_name(code) for code in available_languages()],
            state="readonly",
            width=12,
        )
        self.language_box.pack(side="left", padx=4)
        self.language_box.bind("<<ComboboxSelected>>", self._on_language_changed)
        connection_label, _connection_detail = current_machine_connection_presentation(
            self.machine
        )
        self.hardware_var = tk.StringVar(value=connection_label)
        hardware_terminal = tk.Frame(
            toolbar,
            background="#111820",
            highlightbackground="#3d4b55",
            highlightcolor="#3d4b55",
            highlightthickness=1,
            borderwidth=0,
        )
        hardware_terminal.pack(side="right")
        tk.Label(
            hardware_terminal,
            text=">",
            background="#111820",
            foreground="#65d46e",
            font=("Consolas", 10, "bold"),
            padx=7,
            pady=6,
        ).pack(side="left")
        tk.Label(
            hardware_terminal,
            textvariable=self.hardware_var,
            background="#111820",
            foreground="#ffb454",
            font=("Consolas", 9, "bold"),
            padx=0,
            pady=6,
        ).pack(side="left", padx=(0, 9))

        body = ttk.Panedwindow(self, orient="horizontal")
        body.pack(fill="both", expand=True, padx=10, pady=(0, 2))
        left = ttk.Frame(body, padding=8)
        right = ttk.Frame(body, padding=8)
        body.add(left, weight=1)
        body.add(right, weight=1)

        settings = ttk.LabelFrame(left, text=tr("Configuração do ensaio"), padding=8)
        settings.pack(fill="x")
        self.name_var = tk.StringVar()
        self.limit_var = tk.StringVar()
        self.force_unit_var = tk.StringVar(value="kN")
        self._displayed_force_unit = "kN"
        self.initial_var = tk.StringVar()
        self.min_position_var = tk.StringVar()
        self.max_position_var = tk.StringVar()
        self.cycles_var = tk.StringVar()
        self.wait_before_return_var = tk.StringVar()
        self.acquisition_interval_var = tk.StringVar()
        self.specimen_type_var = tk.StringVar(value=specimen_label("compressao"))
        self.standard_var = tk.StringVar()
        self.duration_h_var = tk.StringVar()
        self.acquisition_interval_s_var = tk.StringVar()
        self.target_force_var = tk.StringVar()
        self._target_force_labels = []
        self.load_profile_var = tk.StringVar()
        self.auto_return_traction_var = tk.BooleanVar(value=True)
        field_rows = (
            (
                (tr("Nome"), self.name_var, 28),
                ("Carga limite — segurança", self.limit_var, 16),
                (tr("Unidade de carga"), self.force_unit_var, 6),
                (tr("Posição inicial (mm)"), self.initial_var, 9),
            ),
            (
                (tr("Posição mínima (mm)"), self.min_position_var, 9),
                (tr("Posição máxima (mm)"), self.max_position_var, 9),
                (tr("Ciclos"), self.cycles_var, 6),
                (tr("Espera antes de descomprimir (s)"), self.wait_before_return_var, 9),
                (tr("Aquisição a cada (mm)"), self.acquisition_interval_var, 9),
            ),
        )
        for row, fields in enumerate(field_rows):
            field_row = ttk.Frame(settings)
            field_row.grid(row=row, column=0, sticky="w")
            for label, variable, width in fields:
                field = ttk.Frame(field_row)
                field.pack(side="left", anchor="n", padx=(0, 12), pady=(0, 5))
                ttk.Label(field, text=tr(label)).pack(anchor="w")
                if variable is self.force_unit_var:
                    editor = ttk.Combobox(
                        field,
                        textvariable=variable,
                        values=FORCE_UNITS,
                        state="readonly",
                        width=width,
                    )
                    editor.bind("<<ComboboxSelected>>", self._on_force_unit_changed)
                else:
                    editor = ttk.Entry(field, textvariable=variable, width=width)
                editor.pack(anchor="w", pady=(1, 0))

        traction_row = ttk.Frame(settings)
        traction_row.grid(row=2, column=0, sticky="w")
        for label, variable, width in (
            (tr("Corpo de prova"), self.specimen_type_var, 16),
            (tr("Norma/procedimento"), self.standard_var, 34),
            (tr("Duracao (h)"), self.duration_h_var, 9),
            (tr("Aquisicao temporal (s)"), self.acquisition_interval_s_var, 9),
            (tr("Carga-alvo (kN)"), self.target_force_var, 10),
            (tr("Perfil JSON [{time_s,force_kn}]"), self.load_profile_var, 36),
        ):
            field = ttk.Frame(traction_row)
            field.pack(side="left", anchor="n", padx=(0, 12), pady=(0, 5))
            label_widget = ttk.Label(
                field,
                text=(
                    f"{tr('Carga-alvo')} ({self.force_unit_var.get()})"
                    if variable is self.target_force_var
                    else label
                ),
            )
            label_widget.pack(anchor="w")
            if variable is self.target_force_var:
                self._target_force_labels.append(label_widget)
            if variable is self.specimen_type_var:
                editor = ttk.Combobox(
                    field,
                    textvariable=variable,
                    values=[specimen_label(value) for value in SPECIMEN_TYPES],
                    state="readonly",
                    width=width,
                )
            else:
                editor = ttk.Entry(field, textvariable=variable, width=width)
            editor.pack(anchor="w", pady=(1, 0))

        settings.pack_forget()
        settings_summary = ttk.LabelFrame(left, text=tr("Configuração atual"), padding=8)
        settings_summary.pack(fill="x")
        self.settings_summary_var = tk.StringVar()
        ttk.Button(
            settings_summary,
            text=tr("Abrir configurações"),
            command=self._show_test_settings,
        ).pack(side="right", padx=(10, 0))
        summary = ttk.Label(settings_summary, textvariable=self.settings_summary_var, width=1, justify="left")
        summary.pack(side="left", fill="x", expand=True)
        summary.bind("<Configure>", lambda event: summary.configure(wraplength=max(1, event.width - 4)))

        presets = ttk.Frame(left, padding=(0, 8))
        presets.pack(fill="x")
        ttk.Label(presets, text=tr("Modelos:")).pack(side="left")
        ttk.Button(
            presets,
            text=tr("Compressão + retorno"),
            command=lambda: self._apply_template(compression_return_template()),
        ).pack(side="left", padx=5)
        ttk.Button(
            presets,
            text=tr("Cíclico"),
            command=lambda: self._apply_template(cyclic_template()),
        ).pack(side="left", padx=5)
        ttk.Button(presets, text=tr("Tração — pino"), command=lambda: self._apply_template(traction_pin_template())).pack(side="left", padx=5)
        ttk.Button(presets, text=tr("Tração — mola"), command=lambda: self._apply_template(traction_spring_template())).pack(side="left", padx=5)
        self.steps_button_var = tk.StringVar(value=tr("Etapas programadas"))
        ttk.Button(
            presets,
            textvariable=self.steps_button_var,
            command=self._show_steps,
        ).pack(side="left", padx=(14, 5))
        chart_box = ttk.LabelFrame(
            left,
            text=tr("Aquisições do ensaio — posição × tempo"),
            padding=6,
        )
        chart_box.pack(fill="both", expand=True)
        self.chart = tk.Canvas(chart_box, background="#ffffff", highlightthickness=0)
        self.chart.pack(fill="both", expand=True)
        self.chart.bind("<Configure>", lambda _event: self._draw_chart())

        controls = ttk.LabelFrame(right, text=tr("Execução"), padding=10)
        controls.pack(fill="x")
        run_controls = ttk.Frame(controls)
        run_controls.pack(fill="x")
        self.run_button = ttk.Button(
            run_controls,
            text=tr("▶ Executar ensaio"),
            style="Run.TButton",
            command=self._start,
        )
        self.run_button.pack(side="left")
        self.pause_button = ttk.Button(
            run_controls, text=tr("Pausar"), style="Control.TButton", command=self._toggle_pause
        )
        self.pause_button.pack(side="left", padx=5)
        self.stop_button = ttk.Button(
            run_controls,
            text=tr("■ Parar"),
            style="Stop.TButton",
            command=self._stop,
        )
        self.stop_button.pack(side="left")
        self.machine_state_var = tk.StringVar(value=tr("Pronta em modo local"))
        ttk.Label(
            run_controls, textvariable=self.machine_state_var, style="Machine.TLabel",
            width=1, anchor="center",
        ).pack(side="right", fill="x", expand=True, padx=(10, 0))

        manual = ttk.LabelFrame(controls, text=tr("Movimentação manual"), padding=8)
        manual.pack(fill="x", pady=(10, 0))
        self.manual_speed_var = tk.StringVar(value="100")
        speed_controls = ttk.Frame(manual)
        speed_controls.pack(anchor="center")
        ttk.Label(speed_controls, text=tr("Velocidade")).pack(side="left")
        self.manual_speed_selector = ttk.Spinbox(
            speed_controls,
            textvariable=self.manual_speed_var,
            width=8,
            justify="center",
            from_=1,
            to=1000,
            increment=10,
            format="%.0f",
        )
        self.manual_speed_selector.pack(side="left", padx=(6, 3))
        ttk.Label(speed_controls, text=tr("mm/min")).pack(side="left")

        movement_buttons = ttk.Frame(manual, padding=(0, 7, 0, 5))
        movement_buttons.pack(anchor="center")
        self.up_button = ttk.Button(
            movement_buttons,
            text=tr("▲  SUBIR"),
            width=15,
            style="Movement.TButton",
            command=lambda: self._manual_jog(1),
        )
        self.up_button.grid(row=0, column=0, padx=3)
        self.manual_stop_button = ttk.Button(
            movement_buttons,
            text=tr("■  PARAR"),
            width=15,
            style="MovementStop.TButton",
            command=self._manual_stop,
        )
        self.manual_stop_button.grid(row=0, column=1, padx=3)
        self.down_button = ttk.Button(
            movement_buttons,
            text=tr("▼  DESCER"),
            width=15,
            style="Movement.TButton",
            command=lambda: self._manual_jog(-1),
        )
        self.down_button.grid(row=0, column=2, padx=3)

        reference_buttons = ttk.Frame(manual)
        reference_buttons.pack(anchor="center")
        ttk.Button(
            reference_buttons,
            text=tr("↶ Retornar posição"),
            style="Control.TButton",
            command=self._return_position,
        ).pack(side="left", padx=3)
        ttk.Button(
            reference_buttons,
            text=tr("◎ Zerar posição"),
            style="Control.TButton",
            command=self._zero_position,
        ).pack(side="left", padx=3)
        ttk.Button(
            reference_buttons,
            text=tr("Ø Zerar carga"),
            style="Control.TButton",
            command=self._zero_force,
        ).pack(side="left", padx=3)

        interface_background = ttk.Style(self).lookup("TFrame", "background")
        if not interface_background:
            interface_background = self.cget("background")
        display_box = ttk.LabelFrame(right, text=tr("Display"), padding=8)
        display_box.pack(fill="x", pady=(12, 0))
        metrics = tk.Frame(display_box, background=interface_background)
        metrics.pack(fill="x")
        self.force_var = tk.StringVar(value="0,00 kN")
        self.position_var = tk.StringVar(value="0,00 mm")
        self.displacement_var = tk.StringVar(value="0,00 mm")
        self.time_var = tk.StringVar(value="0,00 s")
        self.stage_var = tk.StringVar(value=tr("Aguardando"))
        metric_fields = (
            (tr("Carga"), self.force_var),
            (tr("Posição"), self.position_var),
            (tr("Deslocamento"), self.displacement_var),
            (tr("Tempo"), self.time_var),
        )
        for column in range(len(metric_fields)):
            metrics.grid_columnconfigure(column, weight=1, uniform="metric_display")
        display_accents = ("#e0a23b", "#4c9bd6", "#9b7bd8", "#57b88a")
        for column, (label, variable) in enumerate(metric_fields):
            card = tk.Frame(
                metrics,
                background="#17212b",
                highlightbackground="#526675",
                highlightcolor="#7890a0",
                highlightthickness=1,
                borderwidth=0,
                height=82,
            )
            card.grid(
                row=0,
                column=column,
                sticky="nsew",
                padx=(0 if column == 0 else 4, 0 if column == len(metric_fields) - 1 else 4),
            )
            card.grid_propagate(False)
            tk.Frame(card, background=display_accents[column], height=3).pack(fill="x")
            tk.Label(
                card,
                text=label.upper(),
                background="#17212b",
                foreground="#aebdc8",
                font=("Segoe UI", 8, "bold"),
                anchor="w",
            ).pack(fill="x", padx=9, pady=(7, 0))
            tk.Label(
                card,
                textvariable=variable,
                background="#17212b",
                foreground="#f5f7fa",
                font=("Consolas", 16, "bold"),
                anchor="center",
            ).pack(fill="both", expand=True, padx=5, pady=(0, 5))
        status_box = ttk.LabelFrame(right, text=tr("Estado"), padding=6)
        status_box.pack(fill="x", pady=(7, 0))
        status_strip = tk.Frame(
            status_box,
            background=interface_background,
            highlightbackground="#d4dce2",
            highlightthickness=1,
            borderwidth=0,
        )
        status_strip.pack(fill="x")
        tk.Label(
            status_strip,
            textvariable=self.stage_var,
            background=interface_background,
            foreground="#465764",
            font=("Segoe UI", 9, "bold"),
            anchor="w",
            padx=9,
            pady=4,
        ).pack(fill="x")

        runs_box = ttk.LabelFrame(right, text=tr("Ensaios desta sessão"), padding=6)
        runs_box.pack(fill="both", expand=True, pady=(0, 4))
        run_columns = ("id", "date", "name", "mode", "status", "samples")
        self.run_list_tree = ttk.Treeview(
            runs_box,
            columns=run_columns,
            show="tree headings",
            height=8,
            selectmode="extended",
        )
        self.run_list_tree.heading("#0", text=tr("Sel."), anchor="center")
        self.run_list_tree.column(
            "#0", width=46, minwidth=46, stretch=False, anchor="center"
        )
        run_headings = {
            "id": "#",
            "date": tr("Data local"),
            "name": tr("Ensaio"),
            "mode": tr("Modo"),
            "status": tr("Estado"),
            "samples": tr("Aquisições"),
        }
        run_widths = {
            "id": 45,
            "date": 115,
            "name": 155,
            "mode": 75,
            "status": 80,
            "samples": 90,
        }
        for column in run_columns:
            self.run_list_tree.heading(
                column, text=run_headings[column], anchor="center"
            )
            self.run_list_tree.column(
                column,
                width=run_widths[column],
                minwidth=45,
                anchor="center",
            )
        run_scrollbar = ttk.Scrollbar(
            runs_box,
            orient="vertical",
            command=self.run_list_tree.yview,
        )
        run_horizontal_scrollbar = ttk.Scrollbar(
            runs_box,
            orient="horizontal",
            command=self.run_list_tree.xview,
        )
        self.run_list_tree.configure(
            yscrollcommand=run_scrollbar.set,
            xscrollcommand=run_horizontal_scrollbar.set,
        )
        self._enable_run_checkboxes(self.run_list_tree)
        runs_box.columnconfigure(0, weight=1)
        runs_box.rowconfigure(0, weight=1)
        self.run_list_tree.grid(row=0, column=0, sticky="nsew")
        run_scrollbar.grid(row=0, column=1, sticky="ns")
        run_horizontal_scrollbar.grid(row=1, column=0, sticky="ew")

        run_actions = ttk.Frame(right, padding=(0, 4, 0, 0))
        run_actions.pack(fill="x")
        ttk.Button(
            run_actions,
            text=tr("Remover selecionados"),
            style="Danger.TButton",
            command=self._delete_selected_run,
        ).pack(side="right")
        self._refresh_run_list()

        self.status_var = tk.StringVar(
            value=tr("Sistema pronto em modo local. A maquina pode permanecer offline.")
        )
        status_bar = tk.Frame(self, height=46, relief="sunken", borderwidth=1)
        status_bar.pack(fill="x", side="bottom")
        status_bar.pack_propagate(False)
        status_label = ttk.Label(
            status_bar,
            textvariable=self.status_var,
            anchor="w",
            justify="left",
            padding=(7, 2),
            wraplength=0,
        )
        status_label.pack(fill="both", expand=True)
        self._update_execution_controls()

    def _update_execution_controls(self) -> None:
        """Mantém os botões de execução coerentes com o estado real do ensaio."""
        running = bool(getattr(self, "_running", False))
        paused = bool(getattr(self, "_paused", False))

        run_button = self.__dict__.get("run_button")
        if run_button is not None:
            run_button.configure(state="disabled" if running else "normal")

        pause_button = self.__dict__.get("pause_button")
        if pause_button is not None:
            pause_button.configure(
                state="normal" if running else "disabled",
                text=tr("Continuar" if paused else "Pausar"),
            )

        stop_button = self.__dict__.get("stop_button")
        if stop_button is not None:
            stop_button.configure(state="normal" if running else "disabled")

        # Movimento manual e ensaio programado não podem disputar o mesmo
        # atuador. O botão manual de parada continua disponível fora do ensaio.
        for name in ("up_button", "down_button"):
            button = self.__dict__.get(name)
            if button is not None:
                button.configure(state="disabled" if running else "normal")

    @staticmethod
    def _number(value: str) -> float:
        return float(value.replace(",", "."))

    def _selected_force_unit(self) -> str:
        variable = self.__dict__.get("force_unit_var")
        if variable is not None:
            unit = variable.get()
            if unit in FORCE_UNITS:
                return unit
        program = self.__dict__.get("program")
        return program.force_unit if program is not None else "kN"

    def _show_app_pairing(self) -> None:
        current = getattr(self, "_pairing_window", None)
        if current is not None and current.winfo_exists():
            current.lift()
            current.focus_force()
            return

        public_station_id = station_id()
        legacy_token = os.environ.get("M231_REMOTE_STATION_TOKEN", "").strip()
        # O vínculo usa a credencial derivada da máquina; não depende de
        # segredo de pareamento ou de configuração manual de localização.
        authorization = legacy_token or machine_credential()

        server_url = os.environ.get(
            "M231_REMOTE_PUBLIC_URL",
            "https://merotec.online/api/m231-remote/v1",
        ).rstrip("/")
        self._remote_server_url = server_url
        self._remote_station_id = public_station_id
        self._remote_authorization = authorization
        window = tk.Toplevel(self)
        window.withdraw()
        self._pairing_window = window
        apply_application_icon(window)
        window.title(tr("Vincular aplicativo à estação"))
        window.resizable(False, False)
        window.transient(self)
        window.protocol("WM_DELETE_WINDOW", lambda: self._close_pairing_window(window))
        content = ttk.Frame(window, padding=9)
        content.pack(fill="both", expand=True)
        ttk.Label(
            content,
            text=tr("Preparando QR Code seguro..."),
            font=("Segoe UI", 9, "bold"),
        ).pack(pady=15, padx=18)
        center_window_on_screen(window)
        window.deiconify()
        pairing_results: queue.Queue[tuple[str, object]] = queue.Queue()

        def load_pairing() -> None:
            image_path = DATA_ROOT / f".m231-pairing-{public_station_id}-{id(window)}.png"
            try:
                result = request_pairing(
                    server_url,
                    public_station_id=public_station_id,
                    authorization=authorization,
                    # O primeiro heartbeat tambem precisa carregar a receita.
                    # O app consulta o estado logo apos reivindicar o QR e nao
                    # deve depender do proximo ciclo de presenca para recebe-la.
                    status={**self._remote_presence_status(), "pairing": True},
                )
                render_qr_png(str(result["pairing_uri"]), image_path)
            except (OSError, RuntimeError, KeyError, ValueError) as error:
                pairing_results.put(("error", (image_path, str(error))))
                return
            pairing_results.put(("ready", (image_path, public_station_id, result)))

        threading.Thread(target=load_pairing, name="m231-pairing", daemon=True).start()
        self.after(50, self._poll_pairing_result, window, pairing_results)

    def _poll_pairing_result(
        self,
        window: tk.Toplevel,
        pairing_results: queue.Queue[tuple[str, object]],
    ) -> None:
        try:
            status, payload = pairing_results.get_nowait()
        except queue.Empty:
            if not self._closing:
                self.after(50, self._poll_pairing_result, window, pairing_results)
            return
        if status == "error":
            image_path, detail = payload
            self._show_pairing_error(window, image_path, detail)
            return
        image_path, public_station_id, result = payload
        self._start_remote_presence()
        self._display_pairing_qr(window, image_path, public_station_id, result)

    def _remote_presence_status(self) -> dict[str, object]:
        machine_state = self.__dict__.get("_last_machine_state")
        running = bool(self.__dict__.get("_running", False))
        paused = bool(self.__dict__.get("_paused", False))
        state = getattr(machine_state, "value", machine_state) or (
            "running" if running else "standby"
        )
        machine = self.__dict__.get("machine")
        backend = getattr(machine, "backend", None)
        status: dict[str, object] = {
            "state": str(state),
            "remote_enabled": True,
            "running": running,
            "paused": paused,
            "hardware_connected": bool(
                backend and getattr(backend, "is_physical", False)
            ),
        }
        telemetry = self.__dict__.get("_last_machine_telemetry")
        elapsed_s = float(getattr(telemetry, "elapsed_s", 0.0) or 0.0)
        if running and float(self.__dict__.get("_started_monotonic", 0.0)) > 0:
            reference = self.__dict__.get("_pause_started_monotonic")
            clock = reference if reference is not None else time.monotonic()
            elapsed_s = max(0.0, float(clock) - float(self._started_monotonic))
        status["telemetry"] = {
            "timestamp": float(getattr(telemetry, "timestamp", time.time())),
            "force_kn": float(getattr(telemetry, "force_kn", self.__dict__.get("_last_force_kn", 0.0))),
            "position_mm": float(getattr(telemetry, "position_mm", self.__dict__.get("_last_machine_position", 0.0) or 0.0)),
            "displacement_mm": float(getattr(telemetry, "displacement_mm", 0.0)),
            "elapsed_s": elapsed_s,
        }
        remote_run_id = self.__dict__.get("_remote_run_id", "")
        remote_run_samples = self.__dict__.get("_remote_run_samples", [])
        remote_run_last_sample_at = float(
            self.__dict__.get("_remote_run_last_sample_at", -1.0)
        )
        if remote_run_id:
            if running:
                sample_time = max(0.0, elapsed_s)
                if sample_time > remote_run_last_sample_at + 0.05:
                    remote_run_samples.append(
                        {
                            "time_s": round(sample_time, 3),
                            "force_kn": float(status["telemetry"]["force_kn"]),
                            "position_mm": float(status["telemetry"]["position_mm"]),
                            "displacement_mm": float(status["telemetry"]["displacement_mm"]),
                        }
                    )
                    self._remote_run_last_sample_at = sample_time
                    self._remote_run_samples = remote_run_samples[-600:]
            status["run"] = {
                "id": remote_run_id,
                "state": self.__dict__.get("_remote_run_status", "") or ("running" if running else "standby"),
                "started_at": self.__dict__.get("_remote_run_started_at", ""),
                "finished_at": self.__dict__.get("_remote_run_finished_at", ""),
                "samples": list(self.__dict__.get("_remote_run_samples", [])),
            }
        recipe_data = self.__dict__.get("_remote_recipe_data")
        status["recipe"] = recipe_data if isinstance(recipe_data, dict) else None
        status["recipe_digest"] = None
        if isinstance(recipe_data, dict):
            recipe = Recipe.from_dict(recipe_data)
            status["recipe"] = self._remote_recipe_payload(recipe)
            status["recipe_digest"] = recipe.digest
        return status

    def _mark_remote_run_finished(self, status: str) -> None:
        if not self.__dict__.get("_remote_run_id", "") or self.__dict__.get(
            "_remote_run_finished_at", ""
        ):
            return
        telemetry = self.__dict__.get("_last_machine_telemetry")
        if telemetry is not None:
            elapsed_s = max(0.0, float(getattr(telemetry, "elapsed_s", 0.0) or 0.0))
            samples = self.__dict__.get("_remote_run_samples", [])
            if not samples or elapsed_s > self.__dict__.get("_remote_run_last_sample_at", -1.0) + 0.05:
                samples.append(
                    {
                        "time_s": round(elapsed_s, 3),
                        "force_kn": float(getattr(telemetry, "force_kn", 0.0)),
                        "position_mm": float(getattr(telemetry, "position_mm", 0.0)),
                        "displacement_mm": float(getattr(telemetry, "displacement_mm", 0.0)),
                    }
                )
                self._remote_run_samples = samples[-600:]
        self._remote_run_status = status
        self._remote_run_finished_at = datetime.now(timezone.utc).isoformat()

    def _start_remote_presence(self) -> None:
        if self._closing or not self._remote_server_url or not self._remote_authorization:
            return
        self._remote_presence_enabled = True
        self._remote_command_enabled = True
        if self._remote_presence_job is None:
            self._remote_presence_job = self.after(0, self._remote_presence_tick)
        if self._remote_command_job is None:
            self._remote_command_job = self.after(0, self._remote_command_tick)

    def _remote_command_tick(self) -> None:
        self._remote_command_job = None
        if not self._remote_command_enabled or self._closing:
            return
        if self._remote_command_thread is not None and self._remote_command_thread.is_alive():
            self._remote_command_job = self.after(100, self._remote_command_tick)
            return

        def worker() -> None:
            try:
                command = fetch_station_command(
                    self._remote_server_url,
                    public_station_id=self._remote_station_id,
                    authorization=self._remote_authorization,
                )
                self._remote_command_results.put(("ok", command))
            except (OSError, RuntimeError, TimeoutError, ValueError) as error:
                self._remote_command_results.put(("error", error))

        self._remote_command_thread = threading.Thread(
            target=worker,
            name="m231-remote-command-poll",
            daemon=True,
        )
        self._remote_command_thread.start()
        self._remote_command_job = self.after(50, self._poll_remote_command)

    def _poll_remote_command(self) -> None:
        if not self._remote_command_enabled or self._closing:
            return
        try:
            result, payload = self._remote_command_results.get_nowait()
        except queue.Empty:
            if self._remote_command_thread is not None and self._remote_command_thread.is_alive():
                self._remote_command_job = self.after(100, self._poll_remote_command)
            else:
                self._remote_command_job = self.after(
                    REMOTE_COMMAND_POLL_MS,
                    self._remote_command_tick,
                )
            return
        self._remote_command_thread = None
        if result == "error":
            self._remote_command_job = self.after(
                REMOTE_HEARTBEAT_INTERVAL_MS,
                self._remote_command_tick,
            )
            return
        command = payload if isinstance(payload, dict) else {}
        if command.get("command_id"):
            self._execute_remote_command(command)
        self._remote_command_job = self.after(REMOTE_COMMAND_POLL_MS, self._remote_command_tick)

    def _remote_command_status(self) -> dict[str, object]:
        status = self._remote_presence_status()
        status["remote_command_listener"] = True
        return status

    @staticmethod
    def _remote_recipe_payload(recipe: Recipe) -> dict[str, object]:
        data = recipe.as_dict()
        data["steps"] = [dict(step) for step in data["steps"]]
        data["load_profile"] = [dict(point) for point in data["load_profile"]]
        return data

    @classmethod
    def _program_to_remote_recipe(
        cls, program: TestProgram
    ) -> dict[str, object] | None:
        """Converte o programa vigente para o formato sincronizado com o app."""
        steps: list[dict[str, object]] = []
        # Programas antigos gravam a velocidade da descompressao como zero.
        # O motor local ja trata esse caso reutilizando a ultima velocidade de
        # movimento; a receita remota precisa receber o mesmo valor valido.
        last_motion_speed = 100.0
        for item in program.steps:
            if item.action == "compressao":
                if item.speed_mm_min > 0:
                    last_motion_speed = item.speed_mm_min
                steps.append(
                    {
                        "action": "move",
                        "target_position_mm": motion_target_position(
                            program.initial_position_mm,
                            item.action,
                            item.target_position_mm,
                        ),
                        "speed_mm_min": item.speed_mm_min,
                        "wait_after_s": item.wait_after_s,
                    }
                )
            elif item.action == "tracao":
                if item.speed_mm_min > 0:
                    last_motion_speed = item.speed_mm_min
                steps.append(
                    {
                        "action": "move",
                        "target_position_mm": motion_target_position(
                            program.initial_position_mm,
                            item.action,
                            item.target_position_mm,
                        ),
                        "speed_mm_min": item.speed_mm_min,
                        "wait_after_s": item.wait_after_s,
                    }
                )
            elif item.action == "descompressao":
                steps.append(
                    {
                        "action": "return",
                        "speed_mm_min": (
                            item.speed_mm_min
                            if item.speed_mm_min > 0
                            else last_motion_speed
                        ),
                        "wait_after_s": item.wait_after_s,
                    }
                )
            elif item.action == "manter":
                steps.append(
                    {
                        "action": "hold",
                        "duration_s": item.duration_s,
                        "wait_after_s": item.wait_after_s,
                    }
                )
            else:
                return None
        try:
            recipe = Recipe.from_dict(
                {
                    "name": program.name,
                    "force_limit_kn": program.force_limit_kn,
                    "wait_before_decompression_s": program.wait_before_decompression_s,
                    "target_force_kn": program.target_force_kn,
                    "load_profile": [dict(point) for point in program.load_profile],
                    "steps": steps,
                }
            )
            recipe.validate(StationPolicy())
        except (RuntimeError, TypeError, ValueError):
            return None
        return cls._remote_recipe_payload(recipe)

    def _sync_remote_recipe_from_program(self) -> None:
        self._remote_recipe_data = self._program_to_remote_recipe(self.program)

    def _remote_recipe_to_program(self, recipe_data: dict[str, object]) -> TestProgram:
        recipe = Recipe.from_dict(recipe_data)
        recipe.validate(StationPolicy())
        steps: list[TestStep] = []
        for item in recipe.steps:
            if item.action == "move":
                steps.append(
                    TestStep(
                        "compressao",
                        target_position_mm=float(item.target_position_mm or 0.0),
                        speed_mm_min=float(item.speed_mm_min or 100.0),
                        wait_after_s=item.wait_after_s,
                    )
                )
            elif item.action == "hold":
                steps.append(
                    TestStep(
                        "manter",
                        duration_s=float(item.duration_s or 0.0),
                        wait_after_s=item.wait_after_s,
                    )
                )
            else:
                steps.append(TestStep("descompressao", wait_after_s=item.wait_after_s))
        program = TestProgram(
            name=recipe.name,
            force_limit_kn=recipe.force_limit_kn,
            steps=steps,
            wait_before_decompression_s=recipe.wait_before_decompression_s,
            target_force_kn=recipe.target_force_kn,
            load_profile=[dict(point) for point in recipe.load_profile],
        )
        program.validate()
        return program

    def _execute_remote_command(self, command: dict[str, object]) -> None:
        command_id = str(command.get("command_id", ""))
        action = str(command.get("action", ""))
        payload = command.get("payload")
        payload = payload if isinstance(payload, dict) else {}
        response: dict[str, object]
        try:
            if action == "status":
                response = self._remote_command_status()
            elif action == "validate_recipe":
                recipe = Recipe.from_dict(payload["recipe"])
                recipe_payload = self._remote_recipe_payload(recipe)
                self._remote_recipe_to_program(recipe_payload)
                response = {
                    "valid": True,
                    "recipe": recipe_payload,
                    "recipe_digest": recipe.digest,
                }
            elif action == "prepare_run":
                recipe = Recipe.from_dict(payload["recipe"])
                recipe_payload = self._remote_recipe_payload(recipe)
                program = self._remote_recipe_to_program(recipe_payload)
                run_id = secrets.token_hex(16)
                self._remote_prepared_runs[run_id] = program
                self._remote_recipe_data = recipe_payload
                response = {
                    "run_id": run_id,
                    "recipe": recipe_payload,
                    "recipe_digest": recipe.digest,
                    "confirmation_token": secrets.token_urlsafe(24),
                    "requires": ["recipe_digest", "confirmation_token", "operator_confirmed"],
                }
            elif action == "start":
                run_id = str(payload.get("run_id", ""))
                program = self._remote_prepared_runs.get(run_id)
                if not run_id:
                    station_recipe = self.__dict__.get("_remote_recipe_data")
                    if not isinstance(station_recipe, dict):
                        raise ValueError("Nenhuma receita configurada na estação.")
                    expected_digest = str(payload.get("recipe_digest", ""))
                    station_digest = Recipe.from_dict(station_recipe).digest
                    if expected_digest and expected_digest != station_digest:
                        raise ValueError(
                            "A receita sincronizada mudou; atualize o app antes de iniciar."
                        )
                    program = self._remote_recipe_to_program(station_recipe)
                    run_id = secrets.token_hex(16)
                    self._remote_prepared_runs[run_id] = program
                if program is None:
                    raise ValueError("Ensaio remoto nao preparado ou expirado.")
                if getattr(self, "_running", False):
                    raise ValueError("Ja existe um ensaio em andamento.")
                self._remote_next_run_id = run_id
                self._apply_template(program)
                self._start()
                response = {
                    "run_id": run_id,
                    "state": "running",
                    "recipe_digest": Recipe.from_dict(
                        self._remote_recipe_data or {}
                    ).digest,
                }
            elif action == "pause":
                self._toggle_pause()
                response = {"state": "paused" if self._paused else "running"}
            elif action in {"cancel", "stop"}:
                self._stop()
                response = {"state": "cancelled"}
            elif action == "resume":
                if not getattr(self, "_paused", False):
                    raise ValueError("Nao ha ensaio pausado.")
                self._toggle_pause()
                response = {"state": "running"}
            else:
                raise ValueError(f"Acao remota nao suportada pela estacao: {action}")
        except (OSError, RuntimeError, TimeoutError, ValueError, KeyError, TypeError) as error:
            response = {"ok": False, "error": str(error)}
        self._complete_remote_command(command_id, response)

    def _complete_remote_command(self, command_id: str, response: dict[str, object]) -> None:
        if not command_id:
            return

        def worker() -> None:
            try:
                complete_station_command(
                    self._remote_server_url,
                    public_station_id=self._remote_station_id,
                    authorization=self._remote_authorization,
                    command_id=command_id,
                    response=response,
                    status=self._remote_command_status(),
                )
            except (OSError, RuntimeError, TimeoutError, ValueError):
                return

        threading.Thread(
            target=worker,
            name="m231-remote-command-result",
            daemon=True,
        ).start()

    def _remote_presence_tick(self) -> None:
        self._remote_presence_job = None
        if not self._remote_presence_enabled or self._closing:
            return
        if self._remote_presence_thread is not None and self._remote_presence_thread.is_alive():
            self._remote_presence_job = self.after(100, self._remote_presence_tick)
            return
        status = self._remote_presence_status()

        def worker() -> None:
            try:
                result = send_station_heartbeat(
                    self._remote_server_url,
                    public_station_id=self._remote_station_id,
                    authorization=self._remote_authorization,
                    status=status,
                    include_system_location=True,
                )
                self._remote_presence_results.put(("ok", result))
            except (OSError, RuntimeError, TimeoutError, ValueError) as error:
                self._remote_presence_results.put(("error", error))

        self._remote_presence_thread = threading.Thread(
            target=worker,
            name="m231-remote-heartbeat",
            daemon=True,
        )
        self._remote_presence_thread.start()
        self._remote_presence_job = self.after(50, self._poll_remote_presence)

    def _poll_remote_presence(self) -> None:
        if not self._remote_presence_enabled or self._closing:
            return
        try:
            result, payload = self._remote_presence_results.get_nowait()
        except queue.Empty:
            if self._remote_presence_thread is not None and self._remote_presence_thread.is_alive():
                self._remote_presence_job = self.after(100, self._poll_remote_presence)
            else:
                self._remote_presence_job = self.after(
                    REMOTE_HEARTBEAT_INTERVAL_MS,
                    self._remote_presence_tick,
                )
            return
        self._remote_presence_thread = None
        self._remote_presence_job = self.after(
            REMOTE_HEARTBEAT_INTERVAL_MS,
            self._remote_presence_tick,
        )
        if result == "error":
            self._remote_presence_last_error = str(payload)

    def _stop_remote_presence(self) -> None:
        self._remote_presence_enabled = False
        self._remote_command_enabled = False
        job = self.__dict__.get("_remote_presence_job")
        if job is not None:
            self.after_cancel(job)
            self._remote_presence_job = None
        command_job = self.__dict__.get("_remote_command_job")
        if command_job is not None:
            self.after_cancel(command_job)
            self._remote_command_job = None

    def _display_pairing_qr(
        self,
        window: tk.Toplevel,
        image_path: Path,
        public_station_id: str,
        result: dict[str, object],
    ) -> None:
        if not window.winfo_exists():
            image_path.unlink(missing_ok=True)
            return
        try:
            qr_source = tk.PhotoImage(file=str(image_path))
            qr_image = qr_source.subsample(2, 2)
        except (OSError, tk.TclError) as error:
            self._show_pairing_error(window, image_path, str(error))
            return
        finally:
            image_path.unlink(missing_ok=True)

        for child in window.winfo_children():
            child.destroy()
        content = ttk.Frame(window, padding=9)
        content.pack(fill="both", expand=True)
        ttk.Label(
            content,
            text=tr("Escaneie no app M231Pro"),
            font=("Segoe UI", 10, "bold"),
        ).pack()
        qr_label = ttk.Label(content, image=qr_image)
        qr_label.image = qr_image
        qr_label.pack(pady=5)
        ttk.Label(
            content,
            text=tr("Estação: {station_id}").format(station_id=public_station_id),
            font=("Segoe UI", 8),
        ).pack()
        ttk.Label(
            content,
            text=tr("Código descartável: expira em 5 minutos e funciona somente uma vez."),
            foreground="#555555",
            font=("Segoe UI", 8),
            justify="center",
            wraplength=280,
        ).pack(pady=(2, 0))
        ttk.Button(
            content,
            text=tr("Fechar"),
            command=lambda: self._close_pairing_window(window),
        ).pack(pady=(7, 0))
        center_window_on_screen(window)
        expires_in_s = max(1, int(float(result.get("expires_in_s", 300))))
        window.after(expires_in_s * 1000, lambda: self._expire_pairing_window(window))

    def _show_pairing_error(
        self,
        window: tk.Toplevel,
        image_path: Path,
        detail: str,
    ) -> None:
        image_path.unlink(missing_ok=True)
        if window.winfo_exists():
            self._close_pairing_window(window)
        messagebox.showerror(
            tr("Vincular app"),
            tr("Não foi possível gerar o QR Code.\n\n{detail}").format(detail=detail),
            parent=self,
        )

    def _expire_pairing_window(self, window: tk.Toplevel) -> None:
        if window.winfo_exists():
            self._close_pairing_window(window)
            messagebox.showinfo(
                tr("Vincular app"),
                tr("O QR Code expirou. Clique em “Controle remoto” para gerar outro."),
                parent=self,
            )

    def _close_pairing_window(self, window: tk.Toplevel) -> None:
        if getattr(self, "_pairing_window", None) is window:
            self._pairing_window = None
        if window.winfo_exists():
            window.destroy()

    def _show_test_settings(self) -> None:
        window = getattr(self, "_settings_window", None)
        if window is not None and window.winfo_exists():
            window.deiconify()
            window.lift()
            window.focus_force()
            return

        window = tk.Toplevel(self)
        self._settings_window = window
        window.title(tr("Configurações do ensaio"))
        window.geometry("980x500")
        window.minsize(820, 420)
        window.transient(self)
        window.protocol("WM_DELETE_WINDOW", self._close_test_settings)
        apply_application_icon(window)

        content = ttk.Frame(window, padding=12)
        content.pack(fill="both", expand=True)
        ttk.Label(
            content,
            text=tr("Parâmetros do programa, corpo de prova e aquisição de longa duração."),
            foreground="#555",
        ).pack(anchor="w", pady=(0, 8))

        general = ttk.LabelFrame(content, text=tr("Identificação e limites"), padding=8)
        general.pack(fill="x", pady=(0, 8))
        general_fields = (
            (tr("Nome"), self.name_var, 30),
            (tr("Limite de segurança"), self.limit_var, 12),
            (tr("Unidade"), self.force_unit_var, 7),
            (tr("Posição inicial (mm)"), self.initial_var, 12),
            (tr("Posição mínima (mm)"), self.min_position_var, 12),
            (tr("Posição máxima (mm)"), self.max_position_var, 12),
            (tr("Ciclos"), self.cycles_var, 7),
            (tr("Espera retorno (s)"), self.wait_before_return_var, 12),
            (tr("Aquisição por deslocamento (mm)"), self.acquisition_interval_var, 12),
        )
        for column, (label, variable, width) in enumerate(general_fields):
            field = ttk.Frame(general)
            field.grid(
                row=0 if column < 5 else 1,
                column=column if column < 5 else column - 5,
                sticky="w",
                padx=(0, 12),
                pady=3,
            )
            label_widget = ttk.Label(
                field,
                text=(
                    f"{tr('Carga-alvo')} ({self.force_unit_var.get()})"
                    if variable is self.target_force_var
                    else label
                ),
            )
            label_widget.pack(anchor="w")
            if variable is self.target_force_var:
                self._target_force_labels.append(label_widget)
            if variable is self.force_unit_var:
                editor = ttk.Combobox(field, textvariable=variable, values=FORCE_UNITS, state="readonly", width=width)
                editor.bind("<<ComboboxSelected>>", self._on_force_unit_changed)
            else:
                editor = ttk.Entry(field, textvariable=variable, width=width)
            editor.pack(anchor="w")

        traction = ttk.LabelFrame(content, text=tr("Tração, durabilidade e norma"), padding=8)
        traction.pack(fill="x", pady=(0, 8))
        traction_fields = (
            (tr("Corpo de prova"), self.specimen_type_var, 18),
            (tr("Norma/procedimento"), self.standard_var, 42),
            (tr("Duração (h)"), self.duration_h_var, 10),
            (tr("Aquisição temporal (s)"), self.acquisition_interval_s_var, 14),
            (tr("Carga-alvo"), self.target_force_var, 12),
        )
        for column, (label, variable, width) in enumerate(traction_fields):
            field = ttk.Frame(traction)
            field.grid(row=0, column=column, sticky="w", padx=(0, 12), pady=3)
            label_widget = ttk.Label(
                field,
                text=(
                    f"{tr('Carga-alvo')} ({self.force_unit_var.get()})"
                    if variable is self.target_force_var
                    else label
                ),
            )
            label_widget.pack(anchor="w")
            if variable is self.target_force_var:
                self._target_force_labels.append(label_widget)
            if variable is self.specimen_type_var:
                editor = ttk.Combobox(
                    field,
                    textvariable=variable,
                    values=[specimen_label(value) for value in SPECIMEN_TYPES],
                    state="readonly",
                    width=width,
                )
            else:
                editor = ttk.Entry(field, textvariable=variable, width=width)
            editor.pack(anchor="w")

        ttk.Checkbutton(
            traction,
            text=tr("Retorno automático à posição inicial após a tração"),
            variable=self.auto_return_traction_var,
        ).grid(row=1, column=0, columnspan=len(traction_fields), sticky="w", pady=(5, 0))

        profile = ttk.LabelFrame(content, text=tr("Perfil de carga (opcional)"), padding=8)
        profile.pack(fill="x", pady=(0, 8))
        ttk.Label(profile, text=tr("JSON [{time_s, force_kn}]")).pack(anchor="w")
        ttk.Entry(profile, textvariable=self.load_profile_var).pack(fill="x", expand=True, pady=(2, 0))
        actions = ttk.Frame(content)
        actions.pack(fill="x", pady=(4, 0))
        ttk.Button(
            actions,
            text=tr("Aplicar configurações"),
            command=self._apply_test_settings,
        ).pack(side="right", padx=(8, 0))
        ttk.Button(actions, text=tr("Fechar"), command=self._close_test_settings).pack(side="right")

    def _close_test_settings(self) -> None:
        window = getattr(self, "_settings_window", None)
        self._settings_window = None
        if window is not None and window.winfo_exists():
            window.destroy()

    def _apply_test_settings(self) -> None:
        """Aplica os campos editados e sincroniza um ensaio de tração ativo."""
        try:
            program = self._collect_program()
        except (ValueError, TypeError) as error:
            messagebox.showerror(tr("Programação inválida"), str(error), parent=self)
            return

        if self._running and self._result_program is not None:
            current = self._result_program
            structural_fields = (
                "specimen_type",
                "steps",
                "position_min_mm",
                "position_max_mm",
                "initial_position_mm",
                "cycles",
            )
            if any(getattr(current, field) != getattr(program, field) for field in structural_fields):
                messagebox.showwarning(
                    tr("Ensaio em execução"),
                    tr("Durante o ensaio só é possível alterar duração, intervalo e carga. Pare o ensaio para alterar etapas ou limites."),
                    parent=self,
                )
                self._load_program_to_ui()
                return
            self._result_program = deepcopy(program)
            self._engine.program = program

        self.program = program
        self._load_program_to_ui()
        if self._running:
            self._save_checkpoint()
            self.status_var.set(
                tr("Configurações aplicadas. Duração do ensaio: ")
                + f"{format_duration_display(program.duration_h)}."
            )
        else:
            self.status_var.set(tr("Configurações aplicadas ao próximo ensaio."))

    def _load_program_to_ui(self) -> None:
        self.name_var.set(self.program.name)
        self.force_unit_var.set(self.program.force_unit)
        self._displayed_force_unit = self.program.force_unit
        self.limit_var.set(
            format_csv_number(
                force_from_kn(self.program.force_limit_kn, self.program.force_unit)
            )
        )
        self.initial_var.set(f"{self.program.initial_position_mm:g}")
        self.min_position_var.set(f"{self.program.position_min_mm:g}")
        self.max_position_var.set(f"{self.program.position_max_mm:g}")
        self.cycles_var.set(str(self.program.cycles))
        self.wait_before_return_var.set(
            f"{self.program.wait_before_decompression_s:g}"
        )
        self.acquisition_interval_var.set(
            f"{self.program.acquisition_interval_mm:g}"
        )
        self.specimen_type_var.set(specimen_label(self.program.specimen_type))
        self.standard_var.set(self.program.standard)
        self.duration_h_var.set(f"{self.program.duration_h:g}")
        self.acquisition_interval_s_var.set(f"{self.program.acquisition_interval_s:g}")
        self.target_force_var.set(
            format_csv_number(
                force_from_kn(self.program.target_force_kn, self.program.force_unit)
            )
        )
        self.load_profile_var.set(json.dumps(self.program.load_profile, ensure_ascii=False))
        self.auto_return_traction_var.set(self.program.auto_return_traction)
        moving_step = next(
            (
                step
                for step in self.program.steps
                if step.action in ("compressao", "tracao") and step.speed_mm_min > 0
            ),
            None,
        )
        if moving_step is not None and "manual_speed_var" in self.__dict__:
            self.manual_speed_var.set(f"{moving_step.speed_mm_min:g}")
        if "settings_summary_var" in self.__dict__:
            specimen = self.program.specimen_type or "compressao"
            self.settings_summary_var.set(
                tr("{name}  |  Corpo de prova: {specimen}  |  Duração: {duration}  |  Aquisição: {interval}").format(
                    name=self.program.name,
                    specimen=specimen_label(specimen),
                    duration=format_duration_display(self.program.duration_h),
                    interval=format_acquisition_interval(self.program),
                )
            )
        if "force_var" in self.__dict__:
            self.force_var.set(
                format_force(
                    self.__dict__.get("_last_force_kn", 0.0),
                    self.program.force_unit,
                    2,
                )
            )
        self._refresh_steps()

    def _on_force_unit_changed(self, _event=None) -> None:
        new_unit = self.force_unit_var.get()
        previous_unit = self._displayed_force_unit
        if new_unit == previous_unit:
            return
        try:
            current_value = self._number(self.limit_var.get())
            limit_kn = force_to_kn(current_value, previous_unit)
        except (ValueError, TypeError):
            self._displayed_force_unit = new_unit
            return
        self.limit_var.set(format_csv_number(force_from_kn(limit_kn, new_unit)))
        target_variable = self.__dict__.get("target_force_var")
        if target_variable is not None:
            try:
                target_kn = force_to_kn(
                    self._number(target_variable.get()), previous_unit
                )
                target_variable.set(
                    format_csv_number(force_from_kn(target_kn, new_unit))
                )
            except (ValueError, TypeError):
                pass
        self._displayed_force_unit = new_unit
        self._update_target_force_labels(new_unit)
        if "force_var" in self.__dict__:
            self.force_var.set(
                format_force(self.__dict__.get("_last_force_kn", 0.0), new_unit, 2)
            )
        self._publish_force_unit(new_unit)

    def _update_target_force_labels(self, unit: str) -> None:
        for label in self.__dict__.get("_target_force_labels", []):
            try:
                label.configure(text=f"Carga-alvo ({unit})")
            except tk.TclError:
                pass

    def _publish_force_unit(self, unit: str) -> None:
        machine = self.__dict__.get("machine")
        backend = getattr(machine, "backend", None)
        publish = getattr(backend, "set_display_unit", None)
        if callable(publish):
            try:
                publish(unit)
            except (OSError, RuntimeError, ValueError):
                pass
        if "chart" in self.__dict__:
            self._draw_chart()

    def _collect_program(self) -> TestProgram:
        try:
            load_profile = json.loads(self.load_profile_var.get() or "[]")
            if not isinstance(load_profile, list):
                raise ValueError("O perfil de carga deve ser uma lista JSON.")
        except json.JSONDecodeError as error:
            raise ValueError(f"Perfil de carga JSON invalido: {error.msg}") from error
        steps = self._steps_with_manual_speed(self.program.steps)
        # Ao trocar de compressão para tração pelos campos de configuração,
        # etapas antigas de compressão não podem continuar sendo validadas.
        # Isso fazia um novo ensaio de tração falhar com o alvo de posição
        # herdado do modelo de compressão, embora esse campo não seja usado
        # nesse tipo de ensaio.
        specimen_type = specimen_key(self.specimen_type_var.get())
        if specimen_type != "compressao":
            steps = [step for step in steps if step.action in ("tracao", "manter")]
            if not any(step.action == "tracao" for step in steps):
                steps.append(
                    TestStep(
                        "tracao",
                        target_position_mm=1.0,
                        speed_mm_min=self._number(self.manual_speed_var.get()),
                    )
                )
        program = TestProgram(
            name=self.name_var.get().strip(),
            force_limit_kn=force_to_kn(
                self._number(self.limit_var.get()), self.force_unit_var.get()
            ),
            force_unit=self.force_unit_var.get(),
            initial_position_mm=self._number(self.initial_var.get()),
            position_min_mm=self._number(self.min_position_var.get()),
            position_max_mm=self._number(self.max_position_var.get()),
            cycles=int(self.cycles_var.get()),
            wait_before_decompression_s=self._number(
                self.wait_before_return_var.get()
            ),
            acquisition_interval_mm=self._number(
                self.acquisition_interval_var.get()
            ),
            steps=steps,
            specimen_type=specimen_type,
            standard=self.standard_var.get().strip() or "Procedimento interno",
            duration_h=self._number(self.duration_h_var.get()),
            acquisition_interval_s=self._number(self.acquisition_interval_s_var.get()),
            target_force_kn=force_to_kn(
                self._number(self.target_force_var.get()), self.force_unit_var.get()
            ),
            traction_stiffness_kn_mm=self.program.traction_stiffness_kn_mm,
            load_profile=load_profile,
            auto_return_traction=self.auto_return_traction_var.get(),
        )
        program.validate()
        self.program = program
        self._sync_remote_recipe_from_program()
        return program

    def _steps_with_manual_speed(self, steps: list[TestStep]) -> list[TestStep]:
        """Inclui no programa a velocidade exibida no controle do software."""
        copied_steps = list(steps)
        if "manual_speed_var" not in self.__dict__:
            return copied_steps
        manual_speed = self._number(self.manual_speed_var.get())
        if manual_speed <= 0:
            raise ValueError("A velocidade deve ser maior que zero.")
        for index, step in enumerate(copied_steps):
            if step.action in ("compressao", "tracao"):
                copied_steps[index] = replace(step, speed_mm_min=manual_speed)
                break
        return copied_steps

    def _show_steps(self) -> None:
        if self._steps_window is not None and self._steps_window.winfo_exists():
            self._steps_window.deiconify()
            self._steps_window.lift()
            self._steps_window.focus_force()
            return

        window = tk.Toplevel(self)
        self._steps_window = window
        window.title(tr("Etapas programadas"))
        window.geometry("860x500")
        window.minsize(700, 360)
        window.transient(self)
        window.protocol("WM_DELETE_WINDOW", self._close_steps_window)

        content = ttk.Frame(window, padding=10)
        content.pack(fill="both", expand=True)
        ttk.Label(
            content,
            text=tr("Defina a sequência executada pelo ensaio. Clique duas vezes para editar uma etapa."),
            foreground="#555",
        ).pack(fill="x", pady=(0, 8))

        table = ttk.Frame(content)
        table.pack(fill="both", expand=True)
        columns = ("order", "action", "target", "speed", "duration", "wait_after")
        self.tree = ttk.Treeview(table, columns=columns, show="headings", height=14)
        headings = {
            "order": "#",
            "action": tr("Ação"),
            "target": tr("Posição-alvo (mm)"),
            "speed": tr("Velocidade (mm/min)"),
            "duration": tr("Duração (s)"),
            "wait_after": tr("Espera após (s)"),
        }
        widths = {
            "order": 45,
            "action": 190,
            "target": 140,
            "speed": 150,
            "duration": 85,
            "wait_after": 105,
        }
        for column in columns:
            self.tree.heading(column, text=headings[column])
            self.tree.column(column, width=widths[column], anchor="center")
        scrollbar = ttk.Scrollbar(table, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scrollbar.set)
        self.tree.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        self.tree.bind("<Double-1>", lambda _event: self._edit_selected_step())

        step_buttons = ttk.Frame(content, padding=(0, 8, 0, 0))
        step_buttons.pack(fill="x")
        ttk.Button(step_buttons, text=tr("+ Etapa"), command=self._add_step).pack(side="left")
        ttk.Button(step_buttons, text=tr("Editar"), command=self._edit_selected_step).pack(side="left", padx=4)
        ttk.Button(step_buttons, text=tr("Remover"), command=self._remove_step).pack(side="left", padx=4)
        ttk.Button(step_buttons, text="↑", width=3, command=lambda: self._move_step(-1)).pack(side="left", padx=(12, 2))
        ttk.Button(step_buttons, text="↓", width=3, command=lambda: self._move_step(1)).pack(side="left", padx=2)
        ttk.Button(step_buttons, text=tr("Fechar"), command=self._close_steps_window).pack(side="right")
        self._refresh_steps()
        self.tree.focus_set()

    def _close_steps_window(self) -> None:
        window = self._steps_window
        self._steps_window = None
        self.tree = None
        if window is not None and window.winfo_exists():
            window.destroy()

    def _refresh_steps(self) -> None:
        self._sync_remote_recipe_from_program()
        if hasattr(self, "steps_button_var"):
            self.steps_button_var.set(tr("Etapas programadas ({count})").format(count=len(self.program.steps)))
        if self.tree is None or not self.tree.winfo_exists():
            return
        self.tree.delete(*self.tree.get_children())
        for index, step in enumerate(self.program.steps, start=1):
            if step.action == "compressao":
                target = f"{step.target_position_mm:g}"
                speed = f"{step.speed_mm_min:g}"
                duration = "—"
            elif step.action == "descompressao":
                target = tr("posição inicial")
                speed = tr("igual à compressão")
                duration = "—"
            else:
                target = tr("posição atual")
                speed = "—"
                duration = f"{step.duration_s:g}"
            self.tree.insert(
                "",
                "end",
                values=(
                    index,
                tr(ACTION_LABELS[step.action]),
                    target,
                    speed,
                    duration,
                    f"{step.wait_after_s:g}",
                ),
            )

    def _apply_template(self, program: TestProgram) -> None:
        self._stop()
        self.program = program
        self.samples = []
        self._result_program = None
        self._load_program_to_ui()
        self._draw_chart()
        self.status_var.set(tr("Modelo carregado: {name}.").format(name=program.name))

    def _new_program(self) -> None:
        self._apply_template(
            TestProgram(steps=[TestStep("compressao", 50.0, 100.0), TestStep("descompressao")])
        )

    def _open_program(self) -> None:
        path = filedialog.askopenfilename(filetypes=[(tr("Arquivo de ensaio"), "*.json"), (tr("Todos"), "*.*")])
        if not path:
            return
        try:
            program = TestProgram.load(path)
            self._apply_template(program)
            LAST_IMPORTED_PROGRAM.parent.mkdir(parents=True, exist_ok=True)
            program.save(LAST_IMPORTED_PROGRAM)
            self.status_var.set(tr("Programa aberto: {name}").format(name=Path(path).name))
        except (OSError, ValueError, KeyError, TypeError) as error:
            messagebox.showerror(tr("Não foi possível abrir"), str(error))

    def _save_program(self) -> None:
        try:
            program = self._collect_program()
        except (ValueError, TypeError) as error:
            messagebox.showerror(tr("Programação inválida"), str(error))
            return
        path = filedialog.asksaveasfilename(defaultextension=".json", filetypes=[(tr("Arquivo de ensaio"), "*.json")])
        if path:
            program.save(path)
            self.status_var.set(tr("Programa salvo: {name}").format(name=Path(path).name))

    def _selected_index(self) -> int | None:
        if self.tree is None or not self.tree.winfo_exists():
            return None
        selected = self.tree.selection()
        return self.tree.index(selected[0]) if selected else None

    def _add_step(self) -> None:
        parent = self._steps_window or self
        dialog = StepDialog(parent, TestStep("compressao", 50.0, 100.0))
        self.wait_window(dialog)
        if dialog.result:
            self.program.steps.append(dialog.result)
            self._refresh_steps()

    def _edit_selected_step(self) -> None:
        index = self._selected_index()
        if index is None:
            messagebox.showinfo(
                tr("Editar etapa"),
                tr("Selecione uma etapa."),
                parent=self._steps_window or self,
            )
            return
        dialog = StepDialog(self._steps_window or self, replace(self.program.steps[index]))
        self.wait_window(dialog)
        if dialog.result:
            self.program.steps[index] = dialog.result
            self._refresh_steps()

    def _remove_step(self) -> None:
        index = self._selected_index()
        if index is not None:
            del self.program.steps[index]
            self._refresh_steps()

    def _move_step(self, offset: int) -> None:
        index = self._selected_index()
        if index is None or not 0 <= index + offset < len(self.program.steps):
            return
        self.program.steps[index], self.program.steps[index + offset] = (
            self.program.steps[index + offset],
            self.program.steps[index],
        )
        self._refresh_steps()
        if self.tree is not None and self.tree.winfo_exists():
            self.tree.selection_set(self.tree.get_children()[index + offset])

    def _start(self) -> None:
        try:
            program = self._collect_program()
        except (ValueError, TypeError) as error:
            messagebox.showerror(tr("Programação inválida"), str(error))
            return
        if "machine" not in self.__dict__:
            self.machine = MachineController()
        try:
            self.machine.configure_limits(program.position_min_mm, program.position_max_mm)
            configure_safety = getattr(self.machine, "configure_safety", None)
            if callable(configure_safety):
                configure_safety(program.force_limit_kn)
            configure_target_force = getattr(self.machine, "configure_target_force", None)
            if callable(configure_target_force):
                configure_target_force(
                    program.target_force_kn if program.specimen_type != "compressao" else None
                )
            traction_step = next(
                (step for step in program.steps if step.action == "tracao"), None
            )
            self.machine.begin_test(
                traction_step.speed_mm_min
                if (
                    traction_step is not None
                    and getattr(self.machine.backend, "is_physical", False)
                )
                else None
            )
            self._current_run_started_at_epoch = time.time()
        except (OSError, RuntimeError, TimeoutError, ValueError) as error:
            messagebox.showerror(tr("Não foi possível iniciar"), str(error))
            return
        self.samples = []
        self._live_chart_sample = None
        self._result_program = deepcopy(program)
        self._engine = (
            TractionEngine(program)
            if program.specimen_type != "compressao"
            else SimulationEngine(program)
        )
        self._sample_iter = iter(self._engine.samples())
        self._pending_sample = None
        self._started_monotonic = time.monotonic()
        self._pause_started_monotonic = None
        self._current_run_started_at = datetime.now(timezone.utc).isoformat()
        # O primeiro callback pode ocorrer antes da próxima leitura da thread
        # física. Não deixe uma telemetria parada da sessão anterior encerrar
        # o ensaio recém-iniciado.
        self._last_machine_telemetry = None
        self._current_run_finished_at = ""
        self._remote_run_id = self.__dict__.get("_remote_next_run_id", "") or secrets.token_hex(16)
        self._remote_next_run_id = ""
        self._remote_run_started_at = self._current_run_started_at
        self._remote_run_finished_at = ""
        self._remote_run_status = "running"
        self._remote_run_samples = []
        self._remote_run_last_sample_at = -1.0
        self._running = True
        self._paused = False
        self._schedule_chart_refresh()
        self._update_execution_controls()
        self._save_checkpoint()
        self._update_current_run_row()
        if getattr(self.machine.backend, "is_physical", False):
            self.status_var.set(
                tr("Ensaio em execução via {mode}. Carga e posição vêm da telemetria M231.").format(
                    mode=self.machine.mode_name
                )
            )
        else:
            self.status_var.set(
                tr("Ensaio em execução via {mode}. Carga = {force} enquanto não houver sensor conectado.").format(
                    mode=self.machine.mode_name,
                    force=format_force(0.0, program.force_unit),
                )
            )
        self._advance()

    def _save_checkpoint(self) -> None:
        if (
            "repository" not in self.__dict__
            or self._result_program is None
            or not getattr(self, "_current_run_started_at", "")
        ):
            return
        self.repository.save_checkpoint(
            self._result_program,
            self.samples,
            self.machine.mode_name,
            self._current_run_started_at,
            "pausado" if self._paused else "em execução",
            machine_state=None,
        )
        self._last_checkpoint_monotonic = time.monotonic()

    def _remember_physical_checkpoint(self, backend: object) -> None:
        # Checkpoints registram somente o progresso do ensaio. Referencias
        # fisicas e movimento manual nunca entram na memoria de recuperacao.
        return

    def _recover_checkpoint(self) -> None:
        checkpoint = self.repository.get_checkpoint()
        if checkpoint is None:
            # O histórico permanente não representa um ensaio ativo. Ao abrir
            # o programa sem checkpoint, mantenha a tela em "Novo ensaio"
            # para não apresentar aquisições antigas como retomáveis.
            return
        samples = list(checkpoint["samples"])
        program = checkpoint["program"]
        checkpoint_at = datetime.fromisoformat(
            str(checkpoint["checkpoint_at"]).replace("Z", "+00:00")
        )
        downtime_s = max(0.0, (datetime.now(timezone.utc) - checkpoint_at).total_seconds())
        elapsed_s = float(checkpoint["elapsed_s"]) + downtime_s
        resume = messagebox.askyesno(
            tr("Ensaio recuperável"),
            tr("Foi encontrado um ensaio interrompido com {count} aquisições.\nO tempo desligado ({downtime:.0f} s) será somado ao ensaio.\n\nDeseja continuar?").format(
                count=len(samples), downtime=downtime_s
            ),
            parent=self,
        )
        if not resume:
            self.repository.clear_checkpoint()
            return
        self.program = deepcopy(program)
        self.samples = samples
        self._result_program = deepcopy(program)
        self._load_program_to_ui()
        self._draw_chart()
        self.machine.configure_limits(program.position_min_mm, program.position_max_mm)
        configure_safety = getattr(self.machine, "configure_safety", None)
        if callable(configure_safety):
            configure_safety(program.force_limit_kn)
        configure_target_force = getattr(self.machine, "configure_target_force", None)
        if callable(configure_target_force):
            configure_target_force(
                program.target_force_kn if program.specimen_type != "compressao" else None
            )
        traction_step = next(
            (step for step in program.steps if step.action == "tracao"), None
        )
        self._recovered_physical_state = None
        self._recovered_sample = samples[-1] if samples else None
        # Se a máquina física já estiver conectada, nenhum movimento pode ser
        # comandado antes de restaurar a carga/posição do checkpoint.
        if not getattr(self.machine.backend, "is_physical", False):
            self.machine.begin_test(
                traction_step.speed_mm_min
                if (
                    traction_step is not None
                    and getattr(self.machine.backend, "is_physical", False)
                )
                else None
            )
        self._engine = (
            TractionEngine(
                program,
                start_elapsed_s=elapsed_s,
                start_position_mm=(samples[-1].position_mm if samples else None),
            )
            if program.specimen_type != "compressao"
            else SimulationEngine(program, start_elapsed_s=elapsed_s)
        )
        self._sample_iter = iter(self._engine.samples())
        self._pending_sample = None
        last_time = max((sample.time_s for sample in samples), default=-1.0)
        while True:
            try:
                candidate = next(self._sample_iter)
            except StopIteration:
                self._running = False
                self._update_execution_controls()
                self.repository.clear_checkpoint()
                self.status_var.set(tr("Ensaio recuperado já estava concluído."))
                return
            if candidate.time_s > last_time + 1e-9:
                self._pending_sample = candidate
                break
        if samples:
            self._restore_recovered_sample(samples[-1])
        self._current_run_started_at = str(checkpoint["started_at"])
        self._started_monotonic = time.monotonic() - elapsed_s
        self._pause_started_monotonic = None
        self._running = True
        self._paused = False
        self._update_execution_controls()
        self._update_current_run_row()
        self.status_var.set(
            tr("Ensaio recuperado. Tempo acumulado: {elapsed:.1f} s; continuando aquisição.").format(
                elapsed=elapsed_s
            )
        )
        self._advance()

    def _restore_recovered_sample(self, sample: Sample) -> None:
        """Reaplica a última aquisição para a tela e para o backend local."""
        if not getattr(self.machine.backend, "is_physical", False):
            self.machine.apply_sample(sample)
        self._last_force_kn = sample.force_kn
        force_unit = self._selected_force_unit()
        self.force_var.set(format_force(sample.force_kn, force_unit, 2))
        shown_position = position_for_display(
            self.program.initial_position_mm,
            sample.position_mm,
            self.program.specimen_type,
        )
        self.position_var.set(format_distance_mm(shown_position))
        self.displacement_var.set(format_distance_mm(displacement_for_display(
            self.program.initial_position_mm, sample.position_mm, sample.action, self.program.specimen_type
        )))
        self.time_var.set(format_elapsed_display(sample.time_s))
        self.stage_var.set(
            format_stage_status(
                sample.cycle,
                self.program.cycles,
                sample.action,
                sample.step,
            )
        )

    def _resume_physical_checkpoint(self, backend: object) -> bool:
        if not self.__dict__.get("_running", False):
            return True
        resume = getattr(backend, "resume_test", None)
        sample = getattr(self, "_recovered_sample", None)
        if callable(resume) and sample is not None:
            step = next(
                (item for item in self.program.steps if item.action == sample.action),
                None,
            )
            if step is None:
                speed = None
            elif sample.action == "descompressao":
                return_speed = next(
                    (item.speed_mm_min for item in self.program.steps if item.action == "compressao"),
                    step.speed_mm_min,
                )
                speed = abs(return_speed) * (
                    1 if self.program.initial_position_mm > sample.position_mm else -1
                )
            else:
                target = motion_target_position(
                    self.program.initial_position_mm,
                    sample.action,
                    step.target_position_mm,
                )
                speed = step.speed_mm_min * (
                    1 if target >= sample.position_mm else -1
                )
            resume(sample, speed)
        # O tempo em que a USB ficou fora nao cria movimento virtual.
        if sample is not None:
            self._started_monotonic = time.monotonic() - sample.time_s
        self._paused = False
        self._running = True
        self._update_execution_controls()
        return True

    def _load_latest_saved_run(self) -> None:
        """Restaura na tela o último ensaio concluído salvo no histórico."""
        latest_run = self.repository.latest_run()
        if latest_run is None:
            return
        self.program = deepcopy(latest_run.program)
        self.samples = list(latest_run.samples)
        self._result_program = deepcopy(latest_run.program)
        self._current_run_started_at = latest_run.started_at
        self._current_run_finished_at = getattr(latest_run, "ended_at", "")
        self._running = False
        self._paused = False
        self._update_execution_controls()
        self._load_program_to_ui()
        self._draw_chart()
        self.status_var.set(
            tr("Último ensaio carregado: #{run_id} — {name}.").format(
                run_id=latest_run.id, name=latest_run.program.name
            )
        )

    def _probe_hardware(self) -> None:
        result = probe_project_ftdi(DRIVER_ROOT)
        connection_label, connection_detail = machine_connection_presentation(result)
        self.hardware_var.set(connection_label)
        self.status_var.set(connection_detail)

    def _schedule_auto_connect(self, delay_ms: int = AUTO_CONNECT_RETRY_MS) -> None:
        if getattr(self.machine.backend, "is_physical", False):
            return
        if self._auto_connect_job is None:
            self._auto_connect_job = self.after(delay_ms, self._auto_connect_hardware)

    def _auto_connect_hardware(self) -> None:
        self._auto_connect_job = None
        if getattr(self.machine.backend, "is_physical", False):
            return
        self._start_hardware_connection()

    @staticmethod
    def _attempt_hardware_connection(*, expected_serial: str | None = None) -> HardwareConnectionAttempt:
        result = probe_project_ftdi(DRIVER_ROOT)
        if not result.devices or result.dll_path is None:
            return HardwareConnectionAttempt(result)
        selected_device = select_m231_device(result.devices)
        if selected_device is None and not any(
            device.flags & FT_FLAGS_OPENED for device in result.devices
        ):
            return HardwareConnectionAttempt(
                result, error=RuntimeError("Conecte uma única controladora M223Pro ou M231.")
            )
        if selected_device is None or selected_device.flags & FT_FLAGS_OPENED:
            return HardwareConnectionAttempt(
                result,
                error=RuntimeError(
                    "A controladora FTDI ja esta aberta por outro processo. "
                    "Feche TESTPro ou outro software que esteja usando a M231."
                ),
            )
        if expected_serial and selected_device.serial_number != expected_serial:
            return HardwareConnectionAttempt(
                result, error=RuntimeError(f"Aguardando a controladora de série {expected_serial}.")
            )
        calibration = (
            M231Calibration.for_testpro()
            if selected_device.description == "M223Pro"
            else M231Calibration(auto_zero_on_connect=False, legacy_panel_enabled=True)
        )
        backend = NativeM231Backend(
            result.dll_path,
            device_index=selected_device.index,
            device_serial_number=selected_device.serial_number or None,
            calibration=calibration,
        )
        try:
            backend.connect()
        except (OSError, RuntimeError, TimeoutError, ValueError) as error:
            try:
                backend.disconnect()
            except (OSError, RuntimeError, TimeoutError, ValueError):
                pass
            return HardwareConnectionAttempt(result, error=error)
        return HardwareConnectionAttempt(result, backend=backend)

    def _start_hardware_connection(self) -> None:
        if self._connection_thread is not None and self._connection_thread.is_alive():
            return
        self._connection_cancelled.clear()
        self.status_var.set(tr("Conectando à M231 sem bloquear a interface..."))

        def worker() -> None:
            attempt = self._attempt_hardware_connection(expected_serial=self._controller_serial)
            if self._connection_cancelled.is_set():
                if attempt.backend is not None:
                    attempt.backend.disconnect()
                return
            self._connection_results.put(attempt)

        self._connection_thread = threading.Thread(
            target=worker,
            name="m231-connection",
            daemon=True,
        )
        self._connection_thread.start()
        self._poll_hardware_connection()

    def _poll_hardware_connection(self) -> None:
        self._connection_poll_job = None
        if self._closing:
            return
        try:
            attempt = self._connection_results.get_nowait()
        except queue.Empty:
            self._connection_poll_job = self.after(
                CONNECT_RESULT_POLL_MS,
                self._poll_hardware_connection,
            )
            return

        self._connection_thread = None
        if not self._apply_hardware_connection(attempt, automatic=True):
            self._schedule_auto_connect()

    def _apply_hardware_connection(
        self,
        attempt: HardwareConnectionAttempt,
        automatic: bool,
    ) -> bool:
        result = attempt.probe
        connection_label, connection_detail = machine_connection_presentation(result)
        self.hardware_var.set(connection_label)
        if not result.devices:
            self.status_var.set(connection_detail)
            return False
        if result.dll_path is None:
            self.hardware_var.set(tr("MÁQUINA OFFLINE — DLL indisponível"))
            self.status_var.set(tr("Falha ao conectar: a DLL D2XX compatível não foi localizada."))
            return False
        if attempt.error is not None:
            connection_mode = "automaticamente" if automatic else "diretamente"
            self.hardware_var.set(tr("MÁQUINA OFFLINE — falha de conexão"))
            self.status_var.set(
                tr("Falha ao conectar {mode} com a M231: {error}").format(
                    mode=tr(connection_mode), error=attempt.error
                )
            )
            return False
        if attempt.backend is None:
            self.hardware_var.set(tr("MÁQUINA OFFLINE — conexão não confirmada"))
            self.status_var.set(tr("Falha ao conectar: a tentativa não retornou um controlador."))
            return False
        self._controller_serial = attempt.backend.device_serial_number
        self.machine.set_backend(attempt.backend)
        self._last_machine_telemetry = None
        resume_ok = self._resume_physical_checkpoint(attempt.backend)
        self._start_physical_telemetry(attempt.backend)
        self._publish_force_unit(self._selected_force_unit())
        label, detail = current_machine_connection_presentation(self.machine)
        self.hardware_var.set(label)
        if resume_ok:
            self.status_var.set(detail)
        return True

    def _connect_hardware(self, automatic: bool = False) -> bool:
        if automatic and getattr(self.machine.backend, "is_physical", False):
            return True
        return self._apply_hardware_connection(
            self._attempt_hardware_connection(
                expected_serial=self.__dict__.get("_controller_serial")
            ),
            automatic=automatic,
        )

    def _start_physical_telemetry(self, backend: object) -> None:
        """Lê a D2XX fora da thread do Tk para uma chamada nativa não congelar a UI."""
        telemetry = getattr(backend, "telemetry", None)
        if not callable(telemetry):
            return
        self._stop_physical_telemetry()
        self._physical_telemetry_async = True
        # Cada conexão precisa ter sua própria fila. A thread anterior pode
        # ainda estar saindo quando a reconexão começa; se ela publicar na
        # fila compartilhada, o erro antigo derruba a sessão recém-conectada
        # e deixa a controladora bloqueada após a reconexão.
        # A tela precisa do estado mais recente, nao de um historico de
        # leituras. Uma fila ilimitada pode nunca ficar vazia quando a placa
        # publica no mesmo ritmo do callback do Tk, prendendo a interface no
        # laço de drenagem e deixando os displays congelados.
        telemetry_results = queue.Queue(maxsize=1)
        self._telemetry_results = telemetry_results
        self._telemetry_stop = threading.Event()
        stop = self._telemetry_stop

        def publish(kind: str, value: object) -> None:
            item = (kind, value)
            while not stop.is_set():
                try:
                    telemetry_results.put_nowait(item)
                    return
                except queue.Full:
                    try:
                        telemetry_results.get_nowait()
                    except queue.Empty:
                        continue

        def worker() -> None:
            while not stop.is_set():
                try:
                    value = telemetry()
                except (OSError, RuntimeError, TimeoutError) as error:
                    publish("error", error)
                    return
                publish("value", value)
                if stop.wait(0.1):
                    return

        self._telemetry_thread = threading.Thread(
            target=worker,
            name="m231-telemetry",
            daemon=True,
        )
        self._telemetry_thread.start()

    def _stop_physical_telemetry(self) -> None:
        telemetry_stop = self.__dict__.get("_telemetry_stop")
        if telemetry_stop is not None:
            telemetry_stop.set()
        self._telemetry_thread = None
        self._physical_telemetry_async = False

    def _manual_speed(self) -> float:
        speed = self._number(self.manual_speed_var.get())
        if speed <= 0:
            raise ValueError("A velocidade manual deve ser maior que zero.")
        return speed

    def _manual_jog(self, direction: int) -> None:
        if self._running:
            messagebox.showwarning(tr("Controle manual"), tr("Pare o ensaio antes do movimento manual."))
            return
        try:
            self.machine.jog(direction, self._manual_speed())
        except (OSError, RuntimeError, TimeoutError, ValueError) as error:
            messagebox.showerror(tr("Controle manual"), str(error))
            return
        state = MachineState.JOG_UP if direction > 0 else MachineState.JOG_DOWN
        self._set_manual_motion_indicator(state)
        movement = "SUBINDO" if direction > 0 else "DESCENDO"
        self.status_var.set(
            tr("Máquina {movement}. Use Parar para interromper.").format(
                movement=tr(movement)
            )
        )

    def _manual_stop(self) -> None:
        self.machine.stop()
        self._return_direction = 0
        self._set_manual_motion_indicator(MachineState.STOPPED)
        self.status_var.set(tr("Movimento manual parado."))

    def _return_position(self) -> None:
        if self._running:
            messagebox.showwarning(tr("Retornar posição"), tr("Pare o ensaio antes de retornar a posição."))
            return
        try:
            target_position = self._number(self.initial_var.get())
            return_speed = self._manual_speed()
            self.machine.return_position(target_position, return_speed)
        except (OSError, RuntimeError, TimeoutError, ValueError) as error:
            messagebox.showerror(tr("Retornar posição"), str(error))
            return
        current_position = self.__dict__.get("_last_machine_position")
        if current_position is not None:
            self._return_direction = (
                1 if target_position > current_position else -1
                if target_position < current_position else 0
            )
            self._set_manual_motion_indicator(MachineState.RETURNING)
        self.status_var.set(
            tr("Retornando para {position:g} mm a {speed:g} mm/min.").format(
                position=target_position, speed=return_speed
            )
        )

    def _set_manual_motion_indicator(self, state: MachineState) -> None:
        """Destaca a direção que a máquina está executando neste momento."""
        if not all(
            hasattr(self, name)
            for name in ("up_button", "manual_stop_button", "down_button")
        ):
            return

        direction = 0
        if state == MachineState.JOG_UP:
            direction = 1
        elif state == MachineState.JOG_DOWN:
            direction = -1
        elif state == MachineState.RETURNING:
            direction = self._return_direction

        self.up_button.configure(
            text=tr("▲  SUBINDO...") if direction > 0 else tr("▲  SUBIR"),
            style="MovementUpActive.TButton" if direction > 0 else "Movement.TButton",
        )
        self.down_button.configure(
            text=tr("▼  DESCENDO...") if direction < 0 else tr("▼  DESCER"),
            style="MovementDownActive.TButton" if direction < 0 else "Movement.TButton",
        )
        self.manual_stop_button.configure(
            text=tr("■  PARAR AGORA") if direction else tr("■  PARAR"),
            style="MovementStopActive.TButton" if direction else "MovementStop.TButton",
        )

    def _zero_position(self) -> None:
        if self._running:
            messagebox.showwarning(tr("Zerar posição"), tr("Pare o ensaio antes de zerar."))
            return
        self.machine.zero_position()
        self.status_var.set(tr("Posição zerada."))

    def _zero_force(self) -> None:
        self.machine.zero_force()
        self.status_var.set(tr("Carga zerada."))

    def _poll_machine(self) -> None:
        try:
            if getattr(self.machine.backend, "is_physical", False):
                if self.__dict__.get("_physical_telemetry_async", False):
                    try:
                        result_kind, result_value = self._telemetry_results.get_nowait()
                    except queue.Empty:
                        telemetry = None
                    else:
                        if result_kind == "error":
                            raise result_value
                        telemetry = result_value
                    if telemetry is None:
                        self.after(100, self._poll_machine)
                        return
                else:
                    telemetry = self.machine.telemetry()
            else:
                telemetry = self.machine.telemetry()
        except (OSError, RuntimeError, TimeoutError) as error:
            self.hardware_var.set(tr("MÁQUINA OFFLINE — falha de comunicação"))
            self.machine_state_var.set(tr("Falha de comunicação"))
            if getattr(self.machine.backend, "is_physical", False):
                self._stop_physical_telemetry()
                was_running = getattr(self, "_running", False)
                # Preserve o ensaio congelado ate a M231 voltar; a maquina
                # local nao deve avancar nem carregar estado fisico anterior.
                self._paused = was_running
                self._pause_started_monotonic = (
                    time.monotonic() if was_running else None
                )
                self._update_execution_controls()
                if was_running:
                    self._recovered_sample = self.samples[-1] if self.samples else None
                    self._recovered_physical_state = None
                self._return_direction = 0
                try:
                    self.machine.disconnect()
                except (OSError, RuntimeError, TimeoutError):
                    pass
                self.machine.backend = LocalMachineBackend()
                self.status_var.set(
                    tr("Conexão perdida: {error}. Aguardando a máquina para reconectar automaticamente.").format(
                        error=error
                    )
                )
                self._schedule_auto_connect(0)
            else:
                self.status_var.set(str(error))
            self.after(500, self._poll_machine)
            return
        previous_position = self._last_machine_position
        if (
            getattr(self.machine.backend, "is_physical", False)
            and getattr(self, "_running", False)
            and telemetry.state in (MachineState.STOPPED, MachineState.ALARM)
            and telemetry.timestamp < self.__dict__.get("_current_run_started_at_epoch", 0.0)
        ):
            self.after(100, self._poll_machine)
            return
        previous_state = self.__dict__.get("_last_machine_state")
        if telemetry.state == MachineState.RETURNING and previous_position is not None:
            position_change = telemetry.position_mm - previous_position
            if abs(position_change) > 1e-9:
                self._return_direction = 1 if position_change > 0 else -1
        elif telemetry.state != MachineState.RETURNING:
            self._return_direction = 0
        self._last_machine_position = telemetry.position_mm
        self._last_force_kn = telemetry.force_kn
        self._last_machine_telemetry = telemetry
        self._remember_physical_checkpoint(self.machine.backend)
        self._update_live_chart_sample(telemetry)
        previous_force = self.__dict__.get("_previous_physical_force_kn")
        self._previous_physical_force_kn = telemetry.force_kn
        self._last_machine_state = telemetry.state
        if (
            getattr(self, "_running", False)
            and time.monotonic() - self.__dict__.get("_last_checkpoint_monotonic", 0.0)
            >= 0.5
        ):
            self._save_checkpoint()
        self._set_manual_motion_indicator(telemetry.state)
        if (
            getattr(self.machine.backend, "is_physical", False)
            and getattr(self, "_running", False)
            and not getattr(self, "_paused", False)
            and previous_force is not None
            and previous_force >= max(0.05, self.program.target_force_kn * 0.5)
            and telemetry.force_kn <= previous_force * 0.65
        ):
            self._paused = True
            self._pause_started_monotonic = time.monotonic()
            self.machine.pause()
            self._update_execution_controls()
            self.stage_var.set(tr("PAUSADO — POSSÍVEL RUPTURA DO PINO"))
            self.status_var.set(
                tr("Queda brusca de carga detectada; ensaio pausado. Reposicione a máquina e pressione Continuar para testar os pinos restantes.")
            )
            self._save_checkpoint()
            self.after(100, self._poll_machine)
            return
        force_unit = self._selected_force_unit()
        program = self.__dict__.get("program")
        initial_position = float(getattr(program, "initial_position_mm", 0.0))
        specimen_type = str(getattr(program, "specimen_type", "compressao"))
        shown_position = position_for_display(
            initial_position,
            telemetry.position_mm,
            specimen_type,
        )
        samples = self.__dict__.get("samples", [])
        latest_sample = samples[-1] if samples else None
        current_action = (
            self.__dict__.get("_pending_sample").action
            if self.__dict__.get("_pending_sample") is not None
            else latest_sample.action if latest_sample is not None else (
                "compressao" if specimen_type == "compressao" else "tracao"
            )
        )
        if telemetry.state == MachineState.JOG_DOWN:
            current_action = "compressao" if specimen_type == "compressao" else "descompressao"
        elif telemetry.state == MachineState.JOG_UP:
            current_action = "descompressao" if specimen_type == "compressao" else "tracao"
        self.force_var.set(format_force(telemetry.force_kn, force_unit, 2))
        self.position_var.set(format_distance_mm(shown_position))
        self.displacement_var.set(format_distance_mm(displacement_for_display(
            initial_position, telemetry.position_mm, current_action, specimen_type
        )))
        state_labels = {
            MachineState.IDLE: (
                tr("Máquina pronta e parada.")
                if telemetry.hardware_connected
                else tr("Pronta em modo local")
            ),
            MachineState.JOG_UP: tr("Máquina SUBINDO"),
            MachineState.JOG_DOWN: tr("Máquina DESCENDO"),
            MachineState.RETURNING: tr("Retornando posição"),
            MachineState.RUNNING: tr("Ensaio em execução"),
            MachineState.PAUSED: tr("Ensaio pausado"),
            MachineState.STOPPED: tr("Parada"),
            MachineState.ALARM: f"{tr('ALARME')}: {telemetry.alarm}",
            MachineState.OFFLINE: tr("Máquina offline"),
        }
        self.machine_state_var.set(state_labels[telemetry.state])
        if telemetry.state != previous_state:
            status_messages = {
                MachineState.IDLE: (
                    tr("Máquina pronta e parada.")
                    if telemetry.hardware_connected
                    else tr("Sistema pronto em modo local.")
                ),
                MachineState.JOG_UP: tr("Máquina SUBINDO."),
                MachineState.JOG_DOWN: tr("Máquina DESCENDO."),
                MachineState.RETURNING: tr("Máquina retornando para a posição inicial."),
                MachineState.RUNNING: tr("Ensaio em execução."),
                MachineState.PAUSED: tr("Máquina pausada."),
                MachineState.STOPPED: (
                    f"Máquina PARADA — {telemetry.alarm}."
                    if telemetry.alarm
                    else tr("Máquina PARADA.")
                ),
                MachineState.ALARM: f"{tr('ALARME')} — {telemetry.alarm}",
                MachineState.OFFLINE: tr("Máquina offline."),
            }
            self.status_var.set(status_messages[telemetry.state])
        if telemetry.state in (MachineState.STOPPED, MachineState.ALARM):
            self._stop_active_physical_run(telemetry)
        self.after(100, self._poll_machine)

    def _stop_active_physical_run(self, telemetry: MachineTelemetry) -> None:
        """Finaliza o agendamento quando a M231 confirma uma parada física."""
        if not getattr(self, "_running", False):
            return
        self._running = False
        self._paused = False
        self._sample_iter = None
        self._pending_sample = None
        self._update_execution_controls()
        self._mark_remote_run_finished("faulted")
        self._set_manual_motion_indicator(MachineState.STOPPED)
        if telemetry.state == MachineState.ALARM:
            self.stage_var.set(tr("PARADA DE SEGURANÇA"))
            result_status = "alarme"
        else:
            self.stage_var.set(tr("PARADA FÍSICA CONFIRMADA"))
            result_status = "interrompido"
        reason = telemetry.alarm or tr("A controladora confirmou a parada.")
        self.status_var.set(tr("Ensaio interrompido: {alarm}").format(alarm=reason))
        if self.samples:
            self._persist_result(result_status)

    def _update_live_chart_sample(self, telemetry: object) -> None:
        """Mantém no gráfico a última telemetria sem persistir uma amostra extra."""
        if not getattr(self, "_running", False):
            return
        if not all(
            hasattr(telemetry, attribute)
            for attribute in ("force_kn", "position_mm", "displacement_mm")
        ):
            return
        started = getattr(self, "_started_monotonic", time.monotonic())
        paused_at = getattr(self, "_pause_started_monotonic", None)
        clock = paused_at if paused_at is not None else time.monotonic()
        elapsed_s = max(0.0, clock - started)
        latest = self.samples[-1] if self.samples else None
        self._live_chart_sample = Sample(
            elapsed_s,
            float(telemetry.force_kn),
            float(telemetry.position_mm),
            float(telemetry.displacement_mm),
            latest.cycle if latest is not None else 1,
            latest.step if latest is not None else 0,
            latest.action if latest is not None else "inicio",
            False,
        )
        if hasattr(self, "chart"):
            self._draw_chart()

    def _close_app(self) -> None:
        if getattr(self, "_closing", False):
            return
        try:
            self._closing = True
            if getattr(self, "_running", False):
                self._save_checkpoint()
            clock_job = getattr(self, "_clock_job", None)
            if clock_job is not None:
                self.after_cancel(clock_job)
                self._clock_job = None
            chart_job = self.__dict__.get("_chart_job")
            if chart_job is not None:
                self.after_cancel(chart_job)
                self._chart_job = None
            self._connection_cancelled.set()
            self._stop_physical_telemetry()
            if self._auto_connect_job is not None:
                self.after_cancel(self._auto_connect_job)
                self._auto_connect_job = None
            if self._connection_poll_job is not None:
                self.after_cancel(self._connection_poll_job)
                self._connection_poll_job = None
            self._stop_remote_presence()
            while True:
                try:
                    attempt = self._connection_results.get_nowait()
                except queue.Empty:
                    break
                if attempt.backend is not None:
                    attempt.backend.disconnect()
            self.machine.disconnect()
        finally:
            self.destroy()

    def _terminate_old_processes(self) -> None:
        """Remove instancias antigas do produto e encerra esta janela."""
        if self._running:
            messagebox.showwarning(
                tr("Ensaio em andamento"),
                tr("Pare o ensaio antes de encerrar os processos do M231Pro."),
                parent=self,
            )
            return
        if not messagebox.askyesno(
            tr("Encerrar processos"),
            tr("Isso encerrara outras instancias do M231Pro encontradas nesta maquina e fechara esta janela. Deseja continuar?"),
            parent=self,
        ):
            return
        try:
            terminated = terminate_other_m231pro_processes()
        except (OSError, RuntimeError, ValueError) as error:
            messagebox.showerror(
                tr("Falha ao encerrar processos"),
                tr("Nao foi possivel concluir a limpeza dos processos:\n{error}").format(error=error),
                parent=self,
            )
            return
        self.status_var.set(
            tr("{count} instancia(s) antiga(s) encerrada(s). Fechando...").format(
                count=len(terminated)
            )
        )
        self.after(150, self._close_app)

    def _advance(self) -> None:
        if not self._running:
            return
        if getattr(self, "_clock_job", None) is None:
            self._update_elapsed_clock()
        if self._paused:
            self.after(50, self._advance)
            return
        try:
            if self._pending_sample is None:
                self._pending_sample = next(self._sample_iter)
            sample = self._pending_sample
        except StopIteration:
            self._running = False
            self._update_execution_controls()
            self.machine.complete()
            self._mark_remote_run_finished("completed")
            self.stage_var.set(tr("Ensaio concluído"))
            self._draw_chart()
            run_id = self._persist_result("concluído")
            self.status_var.set(
                tr("Ensaio concluído. {count} aquisições disponíveis para exportação (intervalo de {interval}). Execução #{run_id} salva no histórico.").format(
                    count=len(self.samples),
                    interval=format_acquisition_interval(self._result_program or self.program),
                    run_id=run_id,
                )
            )
            return
        delay_ms = remaining_delay_ms(
            sample.time_s,
            self._started_monotonic,
            time.monotonic(),
        )
        if delay_ms > 0:
            self.after(delay_ms, self._advance)
            return
        self._pending_sample = None
        self.machine.apply_sample(sample)
        traction_finished = (
            sample.action == "tracao"
            and self.program.auto_return_traction
            and sample.time_s >= self.program.duration_h * 3600.0 - 1e-9
        )
        physical = None
        physical_stop = False
        if getattr(self.machine.backend, "is_physical", False):
            physical = self.__dict__.get("_last_machine_telemetry")
            if physical is None or not physical.hardware_connected:
                physical = self.machine.telemetry()
            sample = replace(
                sample,
                force_kn=physical.force_kn,
                position_mm=physical.position_mm,
                displacement_mm=physical.displacement_mm,
                action=(
                    "limite_seguranca"
                    if physical.state == MachineState.ALARM
                    else sample.action
                ),
            )
            physical_stop = physical.state in (MachineState.STOPPED, MachineState.ALARM)
            sample = replace(
                sample,
                displacement_mm=displacement_for_display(
                    self.program.initial_position_mm,
                    sample.position_mm,
                    sample.action,
                    self.program.specimen_type,
                ),
            )
        if traction_finished and not physical_stop:
            traction_step = next(
                step for step in self.program.steps if step.action == "tracao"
            )
            self.machine.return_position(
                self.program.initial_position_mm,
                traction_step.speed_mm_min,
            )
        if sample.acquired:
            self.samples.append(sample)
            self._save_checkpoint()
            self._draw_chart()
            self._update_current_run_row()
        self._last_force_kn = sample.force_kn
        force_unit = self._selected_force_unit()
        self.force_var.set(format_force(sample.force_kn, force_unit, 2))
        shown_position = position_for_display(
            self.program.initial_position_mm,
            sample.position_mm,
            self.program.specimen_type,
        )
        self.position_var.set(format_distance_mm(shown_position))
        self.displacement_var.set(format_distance_mm(sample.displacement_mm))
        self.time_var.set(format_elapsed_display(sample.time_s))
        if physical_stop and physical is not None:
            self._stop_active_physical_run(physical)
            return
        if sample.action == "limite_seguranca":
            self._running = False
            self._update_execution_controls()
            self.machine.emergency_stop("Limite de carga excedido")
            self._mark_remote_run_finished("faulted")
            self.stage_var.set(tr("PARADA DE SEGURANÇA"))
            self.status_var.set(
                tr("Ensaio interrompido: carga {current} ultrapassou o limite de {limit}.").format(
                    current=format_force(sample.force_kn, force_unit),
                    limit=format_force(self.program.force_limit_kn, force_unit),
                )
            )
            self._draw_chart()
            self._persist_result("alarme")
            return
        self.stage_var.set(
            format_stage_status(
                sample.cycle,
                self.program.cycles,
                sample.action,
                sample.step,
            )
        )
        if traction_finished:
            # O ensaio termina no tempo configurado. O retorno é movimento
            # físico independente e não deve prolongar o relógio do ensaio.
            self._running = False
            self._update_execution_controls()
            self._pending_sample = None
            self._mark_remote_run_finished("completed")
            self._draw_chart()
            run_id = self._persist_result("concluído")
            self.stage_var.set(tr("Ensaio concluído · retornando à posição inicial"))
            self.status_var.set(
                tr("Ensaio concluído em {time:.2f} s; retorno comandado pela velocidade configurada. Execução #{run_id} salva no histórico.").format(
                    time=sample.time_s, run_id=run_id
                )
            )
            return
        self.after(1, self._advance)

    def _update_elapsed_clock(self) -> None:
        """Atualiza o relógio visual continuamente, sem depender de aquisições."""
        if not self._running:
            self._clock_job = None
            return
        reference = self._pause_started_monotonic
        now = reference if reference is not None else time.monotonic()
        elapsed_s = max(0.0, now - self._started_monotonic)
        self.time_var.set(format_elapsed_display(elapsed_s))
        self._clock_job = self.after(100, self._update_elapsed_clock)

    def _schedule_chart_refresh(self) -> None:
        """Mantém o gráfico visualmente atualizado uma vez por segundo."""
        if "tk" not in self.__dict__:
            return
        chart_job = self.__dict__.get("_chart_job")
        if chart_job is not None:
            self.after_cancel(chart_job)
        self._chart_job = self.after(1000, self._refresh_chart)

    def _refresh_chart(self) -> None:
        self._chart_job = None
        if not self._running:
            return
        self._draw_chart()
        self._schedule_chart_refresh()

    def _toggle_pause(self) -> None:
        if not self._running:
            return
        self._paused = not self._paused
        now = time.monotonic()
        if self._paused:
            self._pause_started_monotonic = now
            self.machine.pause()
        elif self._pause_started_monotonic is not None:
            self._started_monotonic += now - self._pause_started_monotonic
            self._pause_started_monotonic = None
            self.machine.resume()
        self._update_execution_controls()
        self._update_current_run_row()
        self.status_var.set(tr("Ensaio pausado.") if self._paused else tr("Ensaio retomado."))

    def _stop(self) -> None:
        was_running = getattr(self, "_running", False)
        self._running = False
        chart_job = self.__dict__.get("_chart_job")
        if chart_job is not None:
            self.after_cancel(chart_job)
            self._chart_job = None
        self._paused = False
        self._sample_iter = None
        self._pending_sample = None
        self._live_chart_sample = None
        self._pause_started_monotonic = None
        if hasattr(self, "machine"):
            self.machine.stop()
        self._update_execution_controls()
        if hasattr(self, "stage_var"):
            self.stage_var.set(tr("Parado"))
            self.status_var.set(tr("Execução parada pela operação."))
        if was_running and self.samples:
            self._mark_remote_run_finished("cancelled")
            self._persist_result("interrompido")
        else:
            self._update_current_run_row()

    def _persist_result(self, status: str) -> int:
        if "repository" not in self.__dict__ or self._result_program is None:
            return 0
        mode = self.machine.mode_name
        started_at = self._current_run_started_at or datetime.now(timezone.utc).isoformat()
        finished_at = self.__dict__.get("_current_run_finished_at", "") or datetime.now(timezone.utc).isoformat()
        self._current_run_started_at = started_at
        self._current_run_finished_at = finished_at
        run_id = self.repository.save_run(
            self._result_program,
            self.samples,
            mode,
            status,
            started_at=started_at,
            ended_at=finished_at,
        )
        clear_checkpoint = getattr(self.repository, "clear_checkpoint", None)
        if callable(clear_checkpoint):
            clear_checkpoint()
        session_runs = self.__dict__.setdefault("_session_runs", [])
        session_runs.insert(
            0,
            {
                "id": run_id,
                "started_at": started_at,
                "ended_at": finished_at,
                "program_name": self._result_program.name,
                "mode": mode,
                "status": status,
                "sample_count": len(self.samples),
            },
        )
        self._refresh_run_list()
        return run_id

    @staticmethod
    def _display_run_mode(mode: object) -> str:
        """Resume o modo tecnico para a coluna de conectividade da lista."""
        normalized_mode = str(mode).casefold()
        if "local" in normalized_mode or "offline" in normalized_mode:
            return "Offline"
        return "Online"

    def _active_run_values(self) -> tuple[object, ...]:
        program = self._result_program or self.program
        started_at = self._current_run_started_at or datetime.now(timezone.utc).isoformat()
        status = "pausado" if self._paused else "em execução"
        return (
            "Atual",
            format_local_datetime(started_at),
            program.name,
            self._display_run_mode(self.machine.mode_name),
            status,
            len(self.samples),
        )

    @staticmethod
    def _sync_run_checkboxes(tree: ttk.Treeview) -> None:
        selected = set(tree.selection())
        for item in tree.get_children():
            tree.item(item, text="☑" if item in selected else "☐")

    def _toggle_run_checkbox(self, event: tk.Event) -> str | None:
        tree = event.widget
        if tree.identify_region(event.x, event.y) != "tree":
            return None
        item = tree.identify_row(event.y)
        if not item:
            return "break"
        if item in tree.selection():
            tree.selection_remove(item)
        else:
            tree.selection_add(item)
        tree.focus(item)
        self._sync_run_checkboxes(tree)
        return "break"

    def _enable_run_checkboxes(self, tree: ttk.Treeview) -> None:
        tree.bind("<Button-1>", self._toggle_run_checkbox, add="+")
        tree.bind(
            "<<TreeviewSelect>>",
            lambda _event: self._sync_run_checkboxes(tree),
            add="+",
        )

    def _update_current_run_row(self) -> None:
        tree = self.__dict__.get("run_list_tree")
        if tree is None or not tree.winfo_exists():
            return
        current_item = "current-run"
        if getattr(self, "_running", False) and self._result_program is not None:
            values = self._active_run_values()
            if tree.exists(current_item):
                tree.item(current_item, values=values)
            else:
                tree.insert(
                    "",
                    0,
                    iid=current_item,
                    text="☐",
                    values=values,
                    tags=("current",),
                )
            tree.tag_configure("current", background="#fff3cd")
        elif tree.exists(current_item):
            tree.delete(current_item)

    def _refresh_run_list(self) -> None:
        tree = self.__dict__.get("run_list_tree")
        if tree is None or not tree.winfo_exists():
            return
        selected_items = set(tree.selection())
        tree.delete(*tree.get_children())
        if getattr(self, "_running", False) and self._result_program is not None:
            tree.insert(
                "",
                "end",
                iid="current-run",
                text="☐",
                values=self._active_run_values(),
                tags=("current",),
            )
            tree.tag_configure("current", background="#fff3cd")
        for run in self.__dict__.get("_session_runs", []):
            item = tree.insert(
                "",
                "end",
                iid=f"run-{run['id']}",
                text="☐",
                values=(
                    run["id"],
                    format_local_datetime(run["started_at"]),
                    run["program_name"],
                    self._display_run_mode(run["mode"]),
                    run["status"],
                    run["sample_count"],
                ),
            )
        restored_items = [
            item for item in selected_items if tree.exists(item)
        ]
        if restored_items:
            tree.selection_set(*restored_items)
        self._sync_run_checkboxes(tree)

    def _delete_selected_run(
        self,
        tree: ttk.Treeview | None = None,
        parent: tk.Misc | None = None,
        *,
        permanent: bool = False,
    ) -> bool:
        target = tree or self.__dict__.get("run_list_tree")
        parent = parent or self
        if target is None:
            return False
        selected_items = tuple(target.selection())
        if not selected_items:
            messagebox.showinfo(
                tr("Excluir ensaios"),
                tr("Marque um ou mais ensaios na lista."),
                parent=parent,
            )
            return False

        selected_runs: list[tuple[str, tuple[object, ...]]] = []
        for item in selected_items:
            values = target.item(item, "values")
            if values:
                selected_runs.append((item, tuple(values)))
        if not selected_runs:
            return False

        includes_current = any(values[0] == "Atual" for _, values in selected_runs)
        stored_runs = [
            (item, int(values[0]), str(values[2]))
            for item, values in selected_runs
            if values[0] != "Atual"
        ]
        if permanent:
            if len(stored_runs) == 1:
                _, run_id, run_name = stored_runs[0]
                question = tr("Excluir definitivamente o ensaio #{run_id} — {name}?").format(run_id=run_id, name=run_name)
                title = tr("Excluir ensaio do histórico")
            else:
                question = tr("Excluir definitivamente os {count} ensaios selecionados do histórico?").format(count=len(stored_runs))
                title = tr("Excluir ensaios do histórico")
        elif includes_current and stored_runs:
            question = tr("O ensaio atual será parado e seus dados adquiridos serão descartados.\n\nTambém serão removidos da tela {count} ensaio(s) desta sessão. Os ensaios já concluídos continuarão no histórico permanente. Continuar?").format(count=len(stored_runs))
            title = tr("Remover ensaios da sessão")
        elif includes_current:
            question = tr("O ensaio está em execução. Deseja pará-lo e descartar os dados adquiridos desta execução?")
            title = tr("Descartar ensaio atual")
        elif len(stored_runs) == 1:
            question = tr("Remover este ensaio da lista da sessão?\n\nEle continuará salvo no histórico permanente.")
            title = tr("Remover da sessão")
        else:
            question = tr("Remover os {count} ensaios selecionados da lista desta sessão?\n\nEles continuarão salvos no histórico permanente.").format(count=len(stored_runs))
            title = tr("Remover da sessão")
        if not messagebox.askyesno(title, question, parent=parent):
            return False

        deleted_count = 0
        if includes_current:
            try:
                self.machine.stop()
            except (OSError, RuntimeError, TimeoutError) as error:
                messagebox.showerror(
                    tr("Excluir ensaio atual"),
                    tr("Não foi possível parar a máquina com segurança:\n{error}").format(error=error),
                    parent=parent,
                )
                return False
            self._running = False
            self._paused = False
            self._update_execution_controls()
            self._sample_iter = None
            self._pending_sample = None
            self._pause_started_monotonic = None
            self.samples = []
            self._result_program = None
            self.stage_var.set(tr("Aguardando"))
            self.time_var.set("0,00 s")
            self._draw_chart()
            deleted_count += 1

        missing_ids: list[int] = []
        removed_items: list[str] = []
        removed_ids: set[int] = set()
        for item, run_id, _run_name in stored_runs:
            if not permanent or self.repository.delete_run(run_id):
                deleted_count += 1
                removed_items.append(item)
                removed_ids.add(run_id)
            else:
                missing_ids.append(run_id)

        if removed_ids:
            session_runs = self.__dict__.get("_session_runs", [])
            self._session_runs = [
                run for run in session_runs if int(run["id"]) not in removed_ids
            ]

        main_tree = self.__dict__.get("run_list_tree")
        if target is not main_tree:
            for item in removed_items:
                if target.exists(item):
                    target.delete(item)
            self._sync_run_checkboxes(target)
        self._refresh_run_list()

        if missing_ids:
            missing_text = ", ".join(f"#{run_id}" for run_id in missing_ids)
            messagebox.showerror(
                tr("Excluir ensaios"),
                tr("Não foi possível encontrar: {items}.").format(items=missing_text),
                parent=parent,
            )
        if deleted_count:
            if deleted_count == 1:
                status = (
                    tr("1 ensaio foi excluído do histórico permanente.")
                    if permanent
                    else tr("1 ensaio foi removido da lista desta sessão.")
                )
            else:
                status = (
                    tr("{count} ensaios foram excluídos do histórico permanente.").format(count=deleted_count)
                    if permanent
                    else tr("{count} ensaios foram removidos da lista desta sessão.").format(count=deleted_count)
                )
            self.status_var.set(status)
        return deleted_count > 0

    def _save_run_report(self, run, parent: tk.Misc) -> bool:
        path = filedialog.asksaveasfilename(
            parent=parent,
            title=tr("Salvar relatório do ensaio"),
            initialfile=report_filename(run),
            defaultextension=".pdf",
            filetypes=[(tr("Relatório PDF"), "*.pdf")],
        )
        if not path:
            return False
        try:
            generate_run_report_pdf(path, run)
        except OSError as error:
            messagebox.showerror(
                tr("Salvar relatório"),
                tr("Não foi possível salvar o relatório:\n{error}").format(error=error),
                parent=parent,
            )
            return False
        self.status_var.set(tr("Relatório #{run_id} gerado: {name}").format(run_id=run.id, name=Path(path).name))
        messagebox.showinfo(
            tr("Relatório salvo"),
            tr("O relatório do ensaio #{run_id} foi salvo com sucesso.").format(run_id=run.id),
            parent=parent,
        )
        return True

    def _print_run_report(self, run, parent: tk.Misc) -> bool:
        """Salva o relatório em PDF e o envia para a impressora do Windows."""
        try:
            descriptor, path = tempfile.mkstemp(
                prefix=f"m231pro-print-{run.id}-",
                suffix=".pdf",
            )
            os.close(descriptor)
        except OSError as error:
            messagebox.showerror(
                tr("Imprimir relatório"),
                tr("Não foi possível preparar a impressão:\n{error}").format(error=error),
                parent=parent,
            )
            return False

        try:
            generate_run_report_pdf(path, run)
            os.startfile(path, "print")
        except (AttributeError, OSError) as error:
            self._remove_temporary_report(path)
            messagebox.showerror(
                tr("Imprimir relatório"),
                tr("Não foi possível iniciar a impressão:\n{error}").format(error=error),
                parent=parent,
            )
            return False

        if parent is not None:
            parent.after(60_000, self._remove_temporary_report, path)
        self.status_var.set(tr("Relatório #{run_id} enviado para impressão.").format(run_id=run.id))
        messagebox.showinfo(
            tr("Impressão iniciada"),
            tr("O relatório do ensaio #{run_id} foi enviado para a impressora padrão.").format(run_id=run.id),
            parent=parent,
        )
        return True

    @staticmethod
    def _remove_temporary_report(path: str) -> None:
        try:
            Path(path).unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass

    def _show_run_report_preview(self, run, parent: tk.Misc) -> None:
        pages = report_preview_pages(run)
        preview = tk.Toplevel(parent)
        preview.title(tr("Prévia do relatório PDF - ensaio #{run_id}").format(run_id=run.id))
        preview.geometry("980x720")
        preview.minsize(720, 520)
        preview.transient(parent)
        apply_application_icon(preview)

        toolbar = ttk.Frame(preview, padding=(10, 8))
        toolbar.pack(fill="x")
        ttk.Label(
            toolbar,
            text=tr("Relatório #{run_id} — {name}").format(run_id=run.id, name=run.program.name),
            font=("Segoe UI", 10, "bold"),
        ).pack(side="left")

        page_index = tk.IntVar(value=0)
        page_label = tk.StringVar()
        paper = tk.Canvas(preview, background="#555b61", highlightthickness=0)
        paper.pack(fill="both", expand=True)

        navigation = ttk.Frame(preview, padding=(10, 8))
        navigation.pack(fill="x")
        previous_button = ttk.Button(navigation, text="◀ " + tr("Anterior"))
        previous_button.pack(side="left")
        ttk.Label(navigation, textvariable=page_label).pack(side="left", padx=12)
        next_button = ttk.Button(navigation, text=tr("Próxima ▶"))
        next_button.pack(side="left")
        ttk.Button(
            navigation,
            text=tr("Salvar PDF..."),
            command=lambda: self._save_run_report(run, preview),
        ).pack(side="right")
        ttk.Button(
            navigation,
            text="\N{PRINTER}",
            style="Print.TButton",
            width=3,
            command=lambda: self._print_run_report(run, preview),
        ).pack(side="right", padx=(0, 8))
        ttk.Button(
            navigation,
            text=tr("Fechar"),
            command=preview.destroy,
        ).pack(side="right", padx=(0, 8))

        def show_page(index: int) -> None:
            index = max(0, min(index, len(pages) - 1))
            page_index.set(index)
            page_label.set(f"Página {index + 1} de {len(pages)}")
            previous_button.configure(state="normal" if index else "disabled")
            next_button.configure(
                state="normal" if index < len(pages) - 1 else "disabled"
            )
            draw_report_preview_page(paper, pages[index])

        previous_button.configure(command=lambda: show_page(page_index.get() - 1))
        next_button.configure(command=lambda: show_page(page_index.get() + 1))
        paper.bind("<Configure>", lambda _event: show_page(page_index.get()))
        preview.bind("<Prior>", lambda _event: show_page(page_index.get() - 1))
        preview.bind("<Next>", lambda _event: show_page(page_index.get() + 1))
        preview.after_idle(lambda: show_page(0))

    def _show_history(self) -> None:
        window = tk.Toplevel(self)
        window.title(tr("Histórico permanente e relatórios de ensaios"))
        window.geometry("900x430")
        columns = ("id", "date", "name", "mode", "status", "samples")
        tree = ttk.Treeview(
            window, columns=columns, show="tree headings", selectmode="extended"
        )
        tree.heading("#0", text=tr("Sel."), anchor="center")
        tree.column("#0", width=46, minwidth=46, stretch=False, anchor="center")
        self._enable_run_checkboxes(tree)
        headings = {
            "id": "#",
            "date": tr("Data local"),
            "name": tr("Ensaio"),
            "mode": tr("Modo"),
            "status": tr("Estado"),
            "samples": tr("Aquisições"),
        }
        for column in columns:
            tree.heading(column, text=headings[column], anchor="center")
        tree.column("id", width=45, anchor="center")
        tree.column("date", width=175, anchor="center")
        tree.column("name", width=180, anchor="center")
        tree.column("mode", width=150, anchor="center")
        tree.column("status", width=90, anchor="center")
        tree.column("samples", width=85, anchor="center")
        first_item = None
        for run in self.repository.recent_runs():
            item = tree.insert(
                "",
                "end",
                text="☐",
                values=(
                    run["id"],
                    format_local_datetime(run["started_at"]),
                    run["program_name"],
                    self._display_run_mode(run["mode"]),
                    run["status"],
                    run["sample_count"],
                ),
            )
            if first_item is None:
                first_item = item
        tree.pack(fill="both", expand=True, padx=10, pady=(10, 6))
        if first_item is not None:
            tree.selection_set(first_item)
            tree.focus(first_item)
            self._sync_run_checkboxes(tree)

        controls = ttk.Frame(window, padding=(10, 4, 10, 10))
        controls.pack(fill="x")
        ttk.Label(
            controls,
            text=tr("Marque vários para excluir; PDF e CSV usam o ensaio em foco."),
            foreground="#555",
        ).pack(side="left")

        def selected_run():
            selection = tree.selection()
            focused = tree.focus()
            if focused and tree.exists(focused):
                item = focused
            elif selection:
                item = selection[0]
            else:
                messagebox.showinfo(
                    tr("Histórico"),
                    tr("Selecione um ensaio na lista."),
                    parent=window,
                )
                return None
            run_id = int(tree.item(item, "values")[0])
            run = self.repository.get_run(run_id)
            if run is None:
                messagebox.showerror(
                    tr("Histórico"),
                    tr("O ensaio selecionado não foi encontrado."),
                    parent=window,
                )
            return run

        def preview_report() -> None:
            run = selected_run()
            if run is None:
                return
            self._show_run_report_preview(run, window)

        def export_historical_csv() -> None:
            run = selected_run()
            if run is None:
                return
            path = filedialog.asksaveasfilename(
                parent=window,
                title=tr("Exportar aquisições do ensaio"),
                initialfile=f"ensaio-{run.id:04d}.csv",
                defaultextension=".csv",
                filetypes=[(tr("Arquivo CSV"), "*.csv")],
            )
            if not path:
                return
            try:
                write_results_csv(path, run.samples, run.program)
            except OSError as error:
                messagebox.showerror(
                    tr("Exportar CSV"),
                    tr("Não foi possível salvar o arquivo:\n{error}").format(error=error),
                    parent=window,
                )
                return
            self.status_var.set(tr("CSV do ensaio #{run_id} exportado: {name}").format(run_id=run.id, name=Path(path).name))

        ttk.Button(
            controls,
            text=tr("Visualizar relatório PDF"),
            command=preview_report,
        ).pack(side="right", padx=(6, 0))
        ttk.Button(
            controls,
            text=tr("Exportar CSV selecionado"),
            command=export_historical_csv,
        ).pack(side="right")
        ttk.Button(
            controls,
            text=tr("Excluir definitivamente"),
            style="Danger.TButton",
            command=lambda: self._delete_selected_run(
                tree, window, permanent=True
            ),
        ).pack(side="right", padx=(0, 6))
        tree.bind("<Double-1>", lambda _event: preview_report())

    def _draw_chart(self) -> None:
        canvas = self.chart
        canvas.delete("all")
        width = max(canvas.winfo_width(), 200)
        height = max(canvas.winfo_height(), 160)
        left_margin = 62
        right_margin = 62
        top_margin = 34
        bottom_margin = 52
        plot_left = left_margin
        plot_right = width - right_margin
        plot_top = top_margin
        plot_bottom = height - bottom_margin
        plot_width = max(plot_right - plot_left, 1)
        plot_height = max(plot_bottom - plot_top, 1)
        chart_samples = acquired_samples(self.samples)
        live_sample = self.__dict__.get("_live_chart_sample")
        if live_sample is not None and (
            not chart_samples
            or live_sample.time_s >= chart_samples[-1].time_s - 1e-9
        ):
            chart_samples = [*chart_samples, live_sample]
        result_program = self._result_program or self.program
        is_traction = result_program.specimen_type != "compressao"
        title = tr("Aquisições do ensaio — carga × tempo") if is_traction else tr("Aquisições do ensaio — posição × tempo")
        if canvas.master.cget("text") != title:
            canvas.master.configure(text=title)
        if not chart_samples:
            canvas.create_line(plot_left, plot_top, plot_left, plot_bottom, fill="#777")
            canvas.create_line(plot_left, plot_bottom, plot_right, plot_bottom, fill="#777")
            canvas.create_line(plot_right, plot_top, plot_right, plot_bottom, fill="#777")
            canvas.create_text(
                8,
                12,
                text=(tr("Tração ({unit})").format(unit=result_program.force_unit)
                      if is_traction else tr("Compressão (mm)")),
                anchor="nw",
                fill="#0066cc",
            )
            if not is_traction:
                canvas.create_text(width - 8, 12, text=tr("Retorno (mm)"), anchor="ne", fill="#d76500")
            canvas.create_text(
                (plot_left + plot_right) / 2,
                height - 6,
                text=tr("Tempo (s)"),
                anchor="s",
                fill="#555",
            )
            canvas.create_text(
                width / 2,
                height / 2,
                text=tr("Execute um ensaio para visualizar as aquisições"),
                fill="#888",
            )
            return
        measured_max_time = max(sample.time_s for sample in chart_samples)
        max_time = measured_max_time or 1.0
        force_unit = result_program.force_unit
        shown_positions = [
            position_for_display(
                result_program.initial_position_mm,
                sample.position_mm,
                result_program.specimen_type,
            )
            for sample in chart_samples
        ]
        metric_values = [
            force_from_kn(sample.force_kn, force_unit)
            if is_traction
            else shown_position
            for sample, shown_position in zip(chart_samples, shown_positions)
        ]
        metric_min = min(metric_values)
        metric_max = max(metric_values)
        if abs(metric_max - metric_min) < 1e-12:
            padding = max(abs(metric_max) * 0.1, 1.0)
            metric_min -= padding
            metric_max += padding
        metric_range = metric_max - metric_min

        primary_actions = {"inicio", "tracao", "manter"} if is_traction else {
            "inicio", "compressao", "manter"
        }
        return_actions = {
            "descompressao"
        } if is_traction else {
            "aguardar_descompressao", "descompressao"
        }
        compression_positions = (
            [force_from_kn(sample.force_kn, force_unit) for sample in chart_samples
             if sample.action in primary_actions]
            if is_traction
            else [
                shown_position
                for sample, shown_position in zip(chart_samples, shown_positions)
                if sample.action in primary_actions
            ]
        )
        return_positions = (
            [force_from_kn(sample.force_kn, force_unit) for sample in chart_samples
             if sample.action in return_actions]
            if is_traction
            else [
                shown_position
                for sample, shown_position in zip(chart_samples, shown_positions)
                if sample.action in return_actions
            ]
        )
        grid_positions = spaced_chart_marks(
            metric_values,
            metric_min,
            metric_max,
            plot_height,
        )
        compression_marks = spaced_chart_marks(
            compression_positions,
            metric_min,
            metric_max,
            plot_height,
        )
        return_marks = spaced_chart_marks(
            return_positions,
            metric_min,
            metric_max,
            plot_height,
        )

        def metric_y(value: float) -> float:
            return plot_bottom - (value - metric_min) / metric_range * plot_height

        for position in grid_positions:
            y = metric_y(position)
            canvas.create_line(
                plot_left,
                y,
                plot_right,
                y,
                fill="#d8dee8",
                dash=(3, 3),
            )

        for position in compression_marks:
            y = metric_y(position)
            canvas.create_line(plot_left - 4, y, plot_left, y, fill="#0066cc")
            canvas.create_text(
                plot_left - 8,
                y,
                text=format_csv_number(position),
                anchor="e",
                fill="#0059b3",
            )

        for position in return_marks:
            y = metric_y(position)
            canvas.create_line(plot_right, y, plot_right + 4, y, fill="#d76500")
            canvas.create_text(
                plot_right + 8,
                y,
                text=format_csv_number(position),
                anchor="w",
                fill="#b45100",
            )

        canvas.create_line(plot_left, plot_top, plot_left, plot_bottom, fill="#777")
        canvas.create_line(plot_left, plot_bottom, plot_right, plot_bottom, fill="#777")
        canvas.create_line(plot_right, plot_top, plot_right, plot_bottom, fill="#777")
        canvas.create_text(
            8,
            12,
            text=tr("Tração ({unit})").format(unit=force_unit) if is_traction else tr("Compressão (mm)"),
            anchor="nw",
            fill="#0066cc",
        )
        canvas.create_text(
            width - 8,
            12,
            text=tr("Retorno (mm)") if not is_traction else tr("Retorno"),
            anchor="ne",
            fill="#d76500",
        )
        canvas.create_text(
            (plot_left + plot_right) / 2,
            height - 6,
            text=tr("Tempo (s)"),
            anchor="s",
            fill="#555",
        )

        marker_points: list[tuple[float, float, str, Sample]] = []
        previous_point: tuple[float, float] | None = None
        for sample, shown_position in zip(chart_samples, shown_positions):
            x = plot_left + sample.time_s / max_time * plot_width
            metric_value = (
                force_from_kn(sample.force_kn, force_unit)
                if is_traction
                else shown_position
            )
            y = metric_y(metric_value)
            color = "#d76500" if sample.action in {
                "aguardar_descompressao",
                "descompressao",
            } else "#0066cc"
            if previous_point is not None:
                canvas.create_line(*previous_point, x, y, fill=color, width=2)
            previous_point = (x, y)
            marker_points.append((x, y, color, sample))
        for x, y, color, sample in marker_points:
            canvas.create_oval(
                x - 3,
                y - 3,
                x + 3,
                y + 3,
                fill=color,
                outline="#ffffff",
                width=1,
            )
            is_return = sample.action in {
                "aguardar_descompressao",
                "descompressao",
            }
            prefer_right = is_return
            label_x = x + 8 if prefer_right else x - 8
            label_anchor = "w" if prefer_right else "e"
            if label_x < plot_left + 4:
                label_x = x + 8
                label_anchor = "w"
            elif label_x > plot_right - 4:
                label_x = x - 8
                label_anchor = "e"
            vertical_offset = 10 if is_return else -10
            label_y = min(
                max(y + vertical_offset, plot_top + 8),
                plot_bottom - 8,
            )
            canvas.create_text(
                label_x,
                label_y,
                text=format_chart_force(sample.force_kn, result_program.force_unit),
                anchor=label_anchor,
                fill=color,
                font=("TkDefaultFont", 8),
            )
        canvas.create_text(
            width / 2,
            12,
            text=(
                tr("{count} aquisições · ").format(count=len(chart_samples))
                + tr("intervalo {interval}").format(interval=format_acquisition_interval(result_program))
            ),
            anchor="n",
            fill="#555",
        )
        canvas.create_text(
            plot_right,
            plot_bottom + 6,
            text=format_csv_number(measured_max_time),
            anchor="n",
            fill="#666",
        )

    def _export_csv(self) -> None:
        if not self.samples:
            messagebox.showinfo(tr("Exportar CSV"), tr("Execute um ensaio antes de exportar."))
            return
        if self._running:
            messagebox.showinfo(
                tr("Exportar CSV"), tr("Aguarde o término ou pare o ensaio antes de exportar.")
            )
            return
        try:
            current_program = self._collect_program()
        except (ValueError, TypeError) as error:
            messagebox.showerror(tr("Programação inválida"), str(error))
            return
        if self._result_program is None or current_program != self._result_program:
            messagebox.showwarning(
                tr("Resultado desatualizado"),
                tr("A programação foi alterada após o ensaio. Execute o ensaio novamente para gerar um CSV compatível com os valores atuais."),
            )
            return
        path = filedialog.asksaveasfilename(defaultextension=".csv", filetypes=[(tr("Arquivo CSV"), "*.csv")])
        if not path:
            return
        write_results_csv(path, self.samples, self._result_program)
        self.status_var.set(tr("Resultado exportado: {name}").format(name=Path(path).name))


class StepDialog(tk.Toplevel):
    def __init__(self, parent: tk.Misc, step: TestStep) -> None:
        super().__init__(parent)
        self.title(tr("Configurar etapa"))
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()
        self.result: TestStep | None = None
        self._label_actions = {
            tr(label): action for action, label in ACTION_LABELS.items()
        }
        self.action_var = tk.StringVar(value=tr(ACTION_LABELS[step.action]))
        self.target_var = tk.StringVar(value=f"{step.target_position_mm:g}")
        self.speed_var = tk.StringVar(value=f"{step.speed_mm_min:g}")
        self.duration_var = tk.StringVar(value=f"{step.duration_s:g}")
        self.wait_after_var = tk.StringVar(value=f"{step.wait_after_s:g}")

        frame = ttk.Frame(self, padding=14)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text=tr("Ação")).grid(row=0, column=0, sticky="w")
        action_box = ttk.Combobox(frame, textvariable=self.action_var, values=list(self._label_actions), state="readonly", width=26)
        action_box.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(0, 8))
        action_box.bind("<<ComboboxSelected>>", lambda _event: self._update_fields())
        self.target_label = ttk.Label(frame, text=tr("Posição-alvo (mm)"))
        self.target_label.grid(row=2, column=0, sticky="w")
        self.target_entry = ttk.Entry(frame, textvariable=self.target_var)
        self.target_entry.grid(row=3, column=0, sticky="ew", padx=(0, 8), pady=(0, 8))
        ttk.Label(frame, text=tr("Velocidade (mm/min)")).grid(row=2, column=1, sticky="w")
        self.speed_entry = ttk.Entry(frame, textvariable=self.speed_var)
        self.speed_entry.grid(row=3, column=1, sticky="ew", pady=(0, 8))
        self.return_note = ttk.Label(frame, text=tr("No retorno, posição inicial e velocidade da compressão são automáticas."), foreground="#555")
        self.return_note.grid(row=4, column=0, columnspan=2, sticky="w", pady=(0, 8))
        ttk.Label(frame, text=tr("Tempo de manutenção (s)")).grid(row=5, column=0, columnspan=2, sticky="w")
        self.duration_entry = ttk.Entry(frame, textvariable=self.duration_var)
        self.duration_entry.grid(row=6, column=0, columnspan=2, sticky="ew", pady=(0, 12))
        ttk.Label(frame, text=tr("Tempo de espera após a etapa (s)")).grid(
            row=7, column=0, columnspan=2, sticky="w"
        )
        self.wait_after_entry = ttk.Entry(frame, textvariable=self.wait_after_var)
        self.wait_after_entry.grid(
            row=8, column=0, columnspan=2, sticky="ew", pady=(0, 12)
        )
        buttons = ttk.Frame(frame)
        buttons.grid(row=9, column=0, columnspan=2, sticky="e")
        ttk.Button(buttons, text=tr("Cancelar"), command=self.destroy).pack(side="left", padx=4)
        ttk.Button(buttons, text=tr("Aplicar"), command=self._accept).pack(side="left")
        self.bind("<Return>", lambda _event: self._accept())
        self.bind("<Escape>", lambda _event: self.destroy())
        self._update_fields()
        self.wait_visibility()
        self.focus_set()

    def _update_fields(self) -> None:
        action = self._label_actions[self.action_var.get()]
        is_position_controlled = action == "compressao"
        self.target_label.configure(
            text=tr("Posição-alvo (mm)") if is_position_controlled else tr("Posição (calculada pela carga)")
        )
        self.target_entry.configure(state="normal" if is_position_controlled else "disabled")
        self.speed_entry.configure(state="normal" if action in ("compressao", "tracao") else "disabled")
        self.duration_entry.configure(state="normal" if action == "manter" else "disabled")
        self.return_note.configure(
            foreground="#8a3300" if action == "descompressao" else "#777"
        )

    def _accept(self) -> None:
        try:
            action = self._label_actions[self.action_var.get()]
            self.result = TestStep(
                action=action,
                target_position_mm=float(self.target_var.get().replace(",", ".")) if action == "compressao" else 0.0,
                speed_mm_min=float(self.speed_var.get().replace(",", ".")) if action in ("compressao", "tracao") else 0.0,
                duration_s=float(self.duration_var.get().replace(",", ".")) if action == "manter" else 0.0,
                wait_after_s=float(self.wait_after_var.get().replace(",", ".")),
            )
            if action == "manter" and self.result.duration_s <= 0:
                raise ValueError("Informe um tempo maior que zero.")
            if action in ("compressao", "tracao") and self.result.speed_mm_min <= 0:
                raise ValueError("Informe uma velocidade maior que zero.")
            if self.result.wait_after_s < 0:
                raise ValueError("O tempo de espera não pode ser negativo.")
        except (ValueError, KeyError) as error:
            messagebox.showerror(tr("Valor inválido"), str(error), parent=self)
            return
        self.destroy()
