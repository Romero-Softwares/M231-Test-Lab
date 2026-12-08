from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import math
from pathlib import Path
import re
import textwrap
import unicodedata

from m231pro.core.simulation import (
    Sample,
    displacement_for_display,
    force_from_kn,
    position_for_display,
)
from m231pro.core.storage import StoredRun
from m231pro.i18n import tr


PAGE_WIDTH = 595.0
PAGE_HEIGHT = 842.0
MARGIN = 36.0
ROWS_PER_PAGE = 22

ACTION_LABELS = {
    "inicio": "Início",
    "compressao": "Compressão",
    "tracao": "Tração",
    "descompressao": "Retorno",
    "manter": "Manter posição",
    "aguardar_descompressao": "Espera",
    "aguardar_etapa": "Espera após etapa",
    "limite_seguranca": "Limite de segurança",
}


@dataclass(frozen=True)
class _ReportProfile:
    title: str
    graph_title: str
    x_label: str
    use_time_axis: bool


@dataclass(frozen=True)
class ReportDrawCommand:
    """Comando vetorial compartilhado pelo PDF e pela pré-visualização."""

    kind: str
    coordinates: tuple[float, ...]
    color: tuple[float, float, float] = (0, 0, 0)
    width: float = 0.0
    text: str = ""
    size: float = 0.0
    bold: bool = False
    align: str = "left"
    preview_width: float | None = None


@dataclass(frozen=True)
class ReportPreviewPage:
    """Página vetorial pronta para ser exibida sem criar um PDF temporário."""

    width: float
    height: float
    commands: tuple[ReportDrawCommand, ...]


_REPORT_PROFILES = {
    "compressao": _ReportProfile(
        title="Compressão",
        graph_title="Curva carga × deslocamento",
        x_label="Deslocamento (mm)",
        use_time_axis=False,
    ),
    "tracao_pino": _ReportProfile(
        title="Tração de pino",
        graph_title="Curva carga × tempo",
        x_label="Tempo (s)",
        use_time_axis=True,
    ),
    "tracao_mola": _ReportProfile(
        title="Tração de mola",
        graph_title="Curva carga × tempo",
        x_label="Tempo (s)",
        use_time_axis=True,
    ),
}


def _clean_text(value: object) -> str:
    """Corrige textos antigos salvos como UTF-8 interpretado em cp1252."""
    text = str(value)
    for _ in range(2):
        try:
            repaired = text.encode("cp1252").decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            break
        if repaired == text:
            break
        text = repaired
    return text


def _display_mode(mode: object) -> str:
    """Exibe somente a disponibilidade usada no relatório."""
    normalized_mode = _clean_text(mode).casefold()
    if "local" in normalized_mode or "offline" in normalized_mode:
        return tr("Offline")
    return tr("Online")


def _display_status(status: object) -> str:
    normalized_status = _clean_text(status).casefold()
    status_labels = {
        "concluido": "Concluído",
        "concluído": "Concluído",
        "interrompido": "Interrompido",
        "em execucao": "Em execução",
        "em execução": "Em execução",
        "parado": "Parado",
    }
    return tr(status_labels.get(normalized_status, _clean_text(status)))


def _report_profile(specimen_type: str) -> _ReportProfile:
    profile = _REPORT_PROFILES.get(specimen_type)
    if profile is not None:
        return profile
    title = _clean_text(specimen_type.replace("_", " ").strip().title())
    return _ReportProfile(
        title=title or "Ensaio",
        graph_title="Curva carga × deslocamento",
        x_label="Deslocamento (mm)",
        use_time_axis=False,
    )


def format_duration_display(duration_h: float) -> str:
    """Exibe durações curtas em segundos e as demais em horas."""
    duration_h = float(duration_h)
    if 0 <= duration_h < 1:
        return f"{_number(duration_h * 3600.0)} s"
    return f"{_number(duration_h)} h"


def report_filename(run: StoredRun) -> str:
    """Gera um nome de arquivo previsível, legível e seguro."""
    readable_name = _clean_text(run.program.name).strip()
    normalized = unicodedata.normalize("NFKD", readable_name)
    normalized = normalized.encode("ascii", errors="ignore").decode("ascii")
    normalized = re.sub(r"[^0-9A-Za-z_-]+", "-", normalized)
    normalized = normalized.strip("-") or "ensaio"
    return f"relatorio-{run.id:04d}-{normalized}.pdf"


