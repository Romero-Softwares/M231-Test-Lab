import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from m231pro import i18n


class TestI18n(unittest.TestCase):
    def test_catalog_translates_and_preserves_portuguese(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            language_file = Path(temp_dir) / "ui-language.json"
            with patch.object(i18n, "PREFERRED_LANGUAGE_FILE", language_file):
                i18n.set_language("pt")
                self.assertEqual(i18n.tr("Novo"), "Novo")

                i18n.set_language("en")
                self.assertEqual(i18n.tr("Novo"), "New")
                self.assertEqual(i18n.tr("Texto não catalogado"), "Texto não catalogado")
                self.assertEqual(i18n.language_name("pt"), "Português")

                self.assertEqual(language_file.read_text(encoding="utf-8").strip(), '{\n  "language": "en"\n}')

        i18n.set_language("pt")

    def test_extended_ui_catalog_covers_dialogs_status_and_remote_labels(self) -> None:
        i18n.set_language("en")
        self.assertEqual(i18n.tr("Vincular aplicativo à estação"), "Link application to station")
        self.assertEqual(i18n.tr("Histórico permanente e relatórios de ensaios"), "Permanent history and test reports")
        self.assertEqual(
            i18n.tr("{count} aquisições · ").format(count=3),
            "3 samples · ",
        )
        self.assertEqual(i18n.tr("Tração — pino"), "Pin traction")
        i18n.set_language("pt")


if __name__ == "__main__":
    unittest.main()
