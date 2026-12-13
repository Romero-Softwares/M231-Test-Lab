import os
import signal
import threading
import ctypes
from ctypes import wintypes

from m231pro.ui.app import TestProLabApp
from m231pro.hardware.m231 import start_application_protocol_trace


PARENT_PROCESS_POLL_SECONDS = 0.25
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_SYNCHRONIZE = 0x00100000
_WAIT_TIMEOUT = 0x00000102
_ERROR_ACCESS_DENIED = 5
_ERROR_INVALID_PARAMETER = 87


def _windows_parent_process_alive(parent_pid: int) -> bool:
    """Consulta o estado do launcher sem usar ``os.kill(..., 0)``.

    No Windows, ``os.kill(pid, 0)`` pode retornar erro de parâmetro mesmo para
    um processo existente. Isso fazia o monitor encerrar a aplicação logo
    após a inicialização.
    """
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    access = _PROCESS_QUERY_LIMITED_INFORMATION | _SYNCHRONIZE
    handle = kernel32.OpenProcess(access, False, parent_pid)
    if not handle:
        error = ctypes.get_last_error()
        if error == _ERROR_INVALID_PARAMETER:
            return False
        if error == _ERROR_ACCESS_DENIED:
            return True
        # Falhas de consulta desconhecidas não devem derrubar o aplicativo.
        return True
    try:
        state = kernel32.WaitForSingleObject(handle, 0)
        if state == _WAIT_TIMEOUT:
            return True
        if state == 0:
            return False
        # WAIT_FAILED ou outro retorno inesperado: preserve a execução.
        return True
    finally:
        kernel32.CloseHandle(handle)


def _parent_process_alive(parent_pid: int) -> bool:
    """Retorna se o launcher que iniciou a aplicação ainda existe."""
    if os.name != "nt" or parent_pid <= 1:
        return True
    try:
        return _windows_parent_process_alive(parent_pid)
    except (AttributeError, OSError):
        # Mantém uma alternativa testável em ambientes sem kernel32.
        pass
    try:
        os.kill(parent_pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # Falta de permissão para consultar o PID não significa que ele morreu.
        return True
    except OSError:
        return False
    return True


def main() -> None:
    # Abra o arquivo antes de construir a interface para que a sessão inteira
    # fique documentada, inclusive falhas ocorridas durante a inicialização.
    protocol_trace = start_application_protocol_trace()
    app = None
    parent_pid = os.getppid()
    monitor_stop = threading.Event()
    shutdown_requested = threading.Event()

    def request_shutdown(_signum=None, _frame=None) -> None:
        shutdown_requested.set()

    def poll_shutdown_request() -> None:
        """Executa o encerramento na thread proprietária do Tk."""
        if app is None:
            return
        if shutdown_requested.is_set():
            app._close_app()
            return
        if not monitor_stop.is_set():
            app.after(int(PARENT_PROCESS_POLL_SECONDS * 1000), poll_shutdown_request)

    previous_handlers = {}
    for signum in (signal.SIGINT, signal.SIGTERM):
        try:
            previous_handlers[signum] = signal.getsignal(signum)
            signal.signal(signum, request_shutdown)
        except (AttributeError, OSError, ValueError):
            pass

    def monitor_parent_process() -> None:
        while not monitor_stop.wait(PARENT_PROCESS_POLL_SECONDS):
            if not _parent_process_alive(parent_pid):
                request_shutdown()
                return

    try:
        app = TestProLabApp()
        app.after(int(PARENT_PROCESS_POLL_SECONDS * 1000), poll_shutdown_request)
        threading.Thread(
            target=monitor_parent_process,
            name="m231-parent-process-monitor",
            daemon=True,
        ).start()
        app.mainloop()
    finally:
        monitor_stop.set()
        for signum, handler in previous_handlers.items():
            try:
                signal.signal(signum, handler)
            except (AttributeError, OSError, ValueError):
                pass
        protocol_trace.close()


if __name__ == "__main__":
    main()