def generate_run_report_pdf(path: str | Path, run: StoredRun) -> None:
    """Gera um PDF autônomo conforme o tipo do ensaio."""
    document = _PdfDocument()
    pages = [canvas.render() for canvas in _run_report_canvases(run)]
    document.write(
        path,
        pages,
        title=tr("Relatório do ensaio #{run_id} - {name}").format(
            run_id=run.id,
            name=_clean_text(run.program.name),
        ),
        subject=tr("Relatório de ensaio M231"),
    )


def report_preview_pages(run: StoredRun) -> tuple[ReportPreviewPage, ...]:
    """Monta uma prévia fiel do relatório sem gravar arquivos no disco."""
    return tuple(
        ReportPreviewPage(PAGE_WIDTH, PAGE_HEIGHT, tuple(canvas.preview_commands))
        for canvas in _run_report_canvases(run)
    )


def _run_report_canvases(run: StoredRun) -> list["_PdfCanvas"]:
    acquired = [sample for sample in run.samples if sample.acquired]
    pages = [_summary_canvas(run, acquired)]
    if acquired:
        for start in range(0, len(acquired), ROWS_PER_PAGE):
            pages.append(
                _data_canvas(run, acquired[start : start + ROWS_PER_PAGE], start)
            )
    else:
        pages.append(_data_canvas(run, [], 0))
    return pages


def _configuration_lines(run: StoredRun, profile: _ReportProfile) -> list[str]:
    program = run.program
    unit = program.force_unit
    standard = (
        _clean_text(program.standard)
        .replace("referencia", "referência")
        .replace("configuravel", "configurável")
    )
    common = [
        f"{tr('Tipo de ensaio')}: {tr(profile.title)}",
        f"{tr('Norma/procedimento')}: {tr(standard)}",
        f"{tr('Limite de segurança')}: {_force(program.force_limit_kn, unit)}",
    ]
    if profile.use_time_axis:
        return common + [
            f"{tr('Carga-alvo')}: {_force(program.target_force_kn, unit)}",
            f"{tr('Duração')}: {format_duration_display(program.duration_h)}",
            f"{tr('Aquisição temporal')}: {tr('a cada')} {_number(program.acquisition_interval_s)} s",
            f"{tr('Rigidez equivalente')}: {_number(program.traction_stiffness_kn_mm)} kN/mm",
            f"{tr('Retorno automático')}: {tr('Sim') if program.auto_return_traction else tr('Não')}",
            f"{tr('Velocidade de tração')}: {_number(_traction_speed(program))} mm/min",
        ]
    return common + [
        f"{tr('Posição inicial')}: {_number(program.initial_position_mm)} mm",
        f"{tr('Curso permitido')}: {_number(program.position_min_mm)} a {_number(program.position_max_mm)} mm",
        f"{tr('Ciclos')}: {program.cycles}",
        f"{tr('Aquisição')}: {tr('a cada')} {_number(program.acquisition_interval_mm)} mm",
        f"{tr('Espera antes do retorno')}: {_number(program.wait_before_decompression_s)} s",
    ]


def _configuration_pairs(lines: list[str]) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for line in lines:
        label, separator, value = line.partition(":")
        if separator:
            pairs.append((label.strip(), value.strip()))
        else:
            pairs.append((line.strip(), ""))
    return pairs


def _traction_speed(program: object) -> float:
    steps = getattr(program, "steps", [])
    for step in steps:
        if getattr(step, "action", None) == "tracao":
            return float(getattr(step, "speed_mm_min", 0.0))
    return 0.0


