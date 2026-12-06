import tempfile
from datetime import datetime, timezone
from pathlib import Path
import unittest

from m231pro.core.reporting import (
    generate_run_report_pdf,
    report_filename,
    report_preview_pages,
)
from m231pro.core.simulation import (
    Sample,
    compression_return_template,
    traction_pin_template,
    traction_spring_template,
)
from m231pro.core.storage import ResultsRepository
from m231pro.hardware.backend import LocalMachineBackend, MachineState
from m231pro.i18n import set_language


class TestIntegrationComponents(unittest.TestCase):
    @staticmethod
    def _pdf_has_text(content, text):
        encoded = text.encode("cp1252").hex().upper().encode("ascii")
        return encoded in content

    def test_return_position_moves_to_test_start_at_configured_speed(self):
        machine = LocalMachineBackend(-100.0, 100.0)
        machine.jog(1, 60.0)
        telemetry = machine.tick(5.0)

        self.assertEqual(5.0, telemetry.position_mm)
        machine.stop()
        machine.return_position(-2.0, 120.0)

        telemetry = machine.tick(2.0)
        self.assertEqual(1.0, telemetry.position_mm)
        self.assertEqual(MachineState.RETURNING, telemetry.state)
        telemetry = machine.tick(2.0)

        self.assertEqual(-2.0, telemetry.position_mm)
        self.assertEqual(-2.0, telemetry.displacement_mm)
        self.assertEqual(MachineState.IDLE, telemetry.state)

    def test_return_position_can_move_up_to_positive_test_start(self):
        machine = LocalMachineBackend(-100.0, 100.0)
        machine.jog(-1, 60.0)
        machine.tick(5.0)
        machine.stop()

        machine.return_position(2.0, 60.0)
        telemetry = machine.tick(10.0)

        self.assertEqual(2.0, telemetry.position_mm)
        self.assertEqual(MachineState.IDLE, telemetry.state)

    def test_manual_descent_from_zero_produces_negative_signed_readings(self):
        machine = LocalMachineBackend()

        machine.jog(-1, 60.0)
        telemetry = machine.tick(5.0)

        self.assertEqual(-5.0, telemetry.position_mm)
        self.assertEqual(-5.0, telemetry.displacement_mm)
        self.assertEqual(MachineState.JOG_DOWN, telemetry.state)

    def test_default_program_allows_negative_positions(self):
        program = compression_return_template()

        self.assertLess(program.position_min_mm, 0.0)

    def test_results_repository_persists_run_and_samples(self):
        program = compression_return_template()
        samples = [Sample(0.0, 0.0, 0.0, 0.0, 1, 0, "inicio", True)]
        with tempfile.TemporaryDirectory() as directory:
            repository = ResultsRepository(Path(directory) / "results.sqlite3")
            run_id = repository.save_run(program, samples, "local", "concluido")
            recent = repository.recent_runs()

        self.assertEqual(run_id, recent[0]["id"])
        self.assertEqual(program.name, recent[0]["program_name"])
        self.assertEqual(1, recent[0]["sample_count"])

    def test_results_repository_reopens_complete_run_for_reporting(self):
        program = compression_return_template()
        program.force_unit = "N"
        samples = [
            Sample(0.0, 0.0, 0.0, 0.0, 1, 0, "inicio", True),
            Sample(6.0, 1.25, 10.0, 10.0, 1, 1, "compressao", True),
        ]
        with tempfile.TemporaryDirectory() as directory:
            repository = ResultsRepository(Path(directory) / "results.sqlite3")
            run_id = repository.save_run(
                program,
                samples,
                "máquina física",
                "concluído",
                started_at="2026-12-06T17:00:00+00:00",
                ended_at="2026-12-06T17:00:06+00:00",
            )
            run = repository.get_run(run_id)

        self.assertIsNotNone(run)
        self.assertEqual(run_id, run.id)
        self.assertEqual("N", run.program.force_unit)
        self.assertEqual(program.steps, run.program.steps)
        self.assertEqual(samples, run.samples)
        self.assertEqual("máquina física", run.mode)
        self.assertEqual("2026-12-06T17:00:00+00:00", run.started_at)
        self.assertEqual("2026-12-06T17:00:06+00:00", run.ended_at)

    def test_checkpoint_never_persists_physical_or_manual_machine_state(self):
        program = compression_return_template()
        samples = [Sample(0.0, 0.0, 0.0, 0.0, 1, 0, "inicio", True)]
        with tempfile.TemporaryDirectory() as directory:
            repository = ResultsRepository(Path(directory) / "results.sqlite3")
            repository.save_checkpoint(
                program,
                samples,
                "local",
                "2026-11-22T10:00:00+00:00",
                machine_state={
                    "force_kn": 4.5,
                    "position_mm": 27.0,
                    "speed_mm_min": 120.0,
                },
            )

            checkpoint = repository.get_checkpoint()

        self.assertIsNotNone(checkpoint)
        self.assertIsNone(checkpoint["machine_state"])

    def test_results_repository_deletes_run_and_its_samples(self):
        program = compression_return_template()
        samples = [Sample(0.0, 0.0, 0.0, 0.0, 1, 0, "inicio", True)]
        with tempfile.TemporaryDirectory() as directory:
            repository = ResultsRepository(Path(directory) / "results.sqlite3")
            deleted_id = repository.save_run(program, samples, "local", "concluído")
            kept_id = repository.save_run(program, samples, "local", "concluído")

            deleted = repository.delete_run(deleted_id)

            self.assertTrue(deleted)
            self.assertIsNone(repository.get_run(deleted_id))
            self.assertIsNotNone(repository.get_run(kept_id))
            self.assertFalse(repository.delete_run(deleted_id))

    def test_generates_standalone_pdf_report_from_historical_run(self):
        program = compression_return_template()
        samples = [
            Sample(0.0, 0.0, 0.0, 0.0, 1, 0, "inicio", True),
            Sample(6.0, 1.25, 10.0, 10.0, 1, 1, "compressao", True),
        ]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository = ResultsRepository(root / "results.sqlite3")
            run_id = repository.save_run(program, samples, "local", "concluído")
            run = repository.get_run(run_id)
            report = root / report_filename(run)

            generate_run_report_pdf(report, run)
            content = report.read_bytes()

        self.assertTrue(content.startswith(b"%PDF-1.4"))
        self.assertIn(b"/Type /Catalog", content)
        self.assertIn(b"/Count 2", content)
        self.assertTrue(content.endswith(b"%%EOF\n"))
        self.assertGreater(len(content), 3000)

    def test_report_preview_uses_same_vector_pages_without_writing_a_file(self):
        program = compression_return_template()
        samples = [
            Sample(float(index), 0.1 * index, float(index), float(index), 1, 1, "compressao", True)
            for index in range(23)
        ]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository = ResultsRepository(root / "results.sqlite3")
            run_id = repository.save_run(program, samples, "local", "concluído")
            run = repository.get_run(run_id)

            pages = report_preview_pages(run)

            self.assertEqual([], list(root.glob("*.pdf")))

        self.assertEqual(3, len(pages))
        self.assertTrue(all(page.height > page.width for page in pages))
        preview_texts = [
            command.text
            for page in pages
            for command in page.commands
            if command.kind == "text"
        ]
        self.assertIn(f"RELATÓRIO #{run_id}", preview_texts)
        self.assertIn("Página 3 de 3", preview_texts)

    def test_report_preview_contains_test_start_and_end_datetime(self):
        program = compression_return_template()
        samples = [Sample(6.0, 1.25, 10.0, 10.0, 1, 1, "compressao", True)]
        with tempfile.TemporaryDirectory() as directory:
            repository = ResultsRepository(Path(directory) / "results.sqlite3")
            run_id = repository.save_run(
                program,
                samples,
                "local",
                "concluído",
                started_at="2026-12-06T17:00:00+00:00",
                ended_at="2026-12-06T17:00:06+00:00",
            )
            run = repository.get_run(run_id)
            pages = report_preview_pages(run)

        preview_texts = [
            command.text
            for page in pages
            for command in page.commands
            if command.kind == "text"
        ]
        self.assertIn("Início do teste", preview_texts)
        self.assertIn("Fim do teste", preview_texts)
        expected_start = datetime.fromisoformat(
            "2026-12-06T17:00:00+00:00"
        ).astimezone().strftime("%d/%m/%Y %H:%M:%S")
        expected_end = datetime.fromisoformat(
            "2026-12-06T17:00:06+00:00"
        ).astimezone().strftime("%d/%m/%Y %H:%M:%S")
        self.assertIn(expected_start, preview_texts)
        self.assertIn(expected_end, preview_texts)

    def test_report_preview_uses_selected_language(self):
        program = compression_return_template()
        samples = [Sample(6.0, 1.25, 10.0, 10.0, 1, 1, "compressao", True)]
        with tempfile.TemporaryDirectory() as directory:
            repository = ResultsRepository(Path(directory) / "results.sqlite3")
            run_id = repository.save_run(program, samples, "local", "concluído")
            run = repository.get_run(run_id)

        try:
            set_language("en")
            preview_texts = [
                command.text
                for page in report_preview_pages(run)
                for command in page.commands
                if command.kind == "text"
            ]
        finally:
            set_language("pt")

        self.assertIn("Test summary - Compression", preview_texts)
        self.assertIn("Test configuration", preview_texts)
        self.assertIn("Parameter", preview_texts)
        self.assertIn("Acquisition table - Compression", preview_texts)
        self.assertIn("Page 2 of 2", preview_texts)
        self.assertNotIn("Resumo do ensaio - Compressão", preview_texts)
        self.assertNotIn("Configuração do ensaio", preview_texts)
        self.assertNotIn("Modo", preview_texts)

    def test_summary_table_grid_is_drawn_after_alternating_row_fills(self):
        program = compression_return_template()
        samples = [Sample(6.0, 1.25, 10.0, 10.0, 1, 1, "compressao", True)]
        with tempfile.TemporaryDirectory() as directory:
            repository = ResultsRepository(Path(directory) / "results.sqlite3")
            run_id = repository.save_run(program, samples, "local", "concluído")
            run = repository.get_run(run_id)

        commands = report_preview_pages(run)[0].commands
        alternating_fills = [
            index
            for index, command in enumerate(commands)
            if command.kind == "fill_rect" and command.color == (0.96, 0.97, 0.98)
        ]
        table_vertical_lines = [
            index
            for index, command in enumerate(commands)
            if command.kind == "line"
            and command.coordinates[0] == command.coordinates[2]
            and command.coordinates[1] == 610.0
        ]

        self.assertTrue(alternating_fills)
        self.assertEqual(3, len(table_vertical_lines))
        self.assertLess(max(alternating_fills), min(table_vertical_lines))

    def test_acquisition_table_has_excel_grid_and_centered_content(self):
        program = compression_return_template()
        samples = [
            Sample(6.0, 1.25, 10.0, 10.0, 1, 1, "compressao", True),
            Sample(12.0, 2.5, 20.0, 20.0, 1, 2, "retorno", True),
        ]
        with tempfile.TemporaryDirectory() as directory:
            repository = ResultsRepository(Path(directory) / "results.sqlite3")
            run_id = repository.save_run(program, samples, "local", "concluído")
            run = repository.get_run(run_id)

        commands = report_preview_pages(run)[1].commands
        table_text = [
            command
            for command in commands
            if command.kind == "text" and 645.0 <= command.coordinates[1] <= 718.0
        ]
        centered_text = [command for command in table_text if command.align == "center"]
        vertical_lines = [
            command
            for command in commands
            if command.kind == "line"
            and command.coordinates[0] == command.coordinates[2]
            and command.coordinates[1] == 645.0
            and command.coordinates[3] == 710.0
        ]
        horizontal_lines = [
            command
            for command in commands
            if command.kind == "line"
            and command.coordinates[1] == command.coordinates[3]
            and command.coordinates[0] == 36.0
            and command.coordinates[2] == 559.0
            and 645.0 <= command.coordinates[1] <= 687.0
        ]

        self.assertEqual(24, len(centered_text))
        self.assertEqual(7, len(vertical_lines))
        self.assertEqual(3, len(horizontal_lines))
        self.assertTrue(all(command.align == "center" for command in table_text))

    def test_compression_report_uses_displacement_curve_and_compression_fields(self):
        program = compression_return_template()
        samples = [
            Sample(0.0, 0.0, 0.0, 0.0, 1, 0, "inicio", True),
            Sample(6.0, 1.25, -10.0, -10.0, 1, 1, "compressao", True),
        ]
        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory) / "compressao.pdf"
            repository = ResultsRepository(Path(directory) / "results.sqlite3")
            run_id = repository.save_run(program, samples, "local", "concluído")
            run = repository.get_run(run_id)
            generate_run_report_pdf(report, run)
            content = report.read_bytes()

        self.assertTrue(self._pdf_has_text(content, "Compressão"))
        self.assertTrue(self._pdf_has_text(content, "Curva carga × deslocamento"))
        self.assertTrue(self._pdf_has_text(content, "Aquisição"))
        self.assertFalse(self._pdf_has_text(content, "Carga-alvo"))

    def test_pin_traction_report_uses_time_curve_and_astm_fields(self):
        program = traction_pin_template()
        samples = [
            Sample(0.0, 0.0, 0.0, 0.0, 1, 1, "tracao", True),
            Sample(60.0, 2.0, 0.2, 0.2, 1, 1, "tracao", True),
        ]
        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory) / "tracao-pino.pdf"
            repository = ResultsRepository(Path(directory) / "results.sqlite3")
            run_id = repository.save_run(program, samples, "local", "concluído")
            run = repository.get_run(run_id)
            generate_run_report_pdf(report, run)
            content = report.read_bytes()

        self.assertTrue(self._pdf_has_text(content, "Tração de pino"))
        self.assertTrue(self._pdf_has_text(content, "Curva carga × tempo"))
        self.assertTrue(self._pdf_has_text(content, "ASTM F606/F606M"))
        self.assertTrue(self._pdf_has_text(content, "Carga-alvo"))
        self.assertTrue(self._pdf_has_text(content, "Tempo (s)"))

    def test_spring_traction_report_uses_spring_profile(self):
        program = traction_spring_template()
        samples = [
            Sample(0.0, 0.0, 0.0, 0.0, 1, 1, "tracao", True),
            Sample(60.0, 1.0, 2.0, 2.0, 1, 1, "tracao", True),
        ]
        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory) / "tracao-mola.pdf"
            repository = ResultsRepository(Path(directory) / "results.sqlite3")
            run_id = repository.save_run(program, samples, "local", "concluído")
            run = repository.get_run(run_id)
            generate_run_report_pdf(report, run)
            content = report.read_bytes()

        self.assertTrue(self._pdf_has_text(content, "Tração de mola"))
        self.assertTrue(self._pdf_has_text(content, "Procedimento configurável"))
        self.assertTrue(self._pdf_has_text(content, "Rigidez equivalente"))
        self.assertTrue(self._pdf_has_text(content, "Retorno automático"))


if __name__ == "__main__":
    unittest.main()
