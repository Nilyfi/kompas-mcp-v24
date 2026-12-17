import tempfile
import unittest
import zipfile
from pathlib import Path

from kompas_mcp24.navigator import Navigator


class NavigatorTests(unittest.TestCase):
    def test_hatch_card_distinguishes_holes_and_uses_v24_source(self):
        result = Navigator().search("Как заштриховать местный разрез, чтобы канавка осталась пустой?")
        card = result["cards"][0]
        self.assertEqual(card["operation"], "hatch")
        self.assertIn("Для линии обрыва", str(card))
        self.assertIn("help.ascon.ru/KOMPAS/24/", str(card))
        self.assertNotEqual(card["status"], "verified")

    def test_local_help_is_optional_and_html_stays_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "help.zip"
            with zipfile.ZipFile(archive, "w") as z:
                z.writestr("unique.html", "<html><title>Фиктивная команда</title><p>Искусственный пример.</p><script>xyz</script></html>")
            response = Navigator([archive]).search("фиктивная команда")
            self.assertEqual(response["articles"][0]["member"], "unique.html")
            self.assertNotIn("xyz", response["articles"][0]["excerpt"])