def _summary_canvas(run: StoredRun, samples: list[Sample]) -> "_PdfCanvas":
    canvas = _PdfCanvas()
    program = run.program
    profile = _report_profile(program.specimen_type)
    unit = program.force_unit
    _header(canvas, run, f"{tr('Resumo do ensaio')} - {tr(profile.title)}")

    canvas.fill_rect(MARGIN, 650, PAGE_WIDTH - 2 * MARGIN, 100, (0.94, 0.96, 0.98))
    summary = [
        (tr("Estado"), _display_status(run.status)),
        (tr("Aquisições"), str(len(samples))),
        (tr("Duração"), _number(max((item.time_s for item in samples), default=0.0)) + " s"),
        (tr("Início do teste"), _format_date(run.started_at)),
        (tr("Fim do teste"), _format_date(_run_ended_at(run, samples))),
        (tr("Carga máxima"), _force(max((abs(item.force_kn) for item in samples), default=0.0), unit)),
        (tr("Desloc. máximo"), _number(max((abs(item.displacement_mm) for item in samples), default=0.0)) + " mm"),
    ]
    column_count = 4
    column_width = (PAGE_WIDTH - 2 * MARGIN) / column_count
    for index, (label, value) in enumerate(summary):
        row = index // column_count
        column = index % column_count
        x = MARGIN + column * column_width + 8
        label_y = 731 - row * 43
        value_y = 709 - row * 43
        canvas.text(x, label_y, label, 7.5, color=(0.35, 0.39, 0.43))
        canvas.text(
            x,
            value_y,
            _fit_text(value, column_width - 16, 9),
            9,
            bold=True,
            color=(0.08, 0.18, 0.28),
        )

    canvas.text(MARGIN, 626, tr("Configuração do ensaio"), 11, bold=True, color=(0.08, 0.31, 0.50))
    configuration = _configuration_pairs(_configuration_lines(run, profile))
    if len(configuration) % 2:
        configuration.append(("", ""))
    table_top = 610.0
    row_height = 22.0
    table_width = PAGE_WIDTH - 2 * MARGIN
    pair_width = table_width / 2
    label_width = 112.0
    value_width = pair_width - label_width
    row_count = (len(configuration) + 1) // 2
    table_height = (row_count + 1) * row_height

    canvas.fill_rect(MARGIN, table_top - row_height, table_width, row_height, (0.08, 0.31, 0.50))
    for row_index in range(row_count):
        if row_index % 2:
            row_y = table_top - (row_index + 1) * row_height
            canvas.fill_rect(MARGIN, row_y - row_height, table_width, row_height, (0.96, 0.97, 0.98))
    canvas.stroke_rect(
        MARGIN,
        table_top - table_height,
        table_width,
        table_height,
        color=(0.65, 0.69, 0.72),
        width=0.6,
    )
    canvas.line(
        MARGIN + pair_width,
        table_top,
        MARGIN + pair_width,
        table_top - table_height,
        color=(0.65, 0.69, 0.72),
        width=0.6,
    )
    for pair_index in range(2):
        pair_x = MARGIN + pair_index * pair_width
        canvas.line(
            pair_x + label_width,
            table_top,
            pair_x + label_width,
            table_top - table_height,
            color=(0.65, 0.69, 0.72),
            width=0.6,
        )
        canvas.text(
            pair_x + 5,
            table_top - 17,
            tr("Parâmetro"),
            7.0,
            bold=True,
            color=(1, 1, 1),
            preview_width=label_width - 10,
        )
        canvas.text(
            pair_x + label_width + 5,
            table_top - 17,
            tr("Valor"),
            7.0,
            bold=True,
            color=(1, 1, 1),
            preview_width=value_width - 10,
        )

    for row_index in range(row_count):
        row_y = table_top - (row_index + 1) * row_height
        canvas.line(
            MARGIN,
            row_y,
            MARGIN + table_width,
            row_y,
            color=(0.65, 0.69, 0.72),
            width=0.6,
        )
        for pair_index in range(2):
            label, value = configuration[row_index * 2 + pair_index]
            pair_x = MARGIN + pair_index * pair_width
            canvas.text(
                pair_x + 5,
                row_y - 17,
                _fit_text(label, label_width - 10, 7.2),
                7.2,
                color=(0.16, 0.18, 0.20),
                preview_width=label_width - 10,
            )
            canvas.text(
                pair_x + label_width + 5,
                row_y - 17,
                _fit_text(value, value_width - 10, 7.2),
                7.2,
                bold=True,
                color=(0.08, 0.18, 0.28),
                preview_width=value_width - 10,
            )

    canvas.text(
        MARGIN,
        458,
        _fit_text(
            f"{tr(profile.graph_title)} ({unit} × {'s' if profile.use_time_axis else 'mm'})",
            PAGE_WIDTH - 2 * MARGIN,
            11,
        ),
        11,
        bold=True,
        color=(0.08, 0.31, 0.50),
    )
    _draw_graph(
        canvas,
        samples,
        unit,
        MARGIN + 42,
        100,
        PAGE_WIDTH - 2 * MARGIN - 56,
        320,
        use_time_axis=profile.use_time_axis,
        x_label=tr(profile.x_label),
        specimen_type=program.specimen_type,
        initial_position_mm=program.initial_position_mm,
    )
    _footer(canvas, 1, 1 + max(1, math.ceil(len(samples) / ROWS_PER_PAGE)))
    return canvas


