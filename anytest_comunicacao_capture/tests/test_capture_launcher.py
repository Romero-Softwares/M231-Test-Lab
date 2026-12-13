from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from anytest_comunicacao_capture.capture_launcher import (
    _real_dll_path,
    prepare_original_capture,
    run_emulator,
    run_direct,
    summarize,
)


class CaptureLauncherTests(unittest.TestCase):
    def test_virtual_d2xx_is_staged_for_session_then_removed(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "installed" / "TESTPro.exe"
            source.parent.mkdir()
            source.write_bytes(b"MZ")
            virtual = root / "driver" / "virtual_d2xx.dll"
            virtual.parent.mkdir()
            virtual.write_bytes(b"virtual-dll")
            runner = mock.Mock()
            runner.wait.return_value = 0
            kernel32 = mock.Mock()
            kernel32.SetDllDirectoryW.return_value = 1
            supplied_dll = []

            def start_process(_command, *, env, **_kwargs):
                supplied_dll.append((source.parent / "FTD2XX.DLL").read_bytes())
                return runner

            with (
                mock.patch("anytest_comunicacao_capture.capture_launcher.os.name", "nt"),
                mock.patch("anytest_comunicacao_capture.capture_launcher.application_root", return_value=root),
                mock.patch("anytest_comunicacao_capture.capture_launcher.ctypes.WinDLL", return_value=kernel32),
                mock.patch("anytest_comunicacao_capture.capture_launcher.subprocess.Popen", side_effect=start_process) as popen,
            ):
                result = run_emulator(source, virtual)

            self.assertEqual(result, 0)
            popen.assert_called_once()
            self.assertEqual(popen.call_args.kwargs["cwd"], source.parent.resolve())
            self.assertEqual(popen.call_args.kwargs["startupinfo"].wShowWindow, 1)
            self.assertEqual(supplied_dll, [b"virtual-dll"])
            self.assertEqual([item.name for item in source.parent.iterdir()], ["TESTPro.exe"])
            self.assertFalse((source.parent / "FTD2XX.DLL").exists())

    def test_direct_mode_runs_original_executable_without_copying_or_injecting_dlls(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "installed"
            source.mkdir()
            executable = source / "TESTPro.exe"
            executable.write_bytes(b"MZ")
            runner = mock.Mock()
            runner.wait.return_value = 0

            with mock.patch("anytest_comunicacao_capture.capture_launcher.subprocess.Popen", return_value=runner) as popen:
                result = run_direct(executable, ["--test"])

            self.assertEqual(result, 0)
            popen.assert_called_once_with(
                [str(executable.resolve()), "--test"],
                cwd=executable.resolve().parent,
                creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
            )
            self.assertEqual([item.name for item in source.iterdir()], ["TESTPro.exe"])

    def test_summary_counts_tx_rx_and_errors(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "capture.jsonl"
            path.write_text("\n".join([
                json.dumps({"api": "FT_Write", "status": 0, "actual": 3, "data_hex": "524142"}),
                json.dumps({"api": "FT_Read", "status": 0, "actual": 2, "data_hex": "7F01"}),
                json.dumps({"api": "FT_Open", "status": 3, "actual": 0}),
            ]), encoding="utf-8")
            result = summarize(path)
            self.assertIn("FT_Write: 1 (3 bytes)", result)
            self.assertIn("FT_Read: 1 (2 bytes)", result)
            self.assertIn("Status não zero: 1", result)

    def test_original_capture_does_not_copy_or_modify_anytest_installation(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "installed"
            source.mkdir()
            executable = source / "TESTPro.exe"
            executable.write_bytes(b"MZ-original")
            config = source / "anytest.ini"
            config.write_text("licensed-path", encoding="utf-8")
            bundle = root / "bundle"
            (bundle / "driver").mkdir(parents=True)
            (bundle / "driver" / "ftd2xx.dll").write_bytes(b"real-driver")
            (bundle / "proxy" / "x86").mkdir(parents=True)
            (bundle / "proxy" / "x86" / "FTD2XX.DLL").write_bytes(b"proxy")

            with mock.patch.dict(os.environ, {"SystemRoot": str(root / "Windows")}, clear=False):
                session = prepare_original_capture(
                    executable,
                    root / "sessions",
                    root / "captures",
                    bundle,
                )

            self.assertEqual(session.source_exe, executable.resolve())
            self.assertEqual(session.staged_exe, executable.resolve())
            self.assertEqual(session.runtime_dir, session.session_dir / "runtime")
            self.assertEqual((session.runtime_dir / "FTD2XX.DLL").read_bytes(), b"proxy")
            self.assertEqual((session.runtime_dir / "FTD2XX_real.dll").read_bytes(), b"real-driver")
            self.assertEqual(executable.read_bytes(), b"MZ-original")
            self.assertEqual(config.read_text(encoding="utf-8"), "licensed-path")
            manifest = json.loads((session.session_dir / "capture-session.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["mode"], "original")
            self.assertEqual(Path(manifest["source_exe"]), executable.resolve())

    def test_original_capture_prefers_installed_system_driver(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            system_root = root / "Windows"
            installed_driver = system_root / "SysWOW64" / "FTD2XX.DLL"
            installed_driver.parent.mkdir(parents=True)
            installed_driver.write_bytes(b"installed-driver")
            bundled_driver = root / "bundle" / "driver" / "ftd2xx.dll"
            bundled_driver.parent.mkdir(parents=True)
            bundled_driver.write_bytes(b"bundled-driver")

            with mock.patch.dict(os.environ, {"SystemRoot": str(system_root)}, clear=False):
                resolved = _real_dll_path(
                    root / "anytest",
                    root / "bundle",
                    "x86",
                    prefer_system=True,
                )

            self.assertEqual(resolved, installed_driver.resolve())


if __name__ == "__main__":
    unittest.main()
