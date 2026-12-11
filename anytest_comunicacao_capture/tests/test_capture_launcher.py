from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from anytest_comunicacao_capture.capture_launcher import (
    _real_dll_path,
    prepare_original_capture,
    stage_application,
    summarize,
)


class CaptureLauncherTests(unittest.TestCase):
    def test_stage_renames_real_dll_and_installs_proxy(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "installed"
            source.mkdir()
            (source / "TESTPro.exe").write_bytes(b"MZ")
            (source / "FTD2XX.DLL").write_bytes(b"original")
            proxy = root / "proxy" / "x86"
            proxy.mkdir(parents=True)
            (proxy / "FTD2XX.DLL").write_bytes(b"proxy")
            session = stage_application(source / "TESTPro.exe", root / "sessions", root / "captures", root / "proxy")
            self.assertEqual((session.session_dir / "FTD2XX_real.dll").read_bytes(), b"original")
            self.assertEqual((session.session_dir / "FTD2XX.DLL").read_bytes(), b"proxy")
            manifest = json.loads((session.session_dir / "capture-session.json").read_text(encoding="utf-8"))
            self.assertEqual(Path(manifest["source_exe"]), source / "TESTPro.exe")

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

    def test_stage_uses_real_dll_outside_anytest_installation(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "installed"
            source.mkdir()
            (source / "TESTPro.exe").write_bytes(b"MZ")
            real_dll = root / "driver" / "ftd2xx.dll"
            real_dll.parent.mkdir()
            real_dll.write_bytes(b"real-driver")
            proxy = root / "proxy" / "x86"
            proxy.mkdir(parents=True)
            (proxy / "FTD2XX.DLL").write_bytes(b"proxy")

            session = stage_application(
                source / "TESTPro.exe",
                root / "sessions",
                root / "captures",
                root / "proxy",
                real_dll=real_dll,
            )

            self.assertEqual((session.session_dir / "FTD2XX_real.dll").read_bytes(), b"real-driver")
            self.assertEqual((session.session_dir / "FTD2XX.DLL").read_bytes(), b"proxy")
            self.assertEqual((source / "TESTPro.exe").read_bytes(), b"MZ")

    def test_stage_falls_back_to_bundled_driver_root(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "installed"
            source.mkdir()
            (source / "TESTPro.exe").write_bytes(b"MZ")
            bundle = root / "bundle"
            (bundle / "driver").mkdir(parents=True)
            (bundle / "driver" / "ftd2xx.dll").write_bytes(b"bundled-driver")
            (bundle / "proxy" / "x86").mkdir(parents=True)
            (bundle / "proxy" / "x86" / "FTD2XX.DLL").write_bytes(b"proxy")

            session = stage_application(
                source / "TESTPro.exe",
                root / "sessions",
                root / "captures",
                bundle,
            )

            self.assertEqual((session.session_dir / "FTD2XX_real.dll").read_bytes(), b"bundled-driver")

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