def _data_canvas(
    run: StoredRun,
    samples: list[Sample],
    offset: int,
) -> "_PdfCanvas":
    canvas = _PdfCanvas()
    unit = run.program.force_unit
    profile = _report_profile(run.program.specimen_type)
    acquired_count = len([sample for sample in run.samples if sample.acquired])
    total_pages = 1 + max(1, math.ceil(acquired_count / ROWS_PER_PAGE))
    page_number = 2 + offset // ROWS_PER_PAGE
    _header(canvas, run, f"{tr('Tabela de aquisições')} - {tr(profile.title)}")
    columns = [
        ("#", 24),
        (tr("Tempo (s)"), 58),
        (tr("Carga ({unit})").format(unit=unit), 66),
        (tr("Posição (mm)"), 72),
        (tr("Desloc. (mm)"), 76),
        (tr("Ciclo"), 38),
        (tr("Etapa"), 38),
        (tr("Ação"), 151),
    ]
    table_width = sum(width for _, width in columns)
    top = 710.0
    header_height = 23.0
    row_height = 21.0
    row_count = max(1, len(samples))
    table_bottom = top - header_height - row_count * row_height
    canvas.fill_rect(MARGIN, top, table_width, header_height, (0.08, 0.31, 0.50))
    for row_index in range(len(samples)):
        y = top - header_height - (row_index + 1) * row_height
        if row_index % 2:
            canvas.fill_rect(MARGIN, y, table_width, row_height, (0.96, 0.97, 0.98))

    # Grade completa, com divisórias em todas as colunas e linhas, como uma
    # planilha, para facilitar a leitura e a conferência das aquisições.
    canvas.stroke_rect(
        MARGIN,
        table_bottom,
        table_width,
        top - table_bottom,
        color=(0.65, 0.69, 0.72),
        width=0.6,
    )
    canvas.line(
        MARGIN,
        top - header_height,
        MARGIN + table_width,
        top - header_height,
        color=(0.65, 0.69, 0.72),
        width=0.6,
    )
    x = MARGIN
    for _, width in columns[:-1]:
        x += width
        canvas.line(
            x,
            table_bottom,
            x,
            top,
            color=(0.65, 0.69, 0.72),
            width=0.6,
        )
    for row_index in range(row_count):
        y = top - header_height - (row_index + 1) * row_height
        canvas.line(
            MARGIN,
            y,
            MARGIN + table_width,
            y,
            color=(0.65, 0.69, 0.72),
            width=0.6,
        )

    x = MARGIN
    for label, width in columns:
        canvas.text(
            x + width / 2,
            top + 8,
            _fit_text(label, width - 8, 6.8),
            6.8,
            bold=True,
            align="center",
            color=(1, 1, 1),
            preview_width=width - 8,
        )
        x += width

    if not samples:
        canvas.text(
            MARGIN + table_width / 2,
            table_bottom + row_height / 2,
            tr("Nenhuma aquisição registrada."),
            9,
            align="center",
        )
    for row_index, sample in enumerate(samples):
        y = top - header_height - (row_index + 1) * row_height
        values = [
            str(offset + row_index + 1),
            _number(sample.time_s),
            _number(force_from_kn(sample.force_kn, unit)),
            _number(
                position_for_display(
                    run.program.initial_position_mm,
                    sample.position_mm,
                    run.program.specimen_type,
                )
            ),
            _number(
                displacement_for_display(
                    run.program.initial_position_mm,
                    sample.position_mm,
                    sample.action,
                    run.program.specimen_type,
                )
            ),
            str(sample.cycle),
            str(sample.step),
            tr(ACTION_LABELS.get(sample.action, _clean_text(sample.action))),
        ]
        x = MARGIN
        for value, (_, width) in zip(values, columns):
            canvas.text(
                x + width / 2,
                y + 7,
                _fit_text(value, width - 8, 6.8),
                6.8,
                align="center",
                preview_width=width - 8,
            )
            x += width
    _footer(canvas, page_number, total_pages)
    return canvas


