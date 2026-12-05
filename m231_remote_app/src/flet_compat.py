"""Pequenos aliases para manter compatibilidade com Flet 1.x."""

from __future__ import annotations

from types import SimpleNamespace

import flet as ft


def install_legacy_aliases() -> None:
    if not hasattr(ft.Page, "open") and hasattr(ft.Page, "show_dialog"):
        def open_legacy(self, control):
            self.show_dialog(control)

        ft.Page.open = open_legacy
    if not hasattr(ft.Page, "close") and hasattr(ft.Page, "pop_dialog"):
        def close_legacy(self, control=None):
            self.pop_dialog()

        ft.Page.close = close_legacy

    # Flet 1.x expõe ``ft.alignment`` como módulo, mas os atalhos antigos
    # (por exemplo ``ft.alignment.center``) não existem mais nele.
    alignment = getattr(ft, "alignment", None)
    if alignment is None or not hasattr(alignment, "center"):
        ft.alignment = SimpleNamespace(center=ft.Alignment.CENTER)
    border = getattr(ft, "border", None)
    if border is None or not hasattr(border, "all"):
        ft.border = SimpleNamespace(all=ft.Border.all)


install_legacy_aliases()
