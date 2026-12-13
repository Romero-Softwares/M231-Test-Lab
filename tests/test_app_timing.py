"""Testes da sincronizacao entre o tempo simulado e o relogio real."""

import tempfile
import inspect
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from m231pro.ui.app import (
    HardwareConnectionAttempt,
    TestProLabApp,
    acquired_samples,
    chart_position_marks,
    current_machine_connection_presentation,
    format_acquisition_interval,
    format_chart_force,
    format_csv_number,
    format_distance_mm,
    format_duration_display,
    format_elapsed_display,
    format_local_datetime,
    format_stage_status,
    machine_connection_presentation,
    maximize_main_window,
    center_window_on_screen,
    remaining_delay_ms,
    spaced_chart_marks,
    write_results_csv,
)
from m231pro.core.simulation import (
    Sample,
    TestStep,
    compression_return_template,
    traction_pin_template,
    traction_spring_template,
)
from m231pro.hardware.backend import MachineState
from m231pro.hardware.backend import MachineTelemetry
from m231pro.hardware.ftdi import FtdiDevice, FtdiProbeResult


class TestAppTiming(unittest.TestCase):
    def test_acquisition_interval_uses_each_test_unit(self):
        compression = compression_return_template()
        compression.acquisition_interval_mm = 2.5
        self.assertEqual("2.5 mm", format_acquisition_interval(compression))
        for traction in (traction_pin_template(), traction_spring_template()):
            with self.subTest(specimen=traction.specimen_type):
                traction.acquisition_interval_s = 0.25
                self.assertEqual("0.25 s", format_acquisition_interval(traction))

    def test_distance_display_only_removes_negative_sign_at_rounded_zero(self):
        self.assertEqual("0,00 mm", format_distance_mm(-0.0))
        self.assertEqual("0,00 mm", format_distance_mm(-0.004))
        self.assertEqual("-0,01 mm", format_distance_mm(-0.006))

    def test_persisted_utc_datetime_is_displayed_in_local_timezone(self):
        value = "2026-12-06T17:16:24+00:00"
        expected = datetime.fromisoformat(value).astimezone().strftime(
            "%d/%m/%Y %H:%M:%S"
        )

        self.assertEqual(expected, format_local_datetime(value))

    def test_naive_datetime_is_treated_as_utc_for_display(self):
        value = "2026-12-06T17:16:24"
        expected = datetime.fromisoformat(value).replace(tzinfo=timezone.utc)

        self.assertEqual(
            expected.astimezone().strftime("%d/%m/%Y %H:%M:%S"),
            format_local_datetime(value),
        )

    def test_stage_status_does_not_show_initial_sample_as_stage_zero(self):
        self.assertEqual(
            "Ciclo 1/1 · Início",
            format_stage_status(1, 1, "inicio", 0),
        )
        self.assertEqual(
            "Ciclo 1/1 · Tração · etapa 1",
            format_stage_status(1, 1, "tracao", 1),
        )

    def test_duration_below_one_hour_is_displayed_in_seconds(self):
        self.assertEqual("30 s", format_duration_display(1 / 120))
        self.assertEqual("1 h", format_duration_display(1.0))

    def test_traction_program_is_serialized_for_station_sync(self):
        recipe = TestProLabApp._program_to_remote_recipe(traction_pin_template())

        self.assertIsNotNone(recipe)
        self.assertEqual(
            {
                "action": "move",
                "target_position_mm": 1.0,
                "speed_mm_min": 1.0,
                "duration_s": None,
                "wait_after_s": 0.0,
                "tolerance_mm": 0.1,
                "max_duration_s": 120.0,
                "force_limit_kn": None,
            },
            recipe["steps"][0],
        )

    def test_legacy_zero_speed_return_is_serialized_for_station_sync(self):
        program = compression_return_template()
        program.steps[-1].speed_mm_min = 0.0

        recipe = TestProLabApp._program_to_remote_recipe(program)

        self.assertIsNotNone(recipe)
        self.assertEqual("return", recipe["steps"][-1]["action"])
        self.assertEqual(100.0, recipe["steps"][-1]["speed_mm_min"])

    def test_compression_is_serialized_as_downward_physical_position(self):
        recipe = TestProLabApp._program_to_remote_recipe(compression_return_template())

        self.assertIsNotNone(recipe)
        self.assertEqual(-50.0, recipe["steps"][0]["target_position_mm"])

    def test_remote_recipe_preserves_configured_waits(self):
        program = compression_return_template()
        program.steps[0].wait_after_s = 7.0
        program.wait_before_decompression_s = 7.0
        program.target_force_kn = 3.5
        program.load_profile = [
            {"time_s": 0.0, "force_kn": 1.0},
            {"time_s": 2.0, "force_kn": 3.5},
        ]

        recipe = TestProLabApp._program_to_remote_recipe(program)

        self.assertIsNotNone(recipe)
        self.assertEqual(7.0, recipe["steps"][0]["wait_after_s"])
        self.assertEqual(7.0, recipe["wait_before_decompression_s"])
        self.assertEqual(3.5, recipe["target_force_kn"])
        self.assertEqual(program.load_profile, recipe["load_profile"])

    def test_elapsed_time_uses_progressive_units(self):
        self.assertEqual("12,35 s", format_elapsed_display(12.345))
        self.assertEqual("1 min 05 s", format_elapsed_display(65))
        self.assertEqual("2 h 03 min 04 s", format_elapsed_display(7384))

    def test_run_mode_column_shows_only_online_or_offline(self):
        self.assertEqual(
            "Offline",
            TestProLabApp._display_run_mode("Local / maquina offline"),
        )
        self.assertEqual(
            "Online",
            TestProLabApp._display_run_mode("Controlador M231 FTDI nativo (USB)"),
        )

    def test_print_report_sends_temporary_pdf_without_save_dialog(self):
        class Status:
            def __init__(self):
                self.value = ""

            def set(self, value):
                self.value = value

        app = TestProLabApp.__new__(TestProLabApp)
        app.status_var = Status()
        run = SimpleNamespace(
            id=17,
            program=SimpleNamespace(name="Ensaio de teste"),
        )
        path = str(Path(tempfile.gettempdir()) / "m231pro-print-17.pdf")

        with (
            patch("m231pro.ui.app.tempfile.mkstemp", return_value=(123, path)),
            patch("m231pro.ui.app.os.close"),
            patch("m231pro.ui.app.generate_run_report_pdf") as generate_report,
            patch("m231pro.ui.app.os.startfile") as startfile,
            patch("m231pro.ui.app.messagebox.showinfo") as showinfo,
        ):
            result = app._print_run_report(run, parent=None)

        self.assertTrue(result)
        generate_report.assert_called_once_with(path, run)
        startfile.assert_called_once_with(path, "print")
        showinfo.assert_called_once()
        self.assertIn("enviado para impressão", app.status_var.value)

    def test_print_report_removes_temporary_pdf_when_printing_fails(self):
        class Status:
            def set(self, value):
                self.value = value

        app = TestProLabApp.__new__(TestProLabApp)
        app.status_var = Status()
        run = SimpleNamespace(id=17, program=SimpleNamespace(name="Ensaio de teste"))
        path = str(Path(tempfile.gettempdir()) / "m231pro-print-17.pdf")

        with (
            patch("m231pro.ui.app.tempfile.mkstemp", return_value=(123, path)),
            patch("m231pro.ui.app.os.close"),
            patch("m231pro.ui.app.generate_run_report_pdf"),
            patch("m231pro.ui.app.os.startfile", side_effect=OSError("sem impressora")),
            patch("m231pro.ui.app.TestProLabApp._remove_temporary_report") as remove,
            patch("m231pro.ui.app.messagebox.showerror") as showerror,
        ):
            result = app._print_run_report(run, parent=None)

        self.assertFalse(result)
        remove.assert_called_once_with(path)
        showerror.assert_called_once()

    def test_remote_presence_publishes_live_machine_telemetry(self):
        app = TestProLabApp.__new__(TestProLabApp)
        app._last_machine_state = MachineState.RUNNING
        app._running = False
        app._paused = False
        app._last_machine_telemetry = MachineTelemetry(
            timestamp=123.0,
            force_kn=1.25,
            position_mm=18.5,
            displacement_mm=18.5,
            elapsed_s=42.5,
            state=MachineState.RUNNING,
            hardware_connected=True,
        )
        app._remote_recipe_data = None

        status = app._remote_presence_status()

        self.assertEqual(
            {
                "timestamp": 123.0,
                "force_kn": 1.25,
                "position_mm": 18.5,
                "displacement_mm": 18.5,
                "elapsed_s": 42.5,
            },
            status["telemetry"],
        )

    def test_remote_presence_publishes_completed_run_history(self):
        app = TestProLabApp.__new__(TestProLabApp)
        app._last_machine_state = MachineState.IDLE
        app._running = False
        app._paused = False
        app._last_machine_telemetry = MachineTelemetry(
            timestamp=123.0,
            force_kn=0.0,
            position_mm=0.0,
            displacement_mm=0.0,
            elapsed_s=4.0,
            state=MachineState.IDLE,
            hardware_connected=True,
        )
        app._remote_run_id = "run-01"
        app._remote_run_started_at = "2026-12-05T15:00:00+00:00"
        app._remote_run_finished_at = "2026-12-05T15:00:04+00:00"
        app._remote_run_status = "completed"
        app._remote_run_samples = [
            {"time_s": 0.0, "position_mm": 0.0, "force_kn": 0.0, "displacement_mm": 0.0},
            {"time_s": 4.0, "position_mm": 25.0, "force_kn": 1.2, "displacement_mm": 25.0},
        ]
        app._remote_recipe_data = None

        run = app._remote_presence_status()["run"]

        self.assertEqual("run-01", run["id"])
        self.assertEqual("completed", run["state"])
        self.assertEqual("2026-12-05T15:00:04+00:00", run["finished_at"])
        self.assertEqual(2, len(run["samples"]))

    def test_session_delete_stops_current_run_without_deleting_saved_runs(self):
        class Variable:
            def __init__(self):
                self.value = ""

            def set(self, value):
                self.value = value

        class Tree:
            rows = {
                "current-run": ("Atual", "data", "Atual", "local", "ativo", 2),
                "run-7": (7, "data", "Ensaio A", "local", "concluído", 10),
                "run-8": (8, "data", "Ensaio B", "local", "concluído", 12),
            }

            def selection(self):
                return tuple(self.rows)

            def item(self, item, option=None, **_kwargs):
                if option == "values":
                    return self.rows[item]
                return {"values": self.rows[item]}

        class Machine:
            def __init__(self):
                self.stop_count = 0

            def stop(self):
                self.stop_count += 1

        class Repository:
            def __init__(self):
                self.deleted = []

            def delete_run(self, run_id):
                self.deleted.append(run_id)
                return True

        app = TestProLabApp.__new__(TestProLabApp)
        app.run_list_tree = Tree()
        app.machine = Machine()
        app.repository = Repository()
        app._session_runs = [
            {"id": 7},
            {"id": 8},
        ]
        app._running = True
        app._paused = True
        app._sample_iter = object()
        app._pending_sample = object()
        app._pause_started_monotonic = 1.0
        app.samples = [object()]
        app._result_program = object()
        app.stage_var = Variable()
        app.time_var = Variable()
        app.status_var = Variable()
        app._draw_chart = lambda: None
        app._refresh_run_list = lambda: None

        with patch("m231pro.ui.app.messagebox.askyesno", return_value=True):
            deleted = app._delete_selected_run()

        self.assertTrue(deleted)
        self.assertEqual(1, app.machine.stop_count)
        self.assertEqual([], app.repository.deleted)
        self.assertEqual([], app._session_runs)
        self.assertFalse(app._running)
        self.assertEqual([], app.samples)
        self.assertIn("3 ensaios", app.status_var.value)

    def test_history_delete_is_permanent_and_removes_session_copy(self):
        class Variable:
            def __init__(self):
                self.value = ""

            def set(self, value):
                self.value = value

        class Tree:
            rows = {
                "row-7": (7, "data", "Ensaio A", "local", "concluído", 10),
            }

            def selection(self):
                return tuple(self.rows)

            def item(self, item, option=None, **_kwargs):
                if option == "values":
                    return self.rows[item]
                return {"values": self.rows[item]}

            def exists(self, item):
                return item in self.rows

            def delete(self, item):
                del self.rows[item]

        class Repository:
            def __init__(self):
                self.deleted = []

            def delete_run(self, run_id):
                self.deleted.append(run_id)
                return True

        tree = Tree()
        app = TestProLabApp.__new__(TestProLabApp)
        app.run_list_tree = object()
        app.repository = Repository()
        app._session_runs = [{"id": 7}, {"id": 8}]
        app.status_var = Variable()
        app._refresh_run_list = lambda: None
        app._sync_run_checkboxes = lambda _tree: None

        with patch("m231pro.ui.app.messagebox.askyesno", return_value=True):
            deleted = app._delete_selected_run(tree, permanent=True)

        self.assertTrue(deleted)
        self.assertEqual([7], app.repository.deleted)
        self.assertEqual([{"id": 8}], app._session_runs)
        self.assertEqual({}, tree.rows)
        self.assertIn("histórico permanente", app.status_var.value)

    def test_persisted_run_is_kept_in_the_temporary_session_list(self):
        class Repository:
            def __init__(self):
                self.saved = []

            def save_run(
                self,
                program,
                samples,
                mode,
                status,
                started_at=None,
                ended_at=None,
            ):
                self.saved.append(
                    (program, samples, mode, status, started_at, ended_at)
                )
                return 42

        app = TestProLabApp.__new__(TestProLabApp)
        app.repository = Repository()
        app.machine = type("Machine", (), {"mode_name": "local"})()
        app._result_program = compression_return_template()
        app._current_run_started_at = "2026-11-15T12:00:00+00:00"
        app.samples = [object(), object()]
        app._session_runs = []
        refreshed = []
        app._refresh_run_list = lambda: refreshed.append(True)

        run_id = app._persist_result("concluído")

        self.assertEqual(42, run_id)
        self.assertEqual(1, len(app.repository.saved))
        self.assertEqual(1, len(app._session_runs))
        self.assertEqual(42, app._session_runs[0]["id"])
        self.assertEqual("2026-11-15T12:00:00+00:00", app._session_runs[0]["started_at"])
        self.assertEqual(2, app._session_runs[0]["sample_count"])
        self.assertEqual([True], refreshed)

    def test_force_unit_selector_converts_limit_without_changing_safety_value(self):
        class Variable:
            def __init__(self, value=""):
                self.value = value

            def get(self):
                return self.value

            def set(self, value):
                self.value = value

        app = TestProLabApp.__new__(TestProLabApp)
        app.force_unit_var = Variable("N")
        app._displayed_force_unit = "kN"
        app.limit_var = Variable("1")
        app.force_var = Variable()
        app._last_force_kn = 2.0

        app._on_force_unit_changed()

        self.assertEqual("1000", app.limit_var.value)
        self.assertEqual("2000,00 N", app.force_var.value)

    def test_manual_machine_state_does_not_replace_test_checkpoint(self):
        class Backend:
            def checkpoint_state(self):
                return {"force_kn": -0.4, "position_mm": -12.0}

        app = TestProLabApp.__new__(TestProLabApp)
        app._running = False
        app._last_physical_checkpoint = {
            "force_kn": 0.8,
            "position_mm": 25.0,
        }

        app._remember_physical_checkpoint(Backend())

        self.assertEqual(
            {"force_kn": 0.8, "position_mm": 25.0},
            app._last_physical_checkpoint,
        )

    def test_force_unit_selector_converts_target_force(self):
        class Variable:
            def __init__(self, value=""):
                self.value = value

            def get(self):
                return self.value

            def set(self, value):
                self.value = value

        app = TestProLabApp.__new__(TestProLabApp)
        app.force_unit_var = Variable("N")
        app._displayed_force_unit = "kN"
        app.limit_var = Variable("1")
        app.target_force_var = Variable("0,5")
        app.force_var = Variable()
        app._last_force_kn = 0.0
        app._target_force_labels = []
        app._publish_force_unit = lambda _unit: None

        app._on_force_unit_changed()

        self.assertEqual("500", app.target_force_var.value)

    def test_interface_has_no_machine_connection_button(self):
        source = inspect.getsource(TestProLabApp._build_ui)

        self.assertNotIn("Conectar máquina", source)

    def test_safety_load_field_fits_extended_number_formats(self):
        source = inspect.getsource(TestProLabApp._build_ui)

        self.assertIn('(\"Carga limite — segurança\", self.limit_var, 16)', source)

    def test_interface_has_no_mtd_import(self):
        source = inspect.getsource(TestProLabApp._build_ui)

        self.assertNotIn("Importar .MTD", source)
        self.assertFalse(hasattr(TestProLabApp, "_import_original_method"))

    def test_automatic_connection_retries_until_hardware_is_available(self):
        class LocalBackend:
            is_physical = False

        app = TestProLabApp.__new__(TestProLabApp)
        app.machine = type("Machine", (), {"backend": LocalBackend()})()
        app._running = False
        app._auto_connect_job = "current-job"
        started = []
        app._start_hardware_connection = lambda: started.append(True)

        app._auto_connect_hardware()

        self.assertIsNone(app._auto_connect_job)
        self.assertEqual([True], started)

    def test_connection_result_poll_does_not_wait_for_worker(self):
        app = TestProLabApp.__new__(TestProLabApp)
        app._closing = False
        app._connection_poll_job = None
        app._connection_results = __import__("queue").Queue()
        scheduled = []
        app.after = lambda delay, callback: scheduled.append((delay, callback)) or "poll-job"

        app._poll_hardware_connection()

        self.assertEqual("poll-job", app._connection_poll_job)
        self.assertEqual(50, scheduled[0][0])
        self.assertIs(app._poll_hardware_connection.__func__, scheduled[0][1].__func__)

    def test_automatic_connection_activates_native_backend(self):
        class Variable:
            def __init__(self):
                self.value = ""

            def set(self, value):
                self.value = value

        class LocalBackend:
            is_physical = False

        class Machine:
            def __init__(self):
                self.backend = LocalBackend()

            def set_backend(self, backend):
                self.backend = backend

        class NativeBackend:
            is_physical = True

            def __init__(self, dll_path, device_index=0, device_serial_number=None, calibration=None):
                self.calibration = calibration
                self.dll_path = dll_path
                self.device_index = device_index
                self.device_serial_number = device_serial_number
                self.connected = False

            def connect(self):
                self.connected = True

            def disconnect(self):
                self.connected = False

        device = FtdiDevice(2, "M231", "Controladora", 0, 0, 0, 0)
        probe = FtdiProbeResult(
            True,
            (device,),
            "1 dispositivo detectado.",
            Path("ftd2xx64.dll"),
        )
        app = TestProLabApp.__new__(TestProLabApp)
        app.machine = Machine()
        app.hardware_var = Variable()
        app.status_var = Variable()

        with patch("m231pro.ui.app.probe_project_ftdi", return_value=probe), patch(
            "m231pro.ui.app.NativeM231Backend", NativeBackend
        ):
            connected = app._connect_hardware(automatic=True)

        self.assertTrue(connected)
        self.assertIsInstance(app.machine.backend, NativeBackend)
        self.assertTrue(app.machine.backend.connected)
        self.assertEqual(2, app.machine.backend.device_index)
        self.assertEqual("M231", app._controller_serial)
        self.assertTrue(app.machine.backend.calibration.legacy_panel_enabled)
        self.assertFalse(app.machine.backend.calibration.auto_zero_on_connect)
        self.assertEqual("Conex\u00e3o OK", app.status_var.value)

    def test_reconnect_never_follows_a_different_controller(self):
        other = FtdiDevice(0, "OTHER", "M223Pro", 5, 0, 0, 0)
        probe = FtdiProbeResult(True, (other,), "", Path("ftd2xx64.dll"))
        with (
            patch("m231pro.ui.app.probe_project_ftdi", return_value=probe),
            patch("m231pro.ui.app.NativeM231Backend") as backend,
        ):
            attempt = TestProLabApp._attempt_hardware_connection(expected_serial="A501GR6Y")
        backend.assert_not_called()
        self.assertIsNone(attempt.backend)
        self.assertIn("A501GR6Y", str(attempt.error))

    def test_busy_ftdi_is_reported_without_opening_native_backend(self):
        class Variable:
            def __init__(self):
                self.value = ""

            def set(self, value):
                self.value = value

        device = FtdiDevice(0, "", "", 3, 0, 0, 1)
        probe = FtdiProbeResult(
            True,
            (device,),
            "FTDI detectada, mas a controladora ja esta aberta por outro processo.",
            Path("ftd2xx64.dll"),
        )
        app = TestProLabApp.__new__(TestProLabApp)

        with patch("m231pro.ui.app.probe_project_ftdi", return_value=probe), patch(
            "m231pro.ui.app.NativeM231Backend",
            side_effect=AssertionError("nao deve abrir FTDI ocupada"),
        ):
            attempt = app._attempt_hardware_connection()

        self.assertIsNone(attempt.backend)
        self.assertIsNotNone(attempt.error)
        self.assertIn("ja esta aberta", str(attempt.error))

    def test_connection_loss_returns_to_local_mode_and_schedules_reconnection(self):
        class Variable:
            def __init__(self):
                self.value = ""

            def set(self, value):
                self.value = value

        class PhysicalBackend:
            is_physical = True

        class Machine:
            def __init__(self):
                self.backend = PhysicalBackend()
                self.disconnected = False

            def telemetry(self):
                raise OSError("USB removido")

            def disconnect(self):
                self.disconnected = True

        app = TestProLabApp.__new__(TestProLabApp)
        app.machine = Machine()
        app.hardware_var = Variable()
        app.machine_state_var = Variable()
        app.status_var = Variable()
        app._running = False
        app._paused = False
        app._sample_iter = None
        app._pending_sample = None
        app._return_direction = 0
        app._auto_connect_job = None
        app.samples = []
        scheduled = []
        app.after = lambda delay, callback: scheduled.append((delay, callback)) or f"job-{delay}"

        app._poll_machine()

        self.assertTrue(app.machine.disconnected)
        self.assertFalse(getattr(app.machine.backend, "is_physical", False))
        self.assertIn("reconectar automaticamente", app.status_var.value)
        self.assertEqual(0, scheduled[0][0])
        self.assertIs(app._auto_connect_hardware.__func__, scheduled[0][1].__func__)
        self.assertEqual(500, scheduled[1][0])

    def test_old_telemetry_worker_cannot_inject_error_into_reconnected_session(self):
        class Variable:
            def __init__(self):
                self.value = ""

            def set(self, value):
                self.value = value

        app = TestProLabApp.__new__(TestProLabApp)
        app._physical_telemetry_async = True
        app._telemetry_results = __import__("queue").Queue()
        app._telemetry_stop = __import__("threading").Event()
        app._telemetry_thread = None
        app.machine = type("Machine", (), {"backend": type("Backend", (), {"is_physical": True})()})()
        app.hardware_var = Variable()
        app.machine_state_var = Variable()
        app.status_var = Variable()
        app.after = lambda _delay, _callback: None

        old_queue = app._telemetry_results
        app._start_physical_telemetry(type("Backend", (), {"telemetry": lambda _self: None})())
        old_queue.put(("error", OSError("sessao antiga")))

        self.assertIsNot(old_queue, app._telemetry_results)
        self.assertTrue(app._physical_telemetry_async)

    def test_physical_telemetry_queue_keeps_only_latest_value(self):
        class Backend:
            def __init__(self):
                self.calls = 0

            def telemetry(self):
                self.calls += 1
                return MachineTelemetry(
                    timestamp=float(self.calls),
                    force_kn=float(self.calls),
                    hardware_connected=True,
                )

        app = TestProLabApp.__new__(TestProLabApp)
        app._physical_telemetry_async = False
        app._telemetry_results = __import__("queue").Queue()
        app._telemetry_stop = __import__("threading").Event()
        app._telemetry_thread = None

        backend = Backend()
        app._start_physical_telemetry(backend)
        __import__("time").sleep(0.03)

        self.assertEqual(1, app._telemetry_results.qsize())
        kind, telemetry = app._telemetry_results.get_nowait()
        self.assertEqual("value", kind)
        self.assertGreaterEqual(telemetry.force_kn, 1.0)
        app._stop_physical_telemetry()

    def test_failed_connection_does_not_leave_online_indicator(self):
        class Variable:
            def __init__(self):
                self.value = ""

            def set(self, value):
                self.value = value

        device = FtdiDevice(0, "M231", "Controladora", 0, 0, 0, 0)
        probe = FtdiProbeResult(
            True,
            (device,),
            "1 dispositivo detectado.",
            Path("ftd2xx64.dll"),
        )
        app = TestProLabApp.__new__(TestProLabApp)
        app.hardware_var = Variable()
        app.status_var = Variable()

        connected = app._apply_hardware_connection(
            HardwareConnectionAttempt(probe, error=RuntimeError("FT_Open falhou")),
            automatic=True,
        )

        self.assertFalse(connected)
        self.assertIn("OFFLINE", app.hardware_var.value)
        self.assertIn("FT_Open falhou", app.status_var.value)

    def test_interface_opens_maximized(self):
        class Window:
            def __init__(self):
                self.requested_state = None

            def state(self, requested_state):
                self.requested_state = requested_state

        window = Window()
        maximize_main_window(window)

        self.assertEqual("zoomed", window.requested_state)

    def test_window_is_centered_on_screen_using_requested_size(self):
        class Window:
            def __init__(self):
                self.requested_geometry = None
                self.updated = False

            def update_idletasks(self):
                self.updated = True

            def winfo_reqwidth(self):
                return 300

            def winfo_reqheight(self):
                return 200

            def winfo_screenwidth(self):
                return 1920

            def winfo_screenheight(self):
                return 1080

            def geometry(self, requested_geometry):
                self.requested_geometry = requested_geometry

        window = Window()
        center_window_on_screen(window)

        self.assertTrue(window.updated)
        self.assertEqual("300x200+810+440", window.requested_geometry)

    def test_offline_machine_keeps_local_system_available(self):
        label, detail = machine_connection_presentation(
            FtdiProbeResult(False, (), "Driver nao encontrado.")
        )

        self.assertIn("OFFLINE", label)
        self.assertIn("sistema disponível", label)
        self.assertIn("continua funcionando normalmente", detail)

    def test_detected_machine_changes_only_connection_presentation(self):
        device = FtdiDevice(0, "M231", "Controladora", 0, 0, 0, 0)
        label, detail = machine_connection_presentation(
            FtdiProbeResult(True, (device,), "1 dispositivo detectado.")
        )

        self.assertEqual("Conexão OK", label)
        self.assertEqual("Conexão OK", detail)

    def test_language_refresh_keeps_connected_machine_presentation(self):
        machine = type(
            "Machine",
            (),
            {"backend": type("PhysicalBackend", (), {"is_physical": True})()},
        )()

        label, detail = current_machine_connection_presentation(machine)

        self.assertEqual(label, detail)
        self.assertNotIn("OFFLINE", label)

    def test_local_run_does_not_require_a_hardware_connection(self):
        class Variable:
            def __init__(self):
                self.value = ""

            def set(self, value):
                self.value = value

        class Button:
            def configure(self, **_kwargs):
                pass

        program = compression_return_template()
        app = TestProLabApp.__new__(TestProLabApp)
        app._collect_program = lambda: program
        app._advance = lambda: None
        app.pause_button = Button()
        app.status_var = Variable()

        app._start()

        self.assertTrue(app._running)
        self.assertIsNotNone(app._engine)
        self.assertIn("sensor", app.status_var.value.lower())

    def test_stale_stopped_telemetry_does_not_cancel_a_new_run(self):
        stopped = MachineTelemetry(
            timestamp=99.0,
            force_kn=0.0,
            position_mm=0.0,
            displacement_mm=0.0,
            elapsed_s=0.0,
            state=MachineState.STOPPED,
            hardware_connected=True,
        )

        class PhysicalBackend:
            is_physical = True

        class Machine:
            backend = PhysicalBackend()

            def telemetry(self):
                return stopped

        app = TestProLabApp.__new__(TestProLabApp)
        app.machine = Machine()
        app._running = True
        app._paused = False
        app._current_run_started_at_epoch = 100.0
        app._last_machine_position = None
        app.after = Mock()

        app._poll_machine()

        self.assertTrue(app._running)
        app.after.assert_called_once_with(100, app._poll_machine)

    def test_offline_traction_does_not_start_continuous_motor_motion(self):
        class Variable:
            def __init__(self):
                self.value = ""

            def set(self, value):
                self.value = value

        class Button:
            def configure(self, **_kwargs):
                pass

        class LocalBackend:
            is_physical = False

        class Machine:
            def __init__(self):
                self.backend = LocalBackend()
                self.begin_speeds = []

            @property
            def mode_name(self):
                return "Local / maquina offline"

            def configure_limits(self, _minimum, _maximum):
                pass

            def configure_safety(self, _limit):
                pass

            def configure_target_force(self, _target):
                pass

            def begin_test(self, speed):
                self.begin_speeds.append(speed)

        program = traction_pin_template()
        machine = Machine()
        app = TestProLabApp.__new__(TestProLabApp)
        app._collect_program = lambda: program
        app._advance = lambda: None
        app.pause_button = Button()
        app.status_var = Variable()

        with patch("m231pro.ui.app.MachineController", return_value=machine):
            app._start()

        self.assertEqual([None], machine.begin_speeds)

    def test_return_button_uses_initial_position_and_manual_speed(self):
        class Variable:
            def __init__(self, value=""):
                self.value = value

            def get(self):
                return self.value

            def set(self, value):
                self.value = value

        class Machine:
            def __init__(self):
                self.return_request = None

            def return_position(self, target_position_mm, speed_mm_min):
                self.return_request = (target_position_mm, speed_mm_min)

        app = TestProLabApp.__new__(TestProLabApp)
        app._running = False
        app.initial_var = Variable("-12,5")
        app.manual_speed_var = Variable("75")
        app.status_var = Variable()
        app.machine = Machine()

        app._return_position()

        self.assertEqual((-12.5, 75.0), app.machine.return_request)
        self.assertIn("-12.5 mm", app.status_var.value)
        self.assertIn("75 mm/min", app.status_var.value)

    def test_program_save_uses_manual_speed_for_the_moving_step(self):
        class Variable:
            def get(self):
                return "1,3"

        app = TestProLabApp.__new__(TestProLabApp)
        app.manual_speed_var = Variable()
        steps = [TestStep("tracao", 1.0, 1.0)]

        saved_steps = app._steps_with_manual_speed(steps)

        self.assertEqual(1.3, saved_steps[0].speed_mm_min)
        self.assertEqual(1.0, steps[0].speed_mm_min)

    def test_manual_buttons_show_the_confirmed_motion_direction(self):
        class Button:
            def __init__(self):
                self.options = {}

            def configure(self, **kwargs):
                self.options.update(kwargs)

        app = TestProLabApp.__new__(TestProLabApp)
        app.up_button = Button()
        app.manual_stop_button = Button()
        app.down_button = Button()
        app._return_direction = 0

        app._set_manual_motion_indicator(MachineState.JOG_UP)

        self.assertEqual("▲  SUBINDO...", app.up_button.options["text"])
        self.assertEqual("MovementUpActive.TButton", app.up_button.options["style"])
        self.assertEqual("■  PARAR AGORA", app.manual_stop_button.options["text"])

        app._set_manual_motion_indicator(MachineState.JOG_DOWN)

        self.assertEqual("▲  SUBIR", app.up_button.options["text"])
        self.assertEqual("▼  DESCENDO...", app.down_button.options["text"])
        self.assertEqual("MovementDownActive.TButton", app.down_button.options["style"])

        app._set_manual_motion_indicator(MachineState.STOPPED)

        self.assertEqual("▼  DESCER", app.down_button.options["text"])
        self.assertEqual("■  PARAR", app.manual_stop_button.options["text"])

    def test_execution_controls_follow_running_and_paused_state(self):
        class Button:
            def __init__(self):
                self.options = {}

            def configure(self, **kwargs):
                self.options.update(kwargs)

        app = TestProLabApp.__new__(TestProLabApp)
        app.run_button = Button()
        app.pause_button = Button()
        app.stop_button = Button()
        app.up_button = Button()
        app.down_button = Button()
        app._running = False
        app._paused = False

        app._update_execution_controls()

        self.assertEqual("normal", app.run_button.options["state"])
        self.assertEqual("disabled", app.pause_button.options["state"])
        self.assertEqual("disabled", app.stop_button.options["state"])
        self.assertEqual("normal", app.up_button.options["state"])

        app._running = True
        app._update_execution_controls()

        self.assertEqual("disabled", app.run_button.options["state"])
        self.assertEqual("normal", app.pause_button.options["state"])
        self.assertEqual("normal", app.stop_button.options["state"])
        self.assertEqual("disabled", app.up_button.options["state"])

        app._paused = True
        app._update_execution_controls()

        self.assertEqual("Continuar", app.pause_button.options["text"])
        self.assertEqual("normal", app.stop_button.options["state"])

        app._running = False
        app._paused = False
        app._update_execution_controls()

        self.assertEqual("Pausar", app.pause_button.options["text"])
        self.assertEqual("disabled", app.pause_button.options["state"])
        self.assertEqual("disabled", app.stop_button.options["state"])

        app._running = True
        app._paused = True
        app._chart_job = None
        app._sample_iter = iter(())
        app._pending_sample = None
        app._live_chart_sample = None
        app._pause_started_monotonic = None
        app.machine = type("Machine", (), {"stop": lambda self: None})()
        app.samples = []
        app.stage_var = type("Variable", (), {"set": lambda self, value: None})()
        app.status_var = type("Variable", (), {"set": lambda self, value: None})()
        app._update_current_run_row = lambda: None

        app._stop()

        self.assertEqual("Pausar", app.pause_button.options["text"])
        self.assertEqual("disabled", app.pause_button.options["state"])
        self.assertEqual("disabled", app.stop_button.options["state"])

    def test_poll_updates_status_when_course_limit_stops_machine(self):
        class Variable:
            def __init__(self):
                self.value = ""

            def set(self, value):
                self.value = value

        class Machine:
            backend = object()

            def telemetry(self):
                return MachineTelemetry(
                    1.0,
                    position_mm=100.0,
                    state=MachineState.STOPPED,
                    hardware_connected=True,
                    alarm="Limite superior de curso atingido: 100 mm",
                )

        class Button:
            def configure(self, **_kwargs):
                pass

        app = TestProLabApp.__new__(TestProLabApp)
        app.machine = Machine()
        app._last_machine_position = 99.0
        app._last_machine_state = MachineState.JOG_UP
        app._return_direction = 0
        app._running = False
        app.up_button = Button()
        app.manual_stop_button = Button()
        app.down_button = Button()
        app.force_var = Variable()
        app.position_var = Variable()
        app.displacement_var = Variable()
        app.machine_state_var = Variable()
        app.status_var = Variable()
        app.after = lambda *_args: None

        app._poll_machine()

        self.assertEqual("Parada", app.machine_state_var.value)
        self.assertIn("PARADA", app.status_var.value)
        self.assertIn("100 mm", app.status_var.value)

    def test_poll_stopped_physical_run_does_not_continue_sending_samples(self):
        class Variable:
            def __init__(self):
                self.value = ""

            def set(self, value):
                self.value = value

        class Button:
            def configure(self, **_kwargs):
                pass

        class Machine:
            backend = type("PhysicalBackend", (), {"is_physical": True})()

            def telemetry(self):
                return MachineTelemetry(
                    1.0,
                    force_kn=2.0,
                    position_mm=-3.0,
                    displacement_mm=3.0,
                    state=MachineState.STOPPED,
                    hardware_connected=True,
                    alarm="Parada pelo sensor de proximidade/limite da máquina",
                )

        app = TestProLabApp.__new__(TestProLabApp)
        app.machine = Machine()
        app._last_machine_position = -2.0
        app._last_machine_state = MachineState.JOG_DOWN
        app._return_direction = -1
        app._running = True
        app._paused = False
        app._sample_iter = iter(())
        app._pending_sample = None
        app.samples = []
        app._last_checkpoint_monotonic = float("inf")
        app.up_button = Button()
        app.manual_stop_button = Button()
        app.down_button = Button()
        app.force_var = Variable()
        app.position_var = Variable()
        app.displacement_var = Variable()
        app.machine_state_var = Variable()
        app.status_var = Variable()
        app.stage_var = Variable()
        app.after = lambda *_args: None
        app._update_live_chart_sample = lambda _telemetry: None
        app._mark_remote_run_finished = lambda _status: None
        app._persist_result = lambda _status: 1

        app._poll_machine()

        self.assertFalse(app._running)
        self.assertIn("sensor", app.status_var.value.lower())

    def test_chart_draws_one_load_label_beside_each_real_acquisition(self):
        class RecordingCanvas:
            def __init__(self):
                self.texts = []
                self.master = Mock(spec=["cget", "configure"])

            def delete(self, *_args, **_kwargs):
                pass

            def winfo_width(self):
                return 900

            def winfo_height(self):
                return 500

            def create_line(self, *_args, **_kwargs):
                pass

            def create_oval(self, *_args, **_kwargs):
                pass

            def create_text(self, *args, **kwargs):
                self.texts.append((args, kwargs))

        program = compression_return_template()
        samples = [
            Sample(0.0, 1.5, 0.0, 0.0, 1, 0, "inicio", True),
            Sample(3.0, 99.0, 5.0, 5.0, 1, 1, "compressao", False),
            Sample(6.0, 2.25, 10.0, 10.0, 1, 1, "compressao", True),
            Sample(14.0, 3.75, 0.0, 0.0, 1, 2, "descompressao", True),
        ]
        canvas = RecordingCanvas()
        app = TestProLabApp.__new__(TestProLabApp)
        app.chart = canvas
        app.samples = samples
        app.program = program
        app._result_program = program

        app._draw_chart()

        load_labels = [
            kwargs["text"]
            for _args, kwargs in canvas.texts
            if str(kwargs.get("text", "")).endswith(" kN")
        ]
        self.assertEqual(["1.5 kN", "2.25 kN", "3.75 kN"], load_labels)
        canvas.master.configure.assert_called_with(text="Aquisições do ensaio — posição × tempo")

        app.samples = []
        app._result_program = None
        app.program = traction_pin_template()
        app._draw_chart()
        canvas.master.configure.assert_called_with(text="Aquisições do ensaio — carga × tempo")
        self.assertIn("Execute um ensaio para visualizar as aquisições", [
            kwargs.get("text") for _args, kwargs in canvas.texts
        ])

    def test_chart_and_csv_source_contains_only_real_acquisitions(self):
        samples = [
            Sample(0.0, 0.0, 0.0, 0.0, 1, 0, "inicio", True),
            Sample(1.0, 0.0, 5.0, 5.0, 1, 1, "compressao", False),
            Sample(6.0, 0.0, 10.0, 10.0, 1, 1, "compressao", True),
        ]

        self.assertEqual([samples[0], samples[2]], acquired_samples(samples))

    def test_chart_marks_each_unique_acquired_position_on_left_axis(self):
        samples = [
            Sample(0.0, 0.0, 0.0, 0.0, 1, 0, "inicio", True),
            Sample(6.0, 0.0, 10.0, 10.0, 1, 1, "compressao", True),
            Sample(12.0, 0.0, 20.0, 20.0, 1, 1, "compressao", True),
            Sample(18.0, 0.0, 10.0, 10.0, 1, 2, "descompressao", True),
            Sample(24.0, 0.0, 0.0, 0.0, 1, 2, "descompressao", True),
        ]

        self.assertEqual([0.0, 10.0, 20.0], chart_position_marks(samples))

    def test_chart_separates_compression_and_return_axis_values(self):
        samples = [
            Sample(0.0, 0.0, 0.0, 0.0, 1, 0, "inicio", True),
            Sample(6.0, 0.0, 10.0, 10.0, 1, 1, "compressao", True),
            Sample(12.0, 0.0, 20.0, 20.0, 1, 1, "compressao", True),
            Sample(18.0, 0.0, 10.0, 10.0, 1, 2, "descompressao", True),
            Sample(24.0, 0.0, 0.0, 0.0, 1, 2, "descompressao", True),
        ]

        self.assertEqual(
            [0.0, 10.0, 20.0],
            chart_position_marks(samples, {"inicio", "compressao"}),
        )
        self.assertEqual(
            [0.0, 10.0],
            chart_position_marks(samples, {"descompressao"}),
        )

    def test_chart_axis_marks_keep_enough_vertical_space(self):
        positions = [float(position) for position in range(0, 311, 10)]

        marks = spaced_chart_marks(positions, 0.0, 310.0, 426.0)
        pixel_gaps = [
            (current - previous) / 310.0 * 426.0
            for previous, current in zip(marks, marks[1:])
        ]

        self.assertEqual(0.0, marks[0])
        self.assertEqual(310.0, marks[-1])
        self.assertTrue(all(gap >= 22.0 for gap in pixel_gaps))

    def test_csv_number_format_does_not_add_meaningless_zeroes(self):
        self.assertEqual("0", format_csv_number(0.0))
        self.assertEqual("10", format_csv_number(10.0))
        self.assertEqual("10.25", format_csv_number(10.25))
        self.assertEqual("0", format_csv_number(-0.0000001))

    def test_chart_force_label_identifies_each_acquisition_load(self):
        self.assertEqual("0 kN", format_chart_force(0.0))
        self.assertEqual("10.25 kN", format_chart_force(10.25))
        self.assertEqual("1000 N", format_chart_force(1.0, "N"))
        self.assertEqual("101.971621 kgf", format_chart_force(1.0, "kgf"))

    def test_sample_waits_until_its_real_time(self):
        self.assertEqual(50, remaining_delay_ms(0.05, 100.0, 100.0))
        self.assertEqual(25, remaining_delay_ms(0.05, 100.0, 100.025))

    def test_late_sample_does_not_add_another_delay(self):
        self.assertEqual(0, remaining_delay_ms(0.05, 100.0, 100.2))

    def test_delay_rounds_up_to_avoid_running_fast(self):
        self.assertEqual(1, remaining_delay_ms(0.05, 100.0, 100.0499))

    def test_csv_identifies_that_load_does_not_come_from_a_sensor(self):
        sample = Sample(60.0, 0.0, -100.0, 100.0, 1, 1, "compressao", True)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "resultado.csv"
            write_results_csv(path, [sample], compression_return_template())
            rows = path.read_text(encoding="utf-8-sig").splitlines()

        self.assertEqual(
            "tempo_s;delta_tempo_s;carga_kn;posicao_mm;deslocamento_mm;"
            "variacao_posicao_mm;velocidade_calculada_mm_min;ciclo;etapa;acao;"
            "intervalo_aquisicao_configurado_mm;espera_configurada_s",
            rows[0],
        )
        self.assertEqual(
            "60;0;0;100;100;0;0;1;1;compressao;10;2",
            rows[1],
        )

    def test_csv_exports_load_in_selected_force_unit(self):
        program = compression_return_template()
        program.force_unit = "N"
        sample = Sample(1.0, 1.25, 1.0, 1.0, 1, 1, "compressao", True)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "resultado.csv"
            write_results_csv(path, [sample], program)
            rows = path.read_text(encoding="utf-8-sig").splitlines()

        self.assertIn("carga_n", rows[0])
        self.assertEqual("1250", rows[1].split(";")[2])

    def test_csv_exports_only_acquisitions_and_calculates_motion_speed(self):
        program = compression_return_template()
        samples = [
            Sample(0.0, 0.0, 0.0, 0.0, 1, 0, "inicio", True),
            Sample(1.0, 0.0, -1.0, 1.0, 1, 1, "compressao", False),
            Sample(6.0, 0.0, -10.0, 10.0, 1, 1, "compressao", True),
            Sample(8.0, 0.0, -10.0, 10.0, 1, 2, "aguardar_descompressao", True),
            Sample(14.0, 0.0, 0.0, 0.0, 1, 2, "descompressao", True),
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "resultado.csv"
            write_results_csv(path, samples, program)
            rows = path.read_text(encoding="utf-8-sig").splitlines()

        self.assertEqual(5, len(rows))
        self.assertIn("6;6;0;10;10;10;100", rows[2])
        self.assertIn("8;2;0;10;-10;0;0", rows[3])
        self.assertIn("14;6;0;0;0;-10;100", rows[4])


if __name__ == "__main__":
    unittest.main()