def _header(canvas: "_PdfCanvas", run: StoredRun, section: str) -> None:
    canvas.text(MARGIN, 805, "M231 TEST LAB", 18, bold=True, color=(0.04, 0.25, 0.42))
    canvas.text(MARGIN, 788, section, 9, color=(0.35, 0.39, 0.43))
    canvas.text(PAGE_WIDTH - MARGIN, 805, f"{tr('RELATÓRIO')} #{run.id}", 11, bold=True, align="right", color=(0.04, 0.25, 0.42))
    canvas.text(PAGE_WIDTH - MARGIN, 788, _format_date(run.started_at), 8, align="right", color=(0.35, 0.39, 0.43))
    canvas.line(MARGIN, 779, PAGE_WIDTH - MARGIN, 779, color=(0.08, 0.31, 0.50), width=1.2)
    canvas.text(
        MARGIN,
        752,
        _fit_text(run.program.name, PAGE_WIDTH - 2 * MARGIN, 10.5),
        10.5,
        bold=True,
    )


def _footer(canvas: "_PdfCanvas", page: int, total: int) -> None:
    canvas.line(MARGIN, 31, PAGE_WIDTH - MARGIN, 31, color=(0.75, 0.77, 0.79), width=0.5)
    canvas.text(MARGIN, 18, tr("Gerado pelo M231 Test Lab"), 7, color=(0.45, 0.47, 0.49))
    canvas.text(
        PAGE_WIDTH - MARGIN,
        18,
        tr("Página {page} de {total}").format(page=page, total=total),
        7,
        align="right",
        color=(0.45, 0.47, 0.49),
    )


def _draw_graph(
    canvas: "_PdfCanvas",
    samples: list[Sample],
    unit: str,
    x: float,
    y: float,
    width: float,
    height: float,
    *,
    use_time_axis: bool = False,
    x_label: str | None = None,
    specimen_type: str = "compressao",
    initial_position_mm: float = 0.0,
) -> None:
    canvas.stroke_rect(x, y, width, height, color=(0.55, 0.58, 0.60), width=0.7)
    if not samples:
        canvas.text(x + width / 2, y + height / 2, tr("Sem aquisições"), 9, align="center", color=(0.45, 0.47, 0.49))
        return
    values_x = (
        [sample.time_s for sample in samples]
        if use_time_axis
        else [
            displacement_for_display(
                initial_position_mm,
                sample.position_mm,
                sample.action,
                specimen_type,
            )
            for sample in samples
        ]
    )
    values_y = [force_from_kn(sample.force_kn, unit) for sample in samples]
    min_x, max_x = min(values_x), max(values_x)
    min_y, max_y = min(values_y), max(values_y)
    if abs(max_x - min_x) < 1e-12:
        min_x -= 0.5
        max_x += 0.5
    if abs(max_y - min_y) < 1e-12:
        padding = max(abs(max_y) * 0.1, 1.0)
        min_y -= padding
        max_y += padding
    else:
        padding = (max_y - min_y) * 0.08
        min_y -= padding
        max_y += padding

    for index in range(6):
        fraction = index / 5
        grid_x = x + fraction * width
        grid_y = y + fraction * height
        canvas.line(grid_x, y, grid_x, y + height, color=(0.88, 0.89, 0.90), width=0.35)
        canvas.line(x, grid_y, x + width, grid_y, color=(0.88, 0.89, 0.90), width=0.35)
        canvas.text(grid_x, y - 13, _number(min_x + fraction * (max_x - min_x)), 6.5, align="center", color=(0.35, 0.37, 0.39))
        canvas.text(x - 6, grid_y - 2, _number(min_y + fraction * (max_y - min_y)), 6.5, align="right", color=(0.35, 0.37, 0.39))

    points = [
        (
            x + (value_x - min_x) / (max_x - min_x) * width,
            y + (force_from_kn(sample.force_kn, unit) - min_y) / (max_y - min_y) * height,
        )
        for sample, value_x in zip(samples, values_x)
    ]
    canvas.polyline(points, color=(0.02, 0.42, 0.72), width=1.3)
    canvas.text(x + width / 2, y - 29, x_label or tr("Tempo (s)" if use_time_axis else "Deslocamento (mm)"), 7.5, align="center")
    canvas.text(x, y + height + 7, tr("Carga ({unit})").format(unit=unit), 7.5)


