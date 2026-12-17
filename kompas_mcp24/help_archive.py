"""Readers for the installed HTML help and its context maps. All inputs are data."""

from collections import defaultdict
from contextlib import closing
from html import unescape
from html.parser import HTMLParser
import json
from pathlib import PurePosixPath
import posixpath
import re
import sqlite3
from urllib.parse import parse_qs, unquote, urlsplit
from zipfile import BadZipFile, ZipFile


HTML_SUFFIXES = (".html", ".htm")
FRAME_PAGES = {"_hmpermalink.html", "_svgicons.html", "hmcontent.html", "hmftsearch.html", "hmkwindex.html"}
QUOTED = r'"(?:\\.|[^"\\])*"'
TOC_NODE = re.compile(
    rf"\{{\s*tp:\s*{QUOTED},\s*bs:\s*(\d+),\s*lv:\s*(\d+),\s*cp:\s*({QUOTED}),\s*hf:\s*({QUOTED})"
)
IDS = re.compile(rf'hmContextIds\["(\d+)"\]\s*=\s*({QUOTED})')
TAG = re.compile(r"<[^>]+>")
ANCHOR = re.compile(r'<a\b[^>]*\b(?:id|name)\s*=\s*["\']([^"\']+)["\']', re.I)
LINK = re.compile(r'<a\b[^>]*\bhref\s*=\s*["\']([^"\']+)["\'][^>]*>(.*?)</a>', re.I | re.S)
BOLD = re.compile(r'<(?:b|strong|i)\b[^>]*>(.*?)</(?:b|strong|i)>|'
                  r'<span\b[^>]*(?:font-weight:\s*(?:bold|700)|f_panel_prop)[^>]*>(.*?)</span>', re.I | re.S)
BLOCK = re.compile(r"<(?:p|li|h[1-6])\b[^>]*>(.*?)</(?:p|li|h[1-6])>", re.I | re.S)
X5_BLOCK = re.compile(r"<div\b[^>]*>((?:(?!</?div\b).)*?)</div>", re.I | re.S)
TABLE = re.compile(r"<table\b[^>]*>(.*?)</table>", re.I | re.S)
ROW = re.compile(r"<tr\b[^>]*>(.*?)</tr>", re.I | re.S)
CELL = re.compile(r"<(?:td|th)\b[^>]*>(.*?)</(?:td|th)>", re.I | re.S)
INERT = re.compile(r"<!--.*?-->|<(script|style)\b[^>]*>.*?</\1>", re.I | re.S)
BLOCK_BREAK = re.compile(r"</?(?:p|li|td|tr|br|h[1-6]|div|ul|ol)\b[^>]*>", re.I)
PARAMETER_CUE = re.compile(r"\b(?:пол[еяюь]|групп[аыеу]|секци[яию]|кнопк[аиеу]|"
                           r"переключател[ьяе]|список|списк[аеоу]|опци[яию]|флаж(?:ок|ка|ке))\b", re.I)
COMMAND_CUE = r'\bкоманд[ауыеой]{1,2}(?:\s+меню)?\s+[«"]?'


def text(html):
    return " ".join(unescape(TAG.sub("", BLOCK_BREAK.sub(" ", html))).split())


def folded(value):
    return " ".join(value.casefold().replace("ё", "е").split())


def labels(html):
    return list(dict.fromkeys(value for match in BOLD.finditer(html)
                              if (value := text(match[1] or match[2] or ""))))


def decode(data):
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", errors="replace")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1251", errors="replace")


def excerpt(value, size):
    if len(value) <= size:
        return value
    return value[:size - 1].rsplit(" ", 1)[0] + "…"


def condition(description):
    for pattern in (
        r"(?:Присутствует|Доступн[аоы]?|Появляется)[^.!?]{0,48}?\s(если|при)\s([^.!?]{4,168})",
        r"^(При [^,.:!?]{5,110}),",
    ):
        match = re.search(pattern, description, re.I)
        if match:
            return excerpt(" ".join(match.groups()).strip(), 140)
    return None


