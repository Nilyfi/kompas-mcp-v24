import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from kompas_mcp24 import command_catalog
from kompas_mcp24.command_catalog import CommandCatalog, discover_archives
from kompas_mcp24.legacy_help import find_extractor


def write_help(path, label="Знак испытания"):
    with ZipFile(path, "w") as archive:
        archive.writestr("nested/js/hmcontent.js", """
        hmLoadTOC({items:[
          {tp:"topiclink",bs:1,lv:1,cp:"Черчение",hf:"drawing.html",items:[
            {tp:"topiclink",bs:2,lv:2,cp:"Обозначения",hf:"signs.html",items:[
              {tp:"topiclink",bs:3,lv:3,cp:"Испытание",hf:"command.html",items:[
                {tp:"topiclink",bs:4,lv:4,cp:"Параметры",hf:"parameters.html",items:[]}
              ]},
              {tp:"topiclink",bs:5,lv:3,cp:"Панель примеров",hf:"panel.html",items:[]}
            ]}
          ]}
        ]})
        """)
        archive.writestr("nested/js/hmcontextids.js",
                         'hmContextIds["42"]="command.html#launch";')
        for name, title, body in (
            ("drawing", "Черчение", ""),
            ("signs", "Обозначения", ""),
            ("command", label, f'''
                <a id="launch"></a>
                <p>Для создания знака служит команда <b>{label}</b>.</p>
                <p>Инструментальная область: Черчение — Обозначения — {label}</p>
                <a href="parameters.html#controls">Параметры знака</a>
                <script>ignored_code</script>
            '''),
            ("parameters", "Параметры знака", '''
                <a id="controls"></a><table>
                <tr><th>Элемент</th><th>Описание</th></tr>
                <tr><td>Полка</td><td>При наличии выноски выберите направление:</td></tr>
                <tr><td></td><td><b>Вправо</b>,</td></tr>
                <tr><td></td><td><b>Влево</b>.</td></tr>
                </table>
            '''),
            ("panel", "Панель примеров", ""),
            ("orphan", "Вне оглавления", "<p>Редкое название опоры</p>"),
        ):
            archive.writestr(f"nested/{name}.html", f"<title>{title}</title><body>{body}</body>")