def _run_ended_at(run: StoredRun, samples: list[Sample]) -> str:
    """Retorna o fim persistido ou estima-o para históricos antigos."""
    ended_at = str(getattr(run, "ended_at", "") or "")
    if ended_at:
        return ended_at
    started_at = str(getattr(run, "started_at", "") or "")
    try:
        started = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
        if started.tzinfo is None:
            started = started.replace(tzinfo=timezone.utc)
        elapsed_s = max((float(item.time_s) for item in samples), default=0.0)
        return (started + timedelta(seconds=elapsed_s)).isoformat()
    except ValueError:
        return started_at


def _format_date(value: str) -> str:
    try:
        date = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        return date.astimezone().strftime("%d/%m/%Y %H:%M:%S")
    except ValueError:
        return _clean_text(value)


def _number(value: float) -> str:
    rounded = round(float(value), 4)
    if abs(rounded) < 1e-12:
        rounded = 0.0
    return f"{rounded:.4f}".rstrip("0").rstrip(".").replace(".", ",")


def _force(value_kn: float, unit: str) -> str:
    return f"{_number(force_from_kn(value_kn, unit))} {unit}"


def _clip(value: object, length: int) -> str:
    text = _clean_text(value)
    return text if len(text) <= length else text[: max(1, length - 1)] + "…"


def _fit_text(value: object, width: float, size: float) -> str:
    """Limita um texto à largura disponível sem invadir o próximo campo."""
    max_chars = max(1, int(float(width) / (float(size) * 0.56)))
    return _clip(value, max_chars)


def _wrap_text(value: object, max_chars: int, *, max_lines: int) -> list[str]:
    """Quebra textos longos e corta somente o excesso final."""
    text = _clean_text(value).strip()
    if not text:
        return [""]
    lines = textwrap.wrap(
        text,
        width=max(1, int(max_chars)),
        break_long_words=True,
        break_on_hyphens=False,
    )
    if len(lines) <= max_lines:
        return lines
    visible = lines[: max(1, max_lines - 1)]
    visible.append(_clip(lines[max_lines - 1], max_chars))
    return visible


class _PdfCanvas:
    def __init__(self) -> None:
        self.commands: list[str] = []
        self.preview_commands: list[ReportDrawCommand] = []

    def text(
        self,
        x: float,
        y: float,
        value: object,
        size: float,
        *,
        bold: bool = False,
        align: str = "left",
        color: tuple[float, float, float] = (0, 0, 0),
        preview_width: float | None = None,
    ) -> None:
        text = _clean_text(value)
        self.preview_commands.append(
            ReportDrawCommand(
                "text",
                (x, y),
                color=color,
                text=text,
                size=size,
                bold=bold,
                align=align,
                preview_width=preview_width,
            )
        )
        approximate_width = len(text) * size * 0.49
        if align == "right":
            x -= approximate_width
        elif align == "center":
            x -= approximate_width / 2
        encoded = text.encode("cp1252", errors="replace").hex().upper()
        font = "F2" if bold else "F1"
        self.commands.append(
            f"BT /{font} {size:.2f} Tf {color[0]:.3f} {color[1]:.3f} {color[2]:.3f} rg "
            f"1 0 0 1 {x:.2f} {y:.2f} Tm <{encoded}> Tj ET"
        )

    def line(self, x1: float, y1: float, x2: float, y2: float, *, color: tuple[float, float, float], width: float) -> None:
        self.preview_commands.append(
            ReportDrawCommand("line", (x1, y1, x2, y2), color=color, width=width)
        )
        self.commands.append(
            f"{color[0]:.3f} {color[1]:.3f} {color[2]:.3f} RG {width:.2f} w "
            f"{x1:.2f} {y1:.2f} m {x2:.2f} {y2:.2f} l S"
        )

    def polyline(self, points: list[tuple[float, float]], *, color: tuple[float, float, float], width: float) -> None:
        if not points:
            return
        self.preview_commands.append(
            ReportDrawCommand(
                "polyline",
                tuple(value for point in points for value in point),
                color=color,
                width=width,
            )
        )
        path = [f"{points[0][0]:.2f} {points[0][1]:.2f} m"]
        path.extend(f"{x:.2f} {y:.2f} l" for x, y in points[1:])
        self.commands.append(
            f"{color[0]:.3f} {color[1]:.3f} {color[2]:.3f} RG {width:.2f} w "
            + " ".join(path)
            + " S"
        )

    def fill_rect(self, x: float, y: float, width: float, height: float, color: tuple[float, float, float]) -> None:
        self.preview_commands.append(
            ReportDrawCommand(
                "fill_rect", (x, y, width, height), color=color
            )
        )
        self.commands.append(
            f"{color[0]:.3f} {color[1]:.3f} {color[2]:.3f} rg "
            f"{x:.2f} {y:.2f} {width:.2f} {height:.2f} re f"
        )

    def stroke_rect(self, x: float, y: float, rect_width: float, rect_height: float, *, color: tuple[float, float, float], width: float) -> None:
        self.preview_commands.append(
            ReportDrawCommand(
                "stroke_rect",
                (x, y, rect_width, rect_height),
                color=color,
                width=width,
            )
        )
        self.commands.append(
            f"{color[0]:.3f} {color[1]:.3f} {color[2]:.3f} RG {width:.2f} w "
            f"{x:.2f} {y:.2f} {rect_width:.2f} {rect_height:.2f} re S"
        )

    def render(self) -> bytes:
        return ("\n".join(self.commands) + "\n").encode("ascii")