def target(href, directory=""):
    """Resolve an archive-relative link, including legacy ?anchor= references."""
    try:
        url = urlsplit(unescape(href))
    except ValueError:
        return "", ""
    if url.scheme or url.netloc:
        return "", ""
    name = unquote(url.path).replace("\\", "/")
    if not name:
        return "", ""
    name = (name.lstrip("/") if name.startswith("/") else posixpath.join(directory, name))
    anchor = unquote(url.fragment) or parse_qs(url.query).get("anchor", [""])[0]
    return posixpath.normpath(name).casefold(), anchor


class X5Menu(HTMLParser):
    """Read the first published menu on the index page of a Website X5 manual."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.depth = 0
        self.finished = False
        self.stack = []
        self.nodes = []
        self.label = None

    def handle_starttag(self, tag, attrs):
        if self.finished:
            return
        attrs = dict(attrs)
        classes = attrs.get("class", "").split()
        if tag == "ul":
            if self.depth or "menu-mobile-animated" in classes:
                self.depth += 1
        if not self.depth:
            return
        if tag == "li" and ({"imLevel", "imPage"} & set(classes)):
            self.stack.append(None)
        if tag == "a" and "label" in classes and self.stack and self.stack[-1] is None:
            self.label = attrs.get("href", ""), []

    def handle_data(self, data):
        if self.label is not None:
            self.label[1].append(data)

    def handle_endtag(self, tag):
        if tag == "ul" and self.depth:
            self.depth -= 1
            self.finished = not self.depth
        if tag == "li" and self.stack:
            self.stack.pop()
        if tag == "a" and self.label is not None:
            href, chunks = self.label
            self.label = None
            name, anchor = target(href)
            if name:
                node = [f"x5-{len(self.nodes)}", len(self.stack), text("".join(chunks)), name, anchor]
                self.stack[-1] = node
                self.nodes.append(node)


def tables(html, anchor):
    """Read named control rows and consecutive option rows from authored tables."""
    for table in TABLE.finditer(html):
        rows = [[cell[1] for cell in CELL.finditer(row[1])] for row in ROW.finditer(table[1])]
        header = [folded(text(cell)) for cell in (rows[0] if rows else [])]
        if not (any(value in {"элемент", "параметр", "элемент управления", "наименование"} for value in header)
                and any("описание" in value for value in header)):
            continue
        nearest = list(ANCHOR.finditer(html, 0, table.start()))
        source_anchor = anchor if anchor else (nearest[-1][1] if nearest else "")
        entry = None
        for cells in rows[1:]:
            if len(cells) < 2:
                continue
            name, description = text(cells[-2]), text(cells[-1])
            if not description:
                continue
            if name and len(name) <= 90:
                entry = {"name": name, "description": excerpt(description, 145),
                         "options": [], "anchor": source_anchor, "evidence": "table"}
                if re.search(r"(?:,\s*|\()\s*мм(?:\)|$)", name, re.I):
                    entry["unit"] = {"documented": "мм"}
                if visible_when := condition(description):
                    entry["visible_when"] = visible_when
                if re.search(r"следующ\w+\s+(?:вариант|тип)\w*:", description, re.I):
                    entry["options"] = [value.strip(" ,.·•") for value in description.split("•")[1:11]
                                        if 0 < len(value.strip(" ,.·•")) <= 65]
                yield entry
            elif entry and not name:
                candidate = labels(cells[-1])
                if candidate and len(candidate[0]) <= 60 and description.startswith(candidate[0]):
                    if len(entry["options"]) < 10:
                        option = candidate[0]
                        if option not in entry["options"]:
                            entry["options"].append(option)


def prose_parameters(blocks, anchor):
    """Return short descriptions of fields explicitly marked up in the help."""
    for index, (raw, value) in enumerate(blocks):
        marked = labels(raw)
        line = re.sub(r"^[\s•·-]*(?:\d+\.\s*)?", "", value)
        prefix = re.split(r"\s+[—–-]\s+", line, maxsplit=1)
        label_list = {part.strip() for part in prefix[0].split(",")} if len(prefix) == 2 else set()
        for name in marked:
            if len(name) > 72 or name in {"Создать объект", "Завершить", "Панель параметров"}:
                continue
            explicit = name in label_list
            if not explicit and not re.search(rf"{PARAMETER_CUE.pattern}\s+[«\"]?{re.escape(name)}(?!\w)",
                                              value, re.I):
                continue
            description = prefix[1] if explicit else value
            options = []
            if description.endswith(":") and re.search(r"групп\w+|вариант\w+|кнопк\w+", description, re.I):
                for raw_option, option_line in blocks[index + 1:index + 9]:
                    option = labels(raw_option)
                    if not option or option_line.strip(" •·,.") != option[0]:
                        break
                    options.append(option[0])
            entry = {"name": name, "description": excerpt(description, 145),
                     "options": options, "anchor": anchor, "evidence": "instructions"}
            if visible_when := condition(description):
                entry["visible_when"] = visible_when
            yield entry


def topic_markup(data):
    raw = decode(data)
    title = re.search(r"<title\b[^>]*>(.*?)</title>", raw, re.I | re.S)
    title = text(title[1]) if title else ""
    match = re.search(r'id=["\']hmpagebody_scroller["\'][^>]*>', raw)
    if match:
        raw = raw[match.end():].split("<!-- hmpagebody_scroller -->", 1)[0]
    else:
        match = re.search(r"<main\b[^>]*>", raw, re.I)
        if match:
            raw = raw[match.end():].split("</main>", 1)[0]
        else:
            match = re.search(r"<body\b[^>]*>", raw, re.I)
            if match:
                raw = raw[match.end():]
    return title, INERT.sub("", raw)


def route_command(route):
    return re.split(r"\s+[—→–]\s+", route)[-1].split(":")[-1].strip(" «»\"")


def analyze_topic(raw, name):
    anchors = [m[1] for m in ANCHOR.finditer(raw)]
    anchor = next((item for item in anchors if not re.match(r"^[a-z]{1,3}\d+$", item, re.I)), "")
    directory = posixpath.dirname(name)
    links = []
    for match in LINK.finditer(raw):
        member, fragment = target(match[1], directory)
        if member.endswith(HTML_SUFFIXES):
            links.append([member, fragment, text(match[2])])
    blocks = [(match[1], value) for match in BLOCK.finditer(raw) if (value := text(match[1]))]
    if not blocks:
        blocks = [(match[1], value) for match in X5_BLOCK.finditer(raw) if (value := text(match[1]))]
    body = text(raw)
    launches = []
    declared = set()
    for source, line in blocks:
        compact = line.lstrip("• ").strip()
        if re.search(r"^(Инструментальн(?:ая|ой) (?:область|панель)|Главное меню)\b", compact, re.I):
            if len(compact) <= 235:
                launches.append(compact)
        elif re.search(r"^(?:Черчение|Твердотельное моделирование|Листовое моделирование|"
                       r"Сборка|Поверхностное моделирование|Приложения)\s+[—→]", compact):
            launches.append(compact)
        if re.search(r"\bкоманд[ауыеой]{1,2}\b", compact, re.I):
            for label in labels(source):
                if len(label) <= 90 and re.search(rf"{COMMAND_CUE}{re.escape(label)}(?!\w)",
                                                  compact, re.I):
                    declared.add(label)
    fields = {}
    for field in list(tables(raw, anchor)) + list(prose_parameters(blocks, anchor)):
        fields.setdefault(folded(field["name"]), field)
    return {"body": body, "anchor": anchor, "links": links,
            "launch_paths": list(dict.fromkeys(launches))[:64],
            "declared": sorted(declared), "fields": list(fields.values())}


def command_variants(raw, name, item):
    """A single article can contain several commands, each with its own help anchor."""
    named = {folded(value): value for value in (*item["declared"], *map(route_command, item["launch_paths"]))
             if value and not value.endswith(":")}
    if not named.keys() - {folded(item["title"])}:
        return []
    context_anchors = {anchor.casefold() for _, anchor, _ in item["ids"] if anchor}
    if not context_anchors:
        return []
    markers = [match for match in ANCHOR.finditer(raw) if match[1].casefold() in context_anchors]
    variants = {}
    for index, marker in enumerate(markers):
        until = markers[index + 1].start() if index + 1 < len(markers) else len(raw)
        section = analyze_topic(raw[marker.start():until], name)
        candidates = {folded(route_command(route)) for route in section["launch_paths"] if route}
        candidates &= named.keys()
        if len(candidates) != 1:
            continue
        title_key = next(iter(candidates))
        if title_key in variants:
            continue
        anchor = marker[1]
        section.update(title=named[title_key], anchor=anchor,
                       ids=[row for row in item["ids"] if row[1].casefold() == anchor.casefold()])
        variants[title_key] = section
    return list(variants.values())


def read_archive(path):
    issues = []
    with ZipFile(path) as archive:
        members = {item.filename.casefold(): item for item in archive.infolist() if not item.is_dir()}
        topics = {}
        counts = {"pages_read": 0, "frame_pages": 0, "unreadable_pages": 0}
        for name, item in sorted(members.items()):
            if not name.endswith(HTML_SUFFIXES):
                continue
            try:
                data = archive.read(item)
            except (OSError, RuntimeError, ValueError, BadZipFile) as exc:
                counts["unreadable_pages"] += 1
                issues.append(f"{item.filename}: {type(exc).__name__}")
                continue
            counts["pages_read"] += 1
            if PurePosixPath(name).name in FRAME_PAGES:
                counts["frame_pages"] += 1
                continue
            title, raw = topic_markup(data)
            topics[name] = {"title": title, "member": item.filename, **analyze_topic(raw, name)}

        tree = []
        id_records = []
        for name, item in sorted(members.items()):
            if name.endswith(("js/hmcontent.js", "js/hmcontextids.js")):
                html_root = posixpath.dirname(posixpath.dirname(name))
                js = decode(archive.read(item))
                if name.endswith("/hmcontent.js"):
                    for index, level, caption, href in TOC_NODE.findall(js):
                        member, anchor = target(json.loads(href), html_root)
                        tree.append([f"hm-{html_root}-{index}", int(level), text(json.loads(caption)), member, anchor])
                else:
                    id_records.extend((int(i), json.loads(href), "web", html_root) for i, href in IDS.findall(js))
        if not tree:
            for name in sorted(name for name in topics if PurePosixPath(name).name == "index.html"):
                menu = X5Menu()
                menu.feed(decode(archive.read(members[name])))
                directory = posixpath.dirname(name)
                tree.extend([f"{index}-{directory}", level, title, posixpath.join(directory, href), anchor]
                            for index, level, title, href, anchor in menu.nodes)
    db = path.with_name("pages.db")
    if db.is_file():
        try:
            with closing(sqlite3.connect(db.as_uri() + "?mode=ro&immutable=1", uri=True)) as conn:
                id_records.extend((int(i), href, "installed", "") for i, href in
                                  conn.execute("SELECT Id, Page FROM Page WHERE Page IS NOT NULL"))
        except (OSError, ValueError, sqlite3.Error) as exc:
            issues.append(f"{db.name}: {type(exc).__name__}")
    ids = defaultdict(set)
    unresolved = set()
    for value, href, source, directory in id_records:
        member, anchor = target(href, directory)
        if member in topics:
            ids[member].add((value, anchor, source))
        else:
            unresolved.add((value, href, source))
    with ZipFile(path) as archive:
        for name, item in topics.items():
            item["ids"] = sorted(ids[name])
            if item["ids"] and any(anchor for _, anchor, _ in item["ids"]) and item["launch_paths"]:
                _, raw = topic_markup(archive.read(members[name]))
                item["variants"] = command_variants(raw, name, item)
    counts["indexed_pages"] = len(topics)
    counts["resolved_id_rows"] = sum(len(rows) for rows in ids.values())
    counts["unresolved_id_rows"] = len(unresolved)
    counts["toc_nodes"] = len(tree)
    return {"topics": topics, "tree": tree, "counts": counts, "issues": issues}
