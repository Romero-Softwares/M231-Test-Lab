from m231pro.ui.app import TestProLabApp
from m231pro.hardware.m231 import start_application_protocol_trace


def main() -> None:
    # Abra o arquivo antes de construir a interface para que a sessão inteira
    # fique documentada, inclusive falhas ocorridas durante a inicialização.
    protocol_trace = start_application_protocol_trace()
    try:
        app = TestProLabApp()
        app.mainloop()
    finally:
        protocol_trace.close()


if __name__ == "__main__":
    main()