class _PdfDocument:
    def __init__(self) -> None:
        self.objects: list[bytes | None] = [None]

    def _reserve(self) -> int:
        self.objects.append(None)
        return len(self.objects) - 1

    def _add(self, value: bytes) -> int:
        self.objects.append(value)
        return len(self.objects) - 1

    def write(self, path: str | Path, pages: list[bytes], title: str, subject: str) -> None:
        font_regular = self._add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
        font_bold = self._add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>")
        pages_id = self._reserve()
        page_ids: list[int] = []
        for page in pages:
            content_id = self._add(
                f"<< /Length {len(page)} >>\nstream\n".encode("ascii") + page + b"endstream"
            )
            page_id = self._add(
                (
                    f"<< /Type /Page /Parent {pages_id} 0 R /MediaBox [0 0 {PAGE_WIDTH:.0f} {PAGE_HEIGHT:.0f}] "
                    f"/Resources << /Font << /F1 {font_regular} 0 R /F2 {font_bold} 0 R >> >> "
                    f"/Contents {content_id} 0 R >>"
                ).encode("ascii")
            )
            page_ids.append(page_id)
        kids = " ".join(f"{page_id} 0 R" for page_id in page_ids)
        self.objects[pages_id] = f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>".encode("ascii")
        catalog_id = self._add(f"<< /Type /Catalog /Pages {pages_id} 0 R >>".encode("ascii"))
        info_id = self._add(
            f"<< /Title <{_pdf_hex(title)}> /Subject <{_pdf_hex(subject)}> /Creator <{_pdf_hex('M231 Test Lab')}> >>".encode("ascii")
        )

        output = bytearray(b"%PDF-1.4\n%\xE2\xE3\xCF\xD3\n")
        offsets = [0]
        for object_id, value in enumerate(self.objects[1:], start=1):
            if value is None:
                raise RuntimeError(f"Objeto PDF {object_id} não foi definido.")
            offsets.append(len(output))
            output.extend(f"{object_id} 0 obj\n".encode("ascii"))
            output.extend(value)
            output.extend(b"\nendobj\n")
        xref = len(output)
        output.extend(f"xref\n0 {len(self.objects)}\n".encode("ascii"))
        output.extend(b"0000000000 65535 f \n")
        for offset in offsets[1:]:
            output.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
        output.extend(
            (
                f"trailer\n<< /Size {len(self.objects)} /Root {catalog_id} 0 R /Info {info_id} 0 R >>\n"
                f"startxref\n{xref}\n%%EOF\n"
            ).encode("ascii")
        )
        Path(path).write_bytes(output)


def _pdf_hex(value: str) -> str:
    return _clean_text(value).encode("cp1252", errors="replace").hex().upper()