class PortableCatalogTests(unittest.TestCase):
    def test_nested_toc_context_ids_panel_and_parameter_links(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "fixture.zip"
            write_help(archive)
            with closing(sqlite3.connect(root / "pages.db")) as pages, pages:
                pages.execute("CREATE TABLE Page(Id INTEGER, Page TEXT)")
                pages.execute("INSERT INTO Page VALUES (43, 'NESTED/COMMAND.HTML?anchor=launch')")
            catalog = CommandCatalog([archive], cache_dir=root / "cache")
            sections = catalog.query("sections", section="Черчение")["items"]
            section_id = next(row["section_id"] for row in sections if row["title"] == "Обозначения")
            first = catalog.query("list", section=section_id, limit=1)
            second = catalog.query("list", section=section_id, offset=first["next_offset"])
            self.assertEqual(first["total"], len(first["items"]) + len(second["items"]))
            self.assertTrue(any(row["kind"] == "panel" for row in second["items"]))
            tool_id = catalog.query("search", "Знак испытания")["items"][0]["tool_id"]
            card = catalog.query("describe", tool_id=tool_id)
            self.assertEqual(card["kind"], "application_command")
            self.assertEqual(card["help_ids"], [42, 43])
            self.assertEqual(card["source"]["anchor"], "launch")
            shelf = next(field for field in card["parameters"] if field["name"] == "Полка")
            self.assertEqual(shelf["options"], ["Вправо", "Влево"])
            self.assertEqual(shelf["source"]["anchor"], "controls")
            self.assertTrue(catalog.query("search", "Редкое название опоры")["items"])
            self.assertFalse(catalog.query("search", "ignored_code")["items"])
            field_page = catalog.query("help", "parameters", tool_id=tool_id)
            self.assertEqual(field_page["total"], card["parameter_count"])
            related = catalog.query("help", "related", tool_id=tool_id)
            self.assertEqual(related["total"], card["related_count"])
            linked_id = related["items"][0]["tool_id"]
            linked_help = catalog.query("help", tool_id=linked_id)
            self.assertIn("Полка", linked_help["items"][0]["text"])
            self.assertEqual(linked_help["source"]["member"], "nested/parameters.html")

    def test_help_text_paginates_with_bounded_chunks(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "long.zip"
            paragraphs = [f"Наблюдение {index:03d}." for index in range(300)]
            with ZipFile(archive, "w") as data:
                data.writestr("info.html", "<title>Длинная статья</title><body>" +
                              "".join(f"<p>{line}</p>" for line in paragraphs) + "</body>")
            catalog = CommandCatalog(archive, cache_dir=Path(tmp) / "cache")
            tool_id = catalog.query("search", "Длинная статья")["items"][0]["tool_id"]
            offset = 0
            chunks = []
            while offset is not None:
                page = catalog.query("help", tool_id=tool_id, offset=offset)
                self.assertLessEqual(len(page["items"]), 3)
                for item in page["items"]:
                    self.assertLessEqual(len(item["text"]), 700)
                    self.assertEqual(item["source"]["member"], "info.html")
                    chunks.append(item["text"])
                offset = page["next_offset"]
            self.assertEqual(" ".join(chunks), " ".join(paragraphs))

    def test_cache_reopens_and_archive_replacement_invalidates_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "fixture.zip"
            cache = root / "cache"
            write_help(archive)
            first = CommandCatalog([archive], cache_dir=cache)
            before = first.query("search", "Знак испытания")
            self.assertEqual(CommandCatalog([archive], cache_dir=cache).query("search", "Знак испытания"), before)
            moved = archive.with_name("replacement.zip")
            write_help(moved, label="Новый штамп")
            original_stat = archive.stat()
            os.utime(moved, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
            moved.replace(archive)
            self.assertEqual(first.query("search", "Новый штамп")["items"][0]["title"], "Новый штамп")
            self.assertFalse(first.query("search", "Знак испытания")["items"])

    def test_following_pages_reuse_ranking_but_filters_have_their_own_results(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "fixture.zip"
            write_help(archive)
            catalog = CommandCatalog(archive, cache_dir=root / "cache")
            first = catalog.query("search", "Черчение", limit=1)
            self.assertIsNotNone(first["next_offset"])
            with patch("kompas_mcp24.command_catalog._rank", side_effect=AssertionError("Repeated scan")):
                rest = catalog.query("search", "  ЧЕРЧЕНИЕ  ", offset=first["next_offset"])
            self.assertEqual(first["total"], 1 + len(rest["items"]))
            self.assertNotIn(first["items"][0], rest["items"])
            panels = catalog.query("search", "Черчение", kind="panel")
            self.assertEqual([row["kind"] for row in panels["items"]], ["panel"])
            self.assertEqual(catalog.query("search", "Черчение", section="missing")["total"], 0)

    def test_direct_core_lookup_defers_applications_then_reuses_only_an_unchanged_zip(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Help").mkdir()
            main, application = root / "Help" / "KOMPAS_ru-RU.zip", root / "fixture.zip"
            write_help(main)
            write_help(application, "Штамп приложения")
            tool_id = "kompas_ru-ru:nested/command.html"
            with patch.object(command_catalog, "discover_archives", return_value=(main, application)), \
                    patch.object(command_catalog, "_index", wraps=command_catalog._index) as calls:
                catalog = CommandCatalog(cache_dir=root / "cache")
                self.assertEqual(catalog.query("describe", tool_id=tool_id)["title"], "Знак испытания")
                self.assertEqual(calls.call_count, 1)
                self.assertEqual(catalog.query("stats")["zip_indexed"], 2)
                self.assertEqual(calls.call_count, 2)
                self.assertEqual(catalog.query("search", "Штамп приложения")["items"][0]["title"], "Штамп приложения")
                catalog.query("help", tool_id=tool_id)
                self.assertEqual(calls.call_count, 2)
                second = CommandCatalog(cache_dir=root / "cache")
                second.query("describe", tool_id=tool_id)
                write_help(main, "Обновлённая команда")
                self.assertEqual(second.query("search", "Обновлённая команда")["items"][0]["title"],
                                 "Обновлённая команда")


@unittest.skipUnless(discover_archives(), "КОМПАС-3D v24 help ZIPs are not installed")
class InstalledCatalogTests(unittest.TestCase):
    def test_full_corpus_and_detail_element(self):
        catalog = CommandCatalog()
        stats = catalog.query("stats")
        self.assertGreater(stats["pages_read"], 3200)
        self.assertGreater(stats["sections"], 200)
        self.assertGreater(stats["kinds"]["command"], 400)
        matches = catalog.query("search", "Выносной элемент", kind="command")["items"]
        exact = [row for row in matches if row["title"] == "Выносной элемент"]
        self.assertEqual(len(exact), 2)
        annotation = catalog.query("search", "Выносной элемент", section="Обозначения")["items"][0]
        self.assertEqual(annotation["source"]["member"], "cm_remote_element.html")
        card = catalog.query("describe", tool_id=annotation["tool_id"])
        fields = {field["name"]: field for field in card["parameters"]}
        self.assertTrue({"Центр контура", "Форма контура", "Параметр окружности", "Диаметр",
                         "Радиус", "Текст", "Автосортировка", "Полка"} <= fields.keys())
        self.assertEqual(fields["Полка"]["options"], ["Вправо", "Влево", "Вверх", "Вниз"])
        self.assertIn("Ctrl", fields["Полка"]["description"])
        self.assertEqual(fields["Диаметр"]["unit"]["default"], "мм")
        self.assertIn(71423, card["help_ids"])
        self.assertTrue(any(row["kind"] == "application_command" for row in
                            catalog.query("search", "Отверстие простое")["items"]))
        force = catalog.query("search", "APM FEM Сила", kind="application_command")["items"][0]
        fields = catalog.query("describe", tool_id=force["tool_id"])["parameters"]
        self.assertTrue({"Компонента X", "Компонента Y", "Компонента Z"} <=
                        {field["name"] for field in fields})

    def test_command_variants_use_their_own_help_anchors(self):
        catalog = CommandCatalog()
        for query, anchor, help_id in (
            ("Отрезок", "otr_dve_tochki", 71355),
            ("Окружность", "okr_po_centru_i_tochke", 71356),
            ("Обозначение узла в сечении", "signnode_section", 71543),
            ("Линия сложного разреза/сечения", "mult_sec_line", 71498),
        ):
            with self.subTest(query=query):
                row = catalog.query("search", query, kind="command")["items"][0]
                self.assertEqual(row["title"], query)
                self.assertEqual(row["source"]["anchor"], anchor)
                card = catalog.query("describe", tool_id=row["tool_id"])
                self.assertIn(help_id, card["help_ids"])
                self.assertTrue(any(path.endswith(" — " + query) for path in card["launch_paths"]))

    def test_chm_link_fallback_without_extractor(self):
        root = discover_archives()[0].parent.parent
        archive = root / "Libs" / "KPos" / "kPos.chm"
        if not archive.is_file():
            self.skipTest("На этой установке нет приложения авторасстановки позиций.")
        with patch("kompas_mcp24.command_catalog.find_extractor", return_value=None):
            catalog = CommandCatalog([archive])
            row = catalog.query("search", "Авторасстановка позиций")["items"][0]
            card = catalog.query("describe", tool_id=row["tool_id"])
            self.assertEqual(card["parameter_status"], "legacy_help_only")
            self.assertTrue(card["source"]["help_uri"].endswith("kPos.chm::/info.htm"))
            self.assertEqual(catalog.query("stats")["legacy_chm"]["html_pages_indexed"], 0)

    @unittest.skipUnless(find_extractor(), "Нет поддерживаемого локального 7-Zip")
    def test_indexed_chm_application_topics_and_parameters(self):
        root = discover_archives()[0].parent.parent
        archive = root / "Libs" / "KPos" / "kPos.chm"
        if not archive.is_file():
            self.skipTest("На этой установке нет приложения авторасстановки позиций.")
        catalog = CommandCatalog([archive])
        stats = catalog.query("stats")["legacy_chm"]
        self.assertEqual(stats["html_pages_indexed"], stats["html_members_in_directory"])
        rows = catalog.query("search", "Авторасстановка позиций в графических документах",
                             kind="application_command")["items"]
        card = catalog.query("describe", tool_id=rows[0]["tool_id"])
        self.assertEqual(card["source"]["member"], "/info2D.htm")
        self.assertIn("2d", card["contexts"])
        self.assertTrue(any(field["source"]["member"] == "/param2D.htm" for field in card["parameters"]))
