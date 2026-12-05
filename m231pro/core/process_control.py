"""Controle seguro das instancias visuais do M231Pro no Windows."""

from __future__ import annotations

from dataclasses import dataclass
import ctypes
import os
import subprocess
from typing import Any


WINDOW_TITLE_PREFIX = "M231 Test Lab"


@dataclass(frozen=True)
class ProcessWindow:
    """Processo associado a uma janela visivel do M231Pro."""

    pid: int
    title: str


def _window_text(user32: Any, hwnd: int) -> str:
    length = user32.GetWindowTextLengthW(hwnd)
    if length <= 0:
        return ""
    buffer = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buffer, length + 1)
    return buffer.value


def find_m231pro_windows(
    title_prefix: str = WINDOW_TITLE_PREFIX,
) -> list[ProcessWindow]:
    """Localiza somente processos que possuem a janela principal do produto."""

    if os.name != "nt":
        return []

    user32 = ctypes.windll.user32
    windows: list[ProcessWindow] = []
    seen_pids: set[int] = set()
    enum_windows_proc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    @enum_windows_proc
    def callback(hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        title = _window_text(user32, hwnd)
        if not title.startswith(title_prefix):
            return True
        process_id = ctypes.c_ulong()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(process_id))
        pid = int(process_id.value)
        if pid and pid not in seen_pids:
            seen_pids.add(pid)
            windows.append(ProcessWindow(pid=pid, title=title))
        return True

    user32.EnumWindows(callback, 0)
    return windows


def terminate_processes(
    process_ids: list[int] | tuple[int, ...] | set[int],
    *,
    exclude_pid: int | None = None,
) -> list[int]:
    """Encerra os PIDs informados e retorna os que receberam sinal de parada.

    O PID e passado como argumento separado ao ``taskkill``; nenhum texto de
    janela ou caminho e interpolado em shell. O processo atual fica de fora por
    padrao quando o chamador informa ``exclude_pid``.
    """

    terminated: list[int] = []
    for raw_pid in sorted(set(process_ids)):
        try:
            pid = int(raw_pid)
        except (TypeError, ValueError):
            continue
        if pid <= 0 or pid == exclude_pid:
            continue
        try:
            result = subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                timeout=8,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if result.returncode == 0:
            terminated.append(pid)
    return terminated


def terminate_other_m231pro_processes(
    *,
    title_prefix: str = WINDOW_TITLE_PREFIX,
    current_pid: int | None = None,
) -> list[int]:
    """Encerra instancias antigas identificadas pela janela do M231Pro."""

    own_pid = os.getpid() if current_pid is None else current_pid
    windows = find_m231pro_windows(title_prefix)
    return terminate_processes([window.pid for window in windows], exclude_pid=own_pid)
