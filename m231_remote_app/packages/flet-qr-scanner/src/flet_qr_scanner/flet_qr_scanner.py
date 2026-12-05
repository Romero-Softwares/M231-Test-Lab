import flet as ft

@ft.control("FletQrScanner")
class FletQrScanner(ft.LayoutControl):
    """Controle de câmera nativa para leitura de QR Code."""

    active: bool = True
    torch_enabled: bool = False
    on_scan: ft.ControlEventHandler["FletQrScanner"] | None = None
    on_error: ft.ControlEventHandler["FletQrScanner"] | None = None
