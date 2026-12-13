"""Launcher seguro para capturar a comunicação do AnyTest via proxy D2XX."""

from __future__ import annotations

import argparse
import ctypes
from dataclasses import dataclass
from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from typing import Iterable


PROXY_NAME = "FTD2XX.DLL"
REAL_DLL_NAME = "FTD2XX_real.dll"


@dataclass(frozen=True)
class Session:
    source_exe: Path
    session_dir: Path
    staged_exe: Path
    staged_log: Path
    output_log: Path
    runtime_dir: Path


def application_root() -> Path:
    if getattr(sys, "frozen", False):
        bundled_root = getattr(sys, "_MEIPASS", None)
        if bundled_root:
            return Path(bundled_root)
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def timestamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def _find_case_insensitive(directory: Path, name: str) -> Path | None:
    if not directory.is_dir():
        return None
    wanted = name.casefold()
    for item in directory.iterdir():
        if item.name.casefold() == wanted:
            return item
    return None


def _proxy_path(root: Path, architecture: str) -> Path:
    candidates = (
        root / architecture / PROXY_NAME,
        root / PROXY_NAME,
        root / "proxy" / architecture / PROXY_NAME,
        root / "proxy" / PROXY_NAME,
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(f"Proxy {PROXY_NAME} não encontrada em {root / 'proxy'}.")


def _real_dll_path(
    source_dir: Path,
    root: Path,
    architecture: str,
    explicit_path: str | Path | None = None,
    *,
    prefer_system: bool = False,
) -> Path:
    """Resolve a D2XX real sem exigir que ela esteja na instalação do AnyTest."""
    if explicit_path is not None:
        candidate = Path(explicit_path).expanduser().resolve()
        if candidate.is_file():
            return candidate
        raise FileNotFoundError(f"DLL D2XX informada não encontrada: {candidate}")

    names = ("ftd2xx.dll", "FTD2XX.DLL") if architecture == "x86" else ("ftd2xx64.dll",)
    candidates: list[Path] = []
    if prefer_system:
        system_root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
        system_dirs = (
            (system_root / "SysWOW64", system_root / "System32")
            if architecture == "x86"
            else (system_root / "System32",)
        )
        for base in system_dirs:
            for name in names:
                local = _find_case_insensitive(base, name)
                if local is not None:
                    candidates.append(local)
        if candidates:
            return candidates[0].resolve()
    for name in names:
        local = _find_case_insensitive(source_dir, name)
        if local is not None:
            candidates.append(local)
    for base in (root, root / "driver", root.parent / "driver"):
        for name in names:
            local = _find_case_insensitive(base, name)
            if local is not None:
                candidates.append(local)
    if candidates:
        return candidates[0].resolve()
    searched = ", ".join(str(path) for path in (source_dir, root / "driver", root.parent / "driver"))
    raise FileNotFoundError(
        f"DLL D2XX real não encontrada. Procurados: {searched}. "
        "Use --real-dll para informar uma DLL compatível."
    )


def prepare_original_capture(
    source_exe: str | Path,
    session_root: str | Path,
    output_root: str | Path,
    proxy_root: str | Path,
    *,
    architecture: str = "x86",
    real_dll: str | Path | None = None,
) -> Session:
    """Prepare capture files without copying or changing the AnyTest install."""
    source = Path(source_exe).expanduser().resolve()
    if not source.is_file() or source.suffix.casefold() != ".exe":
        raise FileNotFoundError(f"AnyTest executable not found: {source}")

    proxy_root_path = Path(proxy_root).expanduser().resolve()
    resolved_real_dll = _real_dll_path(
        source.parent,
        proxy_root_path,
        architecture,
        real_dll,
        prefer_system=True,
    )
    root = Path(session_root).expanduser().resolve()
    output = Path(output_root).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    output.mkdir(parents=True, exist_ok=True)
    session_dir = root / timestamp()
    if session_dir.exists():
        raise FileExistsError(f"Capture session already exists: {session_dir}")

    runtime_dir = session_dir / "runtime"
    runtime_dir.mkdir(parents=True)
    shutil.copy2(_proxy_path(proxy_root_path, architecture), runtime_dir / PROXY_NAME)
    shutil.copy2(resolved_real_dll, runtime_dir / REAL_DLL_NAME)

    staged_log = session_dir / "anytest-capture.jsonl"
    output_log = output / f"{session_dir.name}.jsonl"
    manifest = {
        "mode": "original",
        "source_exe": str(source),
        "working_dir": str(source.parent),
        "session_dir": str(session_dir),
        "runtime_dir": str(runtime_dir),
        "real_dll": str(runtime_dir / REAL_DLL_NAME),
        "real_dll_source": str(resolved_real_dll),
        "proxy_dll": str(runtime_dir / PROXY_NAME),
        "staged_log": str(staged_log),
        "output_log": str(output_log),
        "created_at": datetime.now().isoformat(timespec="seconds"),
    }
    (session_dir / "capture-session.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return Session(source, session_dir, source, staged_log, output_log, runtime_dir)


def run_direct(source_exe: str | Path, extra_args: Iterable[str] = ()) -> int:
    """Abre o TESTPro original sem copia, proxy ou DLL adicionada ao programa."""
    source = Path(source_exe).expanduser().resolve()
    if not source.is_file() or source.suffix.casefold() != ".exe":
        raise FileNotFoundError(f"Executavel AnyTest nao encontrado: {source}")
    command = [str(source), *extra_args]
    creation_flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    process = subprocess.Popen(command, cwd=source.parent, creationflags=creation_flags)
    return process.wait()


def run_emulator(
    source_exe: str | Path,
    virtual_dll: str | Path,
    *,
    architecture: str = "x86",
    extra_args: Iterable[str] = (),
) -> int:
    """Run the original TESTPro with a temporary virtual D2XX beside it."""
    if os.name != "nt":
        raise OSError("O modo emulador do TESTPro requer Windows.")

    source = Path(source_exe).expanduser().resolve()
    virtual = Path(virtual_dll).expanduser().resolve()
    if not source.is_file() or source.suffix.casefold() != ".exe":
        raise FileNotFoundError(f"Executavel AnyTest nao encontrado: {source}")
    if not virtual.is_file():
        raise FileNotFoundError(f"DLL D2XX virtual nao encontrada: {virtual}")
    if _find_case_insensitive(source.parent, PROXY_NAME) is not None:
        raise RuntimeError(
            f"Remova a DLL D2XX da pasta do TESTPro para usar o runtime externo: {source.parent}"
        )

    # O Windows procura primeiro no diretório do executável. SetDllDirectoryW
    # afeta apenas este launcher e não é herdado pelo TESTPro filho; colocar a
    # DLL no PATH/runtime externo pode deixar a D2XX física vencer a busca.
    # O TESTPro não tem uma D2XX local, então fornecemos a virtual ali somente
    # durante a sessão e a removemos ao fechar o processo.
    staged_dll = source.parent / PROXY_NAME
    if _find_case_insensitive(source.parent, PROXY_NAME) is not None:
        raise RuntimeError(
            f"Já existe uma DLL D2XX na pasta do TESTPro: {source.parent}"
        )
    shutil.copy2(virtual, staged_dll)
    environment = os.environ.copy()
    command = [str(source), *extra_args]
    creation_flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    startup_info = subprocess.STARTUPINFO()
    startup_info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startup_info.wShowWindow = 1  # SW_SHOWNORMAL
    try:
        process = subprocess.Popen(
            command,
            cwd=source.parent,
            env=environment,
            creationflags=creation_flags,
            startupinfo=startup_info,
        )
        print(f"TESTPro iniciado com D2XX virtual: {staged_dll}")
        return process.wait()
    finally:
        staged_dll.unlink(missing_ok=True)


def run_original_session(session: Session, extra_args: Iterable[str] = ()) -> int:
    """Run installed AnyTest with the capture DLL supplied through DLL search."""
    if os.name != "nt":
        raise OSError("Original AnyTest capture requires Windows.")

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    set_dll_directory = kernel32.SetDllDirectoryW
    set_dll_directory.argtypes = [ctypes.c_wchar_p]
    set_dll_directory.restype = ctypes.c_int

    environment = os.environ.copy()
    environment["ANYTEST_CAPTURE_LOG"] = str(session.staged_log)
    environment["ANYTEST_CAPTURE_SESSION"] = str(session.session_dir)
    command = [str(session.source_exe), *extra_args]
    creation_flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)

    if not set_dll_directory(str(session.runtime_dir)):
        error = ctypes.get_last_error()
        raise OSError(error, f"Could not configure capture runtime: {session.runtime_dir}")
    try:
        process = subprocess.Popen(
            command,
            cwd=session.source_exe.parent,
            env=environment,
            creationflags=creation_flags,
        )
    finally:
        set_dll_directory(None)
    return process.wait()


def finalize_session(session: Session, *, keep_session: bool) -> Path | None:
    if not session.staged_log.is_file():
        return None
    shutil.copy2(session.staged_log, session.output_log)
    if not keep_session:
        shutil.rmtree(session.session_dir, ignore_errors=False)
    return session.output_log


def summarize(path: str | Path) -> str:
    source = Path(path).expanduser().resolve()
    if not source.is_file():
        raise FileNotFoundError(f"Log não encontrado: {source}")
    events: list[dict[str, object]] = []
    for line_number, line in enumerate(source.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            events.append({"api": "INVALID_JSON", "line": line_number})
    writes = [event for event in events if event.get("api") == "FT_Write"]
    reads = [event for event in events if event.get("api") == "FT_Read"]
    errors = [event for event in events if event.get("status") not in (None, 0)]
    tx = sum(int(event.get("actual", 0) or 0) for event in writes)
    rx = sum(int(event.get("actual", 0) or 0) for event in reads)
    first_frames = [str(event.get("data_hex", "")) for event in (writes + reads)[:8]]
    return "\n".join(
        [
            f"Arquivo: {source}",
            f"Eventos: {len(events)} | FT_Write: {len(writes)} ({tx} bytes) | FT_Read: {len(reads)} ({rx} bytes)",
            f"Status não zero: {len(errors)}",
            "Primeiros quadros: " + (" | ".join(first_frames) if first_frames else "nenhum"),
        ]
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--anytest", type=Path, help="caminho para TESTPro.exe")
    parser.add_argument("--output-dir", type=Path, default=Path("captures"))
    parser.add_argument("--session-root", type=Path, default=Path("captures") / "sessions")
    parser.add_argument("--proxy-root", type=Path, default=None)
    parser.add_argument("--real-dll", type=Path, default=None, help="DLL D2XX real, caso não esteja no AnyTest")
    parser.add_argument("--virtual-dll", type=Path, default=None, help="DLL D2XX virtual do emulador")
    parser.add_argument("--architecture", choices=("x86", "x64"), default="x86")
    parser.add_argument(
        "--mode",
        choices=("direct", "original", "emulator"),
        default="direct",
        help="direct abre sem runtime; original captura D2XX; emulator conecta ao emulador virtual",
    )
    parser.add_argument("--keep-session", action="store_true")
    parser.add_argument("--summarize", type=Path, metavar="JSONL")
    parser.add_argument("anytest_args", nargs=argparse.REMAINDER)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.summarize:
            print(summarize(args.summarize))
            return 0
        if not args.anytest:
            raise ValueError("Informe --anytest com o caminho do TESTPro.exe.")
        if args.mode == "direct":
            print("Iniciando o TESTPro original diretamente, sem copiar DLLs para a pasta do programa.")
            return run_direct(args.anytest, args.anytest_args)
        root = application_root()
        if args.mode == "emulator":
            virtual_dll = args.virtual_dll or (
                root / "driver" / ("virtual_d2xx64.dll" if args.architecture == "x64" else "virtual_d2xx.dll")
            )
            return run_emulator(
                args.anytest,
                virtual_dll,
                architecture=args.architecture,
                extra_args=args.anytest_args,
            )
        proxy_root = args.proxy_root or root
        session = prepare_original_capture(
            args.anytest,
            args.session_root,
            args.output_dir,
            proxy_root,
            architecture=args.architecture,
            real_dll=args.real_dll,
        )
        print(f"Sessão: {session.session_dir}")
        print("AnyTest original iniciado com captura D2XX. Feche o AnyTest ao terminar o ensaio.")
        code = run_original_session(session, args.anytest_args)
        result = finalize_session(session, keep_session=args.keep_session)
        if result:
            print(f"Log salvo: {result}")
        else:
            print("O AnyTest terminou sem criar eventos D2XX.")
        return code
    except (FileNotFoundError, OSError, ValueError, RuntimeError) as error:
        print(f"ERRO: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
