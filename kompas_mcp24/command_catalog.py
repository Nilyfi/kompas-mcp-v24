"""Local, read-only command discovery from the KOMPAS-3D v24 help."""

from collections import Counter, defaultdict
from contextlib import suppress
from functools import lru_cache
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
from struct import error as StructError
from subprocess import SubprocessError
import tempfile
from threading import RLock
from urllib.parse import quote
from zipfile import BadZipFile, ZipFile

from .common import CadError
from . import detail_element_help
from .help_archive import excerpt, folded, read_archive, route_command, target
from .legacy_help import extract_help, find_extractor, manual_ref, read_manual


HELP = "https://help.ascon.ru/KOMPAS/24/ru-RU/"
CACHE_VERSION = 5
MAX_PAGE_SIZE = 50
HELP_CHUNK_SIZE = 700
HELP_LIMITS = {"text": 3, "parameters": 8, "related": 10}
KINDS = {"command", "application_command", "panel", "article"}


def _install_roots():
    program_folders = (os.environ.get("ProgramFiles"), os.environ.get("ProgramW6432"),
                       os.environ.get("ProgramFiles(x86)"))
    roots = []
    if os.name == "nt":
        import winreg

        with suppress(OSError):
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\ASCON\KOMPAS-3D\24",
                                access=winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as key:
                install_path, _ = winreg.QueryValueEx(key, "InstallPath")
                roots.append(Path(os.path.expandvars(install_path)))
    roots.extend(Path(folder) / "ASCON" / "KOMPAS-3D v24" for folder in program_folders if folder)
    return tuple(dict.fromkeys(roots))


def _help_zips(root):
    return sorted(root.rglob("*_ru-RU.zip"), key=lambda path: (
        path.name.casefold() != "kompas_ru-ru.zip", str(path).casefold()
    ))


def discover_archives():
    """Find the main and application ZIP help shipped with v24."""
    for root in _install_roots():
        if (root / "Help" / "KOMPAS_ru-RU.zip").is_file():
            return tuple(_help_zips(root))
    return ()


def _default_cache_directory():
    local = os.environ.get("LOCALAPPDATA")
    if local:
        directory = Path(local)
    elif os.name == "nt" and (Path.home() / "AppData" / "Local").is_dir():
        directory = Path.home() / "AppData" / "Local"
    else:
        directory = Path.home() / ".cache"
    return directory / "kompas-mcp-v24" / "help-catalog"


def _stamp(path):
    try:
        info = path.stat()
    except OSError:
        return None
    return info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino


def _fingerprint(path):
    digest = hashlib.sha256()
    with ZipFile(path) as archive:
        for item in archive.infolist():
            record = (item.filename, item.CRC, item.file_size)
            digest.update(json.dumps(record).encode("ascii"))
    db = path.with_name("pages.db")
    if db.is_file():
        digest.update(db.read_bytes())
    return digest.hexdigest()


def _index(path, cache_dir, extractor=None, manual=None):
    if extractor is None:
        fingerprint = _fingerprint(path)
    else:
        with path.open("rb") as source:
            fingerprint = hashlib.file_digest(source, "sha256").hexdigest()
    cache_key = hashlib.sha256(str(path).casefold().encode("utf-8")).hexdigest()[:24]
    cache = cache_dir / f"{cache_key}.json.gz"
    try:
        with gzip.open(cache, "rt", encoding="utf-8") as stream:
            cached = json.load(stream)
        if cached["version"] == CACHE_VERSION and cached["fingerprint"] == fingerprint:
            return cached["index"]
    except (OSError, ValueError, KeyError, EOFError, TypeError):
        pass
    index = read_archive(path) if extractor is None else extract_help(path, extractor, manual)
    temporary = None
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=cache_dir, suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            with gzip.open(stream, "wt", encoding="utf-8", compresslevel=3) as payload:
                json.dump({"version": CACHE_VERSION, "fingerprint": fingerprint, "index": index},
                          payload, ensure_ascii=False, separators=(",", ":"))
        temporary.replace(cache)
    except OSError:
        # A read-only profile can still query a catalog during this server run.
        pass
    finally:
        if temporary is not None:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)
    return index


def _kind(topic, title, is_main, reference_only=False):
    name = Path(topic["member"]).stem.casefold()
    title_key = folded(title)
    if name.startswith("itb_") or re.match(r"^панел[ьи]\b", title_key):
        return "panel", "panel_title_or_help_topic"
    if reference_only:
        return "article", "help_topic"
    if any(folded(route_command(route)) == title_key for route in topic["launch_paths"]):
        evidence = "launch_path"
    elif any(folded(label) == title_key for label in topic["declared"]):
        evidence = "named_command"
    elif (not is_main and topic.get("ids") and "порядок действий" in folded(topic["body"])
          and len(topic["declared"]) == 1):
        evidence = "application_context_and_instructions"
    elif (not is_main and folded(topic["title"]).startswith("общие сведения о команде ")
          and "для вызова команды" in folded(topic["body"]) and topic["declared"]):
        evidence = "application_command_instructions"
    elif ("-ribbon_" in name or name.endswith("_command_help")) and not is_main:
        evidence = "application_help_topic"
    elif name.startswith("cm_") and topic["ids"] and re.search(
        r"\b(?:порядок действий|вызовите команду|вызов команды|служит команда|команда позволяет|"
        r"команда предназначена|для (?:вызова|запуска) команды)\b", folded(topic["body"])
    ):
        evidence = "context_and_instructions"
    else:
        return "article", "help_topic"
    return ("command" if is_main else "application_command"), evidence


def _contexts(paths, routes, member, body, is_main):
    path = folded(" ".join([*paths, *routes]))
    contexts = set()
    if "черчение" in path or re.search(r"\bграфическ\w+ документ", path):
        contexts.add("2d")
    if any(value in path for value in ("трехмерное моделирование", "твердотельное моделирование",
                                       "листовое моделирование", "поверхностное моделирование")) \
            or Path(member).stem.endswith("_3d"):
        contexts.add("3d")
    if re.search(r"\bсборк(?:а|и|у|е|ах)\b|\bсборочн\w+ модел", path):
        contexts.update(("3d", "assembly"))
    if "эскиз" in path:
        contexts.add("sketch")
    if not contexts and not is_main:
        beginning = folded(body[:850])
        if re.search(r"\b(?:3d|трехмерн\w+ модел\w+)\b", beginning):
            contexts.add("3d")
        if "в сборке" in beginning or "детали или сборке" in beginning:
            contexts.update(("3d", "assembly"))
    return sorted(contexts)


def _roots(archives):
    for item in archives:
        path = Path(item).expanduser().resolve()
        if path.is_dir():
            yield from sorted(path.rglob("*.zip"))
            yield from sorted(path.rglob("*.chm"))
        else:
            yield path


def _page(items, offset, limit):
    count = len(items)
    return {"items": items[offset:offset + limit], "total": count, "offset": offset, "limit": limit,
            "next_offset": offset + limit if offset + limit < count else None}


def _words(value):
    return re.findall(r"[\w-]+", folded(value))


def _chunks(text):
    start = 0
    while start < len(text):
        end = min(start + HELP_CHUNK_SIZE, len(text))
        if end < len(text) and text[end] != " ":
            split = text.rfind(" ", start, end)
            if split > start:
                end = split
        yield text[start:end]
        start = end + (end < len(text) and text[end] == " ")


def _rank(query, words, entry):
    title = entry["title_key"]
    # Only give this preference to explicitly mapped help IDs. A matching
    # caption in another archive is not evidence that a writer exists.
    if query in entry.get("preferred_names", ()):
        return 1100
    if query == title:
        return 1000
    in_name = True
    for word in words:
        if word not in entry["name_index"]:
            if word not in entry["body_index"]:
                return 0
            in_name = False
    title_hits = sum(word in title for word in words)
    if in_name:
        return 600 + (100 if query in title else 0) + title_hits + (10 if "preferred_names" in entry else 0)
    return 100 + title_hits * 12 + (35 if query in entry["body_index"] else 0)


class CommandCatalog:
    """Lazy offline index. Explicit ZIPs or a directory override installed discovery."""

    def __init__(self, archives=None, *, cache_dir=None, preferred_ids=()):
        if isinstance(archives, (str, os.PathLike)):
            archives = (archives,)
        self._archives = tuple(archives or ())
        self._cache_dir = Path(cache_dir) if cache_dir is not None else _default_cache_directory()
        self._lock = RLock()
        self._stamp = None
        self._paths = None
        self._preferred_ids = frozenset(preferred_ids)
        # A page or filter change should not rerun a full-text scan. Store
        # references to immutable index rows only, never workflow capabilities.
        self._search = lru_cache(maxsize=24)(self._ranked_rows)

    def _ensure_index(self, *, main_only=False):
        if self._paths is None:
            if self._archives:
                self._paths = tuple(dict.fromkeys(_roots(self._archives)))
            else:
                archives = discover_archives()
                root = archives[0].parent.parent if archives else None
                manuals = sorted(root.rglob("*.chm")) if root is not None else []
                self._paths = (*archives, *manuals)
        paths = self._paths
        # A known core tool ID needs just the installed KOMPAS ZIP. On a
        # later search extend this index to applications, keeping the core
        # only if its ZIP and pages.db still have the same identity.
        if (main_only and not self._archives and paths and paths[0].name.casefold() == "kompas_ru-ru.zip"
                and len(self._stamp or ()) <= 1):
            paths = paths[:1]
        stamp = tuple((path, _stamp(path), _stamp(path.with_name("pages.db"))) for path in paths)
        if stamp == self._stamp:
            return
        self._search.cache_clear()
        if self._stamp and self._stamp == stamp[:1]:
            paths = paths[1:]
        else:
            self._sources = {}
            self._sections = {}
            self._entries = {}
            self._anchor_ids = {}
            self._children = {}
            self._counts = {}
            self._issues = []
            self._manuals = {}
        extractor = find_extractor() if any(p.suffix.casefold() == ".chm" for p in paths) else None
        install_roots = [root.resolve() for root in _install_roots()] if extractor is not None else []
        for path in paths:
            if path.suffix.casefold() == ".chm":
                verified = any(path.resolve().is_relative_to(root) for root in install_roots)
                self._add_manual(path, extractor if verified else None)
                continue
            if path.suffix.casefold() != ".zip":
                self._issues.append(f"{path.name}: поддерживаются ZIP с HTML-справкой и ссылки на CHM.")
                continue
            key = path.stem.casefold()
            if key in self._sources:
                self._issues.append(f"{path.name}: одинаковое имя архива, оставлен первый источник.")
                continue
            try:
                source = _index(path, self._cache_dir)
            except (OSError, ValueError, BadZipFile, RuntimeError) as exc:
                self._issues.append(f"{path.name}: {type(exc).__name__}")
                continue
            self._sources[key] = (path, source)
            self._counts[key] = source["counts"]
            self._issues.extend(f"{path.name}: {issue}" for issue in source["issues"])
            self._add_source(key, source)
        self._stamp = stamp

    def _add_manual(self, path, extractor):
        try:
            manual = read_manual(path)
        except (OSError, ValueError, IndexError, StructError) as exc:
            self._issues.append(f"{path.name}: оглавление CHM недоступно ({type(exc).__name__}).")
            manual = {"title": path.stem, "home": None, "contents": None, "members": []}
        section_id = "legacy_chm#root"
        self._sections.setdefault(section_id, {"section_id": section_id, "title": "Справка CHM",
                                               "parent_id": None, "path": ["Справка CHM"], "depth": 0})
        # Application name plus filename disambiguates common titles such as help.chm.
        tool_id = f"chm:{path.parent.name.casefold()}/{path.name.casefold()}"
        if tool_id in self._manuals:
            self._issues.append(f"{path.name}: повторяется имя справки CHM, оставлен первый источник.")
            return
        self._manuals[tool_id] = (path, manual)
        if extractor is not None and manual["members"]:
            key = tool_id.replace(":", "-")
            try:
                source = _index(path, self._cache_dir, extractor, manual)
            except (OSError, ValueError, SubprocessError) as exc:
                self._issues.append(f"{path.name}: HTML из CHM недоступен ({type(exc).__name__}).")
            else:
                self._sources[key] = (path, source)
                self._counts[key] = source["counts"]
                manual["indexed"] = source["counts"]["indexed_pages"]
                self._add_source(key, source, root_title=manual["title"], parent=section_id)
        title = manual["title"]
        self._entries[tool_id] = {
            "summary": {"tool_id": tool_id, "title": title, "kind": "article",
                        "classification": "chm_reference", "contexts": [],
                        "sections": [{"section_id": section_id, "path": ["Справка CHM"]}],
                        "source": manual_ref(path, manual["home"])},
            "scope": {section_id}, "title_key": folded(title),
            "name_index": folded(f"{title} {path.stem} {path.parent.name}"),
            "body_index": folded(" ".join(manual["members"])),
        }

    def _ref(self, key, value):
        path, source = self._sources[key]
        member, anchor = target(value)
        item = source["topics"].get(member)
        if item is None:
            return None
        if path.suffix.casefold() == ".chm":
            output = manual_ref(path, "/" + item["member"])
            if anchor:
                output["anchor"] = anchor
                output["help_uri"] += "#" + anchor
            return output
        output = {"archive": path.name, "path": str(path), "member": item["member"], "anchor": anchor or None}
        if key == "kompas_ru-ru":
            output["url"] = HELP + quote(item["member"], safe="/") + ("#" + quote(anchor) if anchor else "")
        return output

    def _add_source(self, key, source, *, root_title=None, parent=None):
        is_main = key == "kompas_ru-ru"
        path = self._sources[key][0]
        app_name = path.stem.removesuffix("_ru-RU")
        reference_only = parent is not None and ("libs" not in {part.casefold() for part in path.parts}
                                                or "sdk" in {part.casefold() for part in path.parts})
        root_id = f"{key}#root"
        root_title = root_title or ("КОМПАС-3D" if is_main else app_name)
        parent_path = self._sections[parent]["path"] if parent else []
        self._sections[root_id] = {"section_id": root_id, "title": root_title, "parent_id": parent,
                                   "path": [*parent_path, root_title], "depth": len(parent_path)}
        paths = defaultdict(list)
        anchors = defaultdict(list)
        self._children[key] = children = defaultdict(list)
        stack = [root_id]
        ancestry = []
        tree = source["tree"]
        for index, (node, level, title, member, anchor) in enumerate(tree):
            stack = stack[:max(1, level)]
            ancestry = ancestry[:level - 1]
            if ancestry and ancestry[-1] != member and member in source["topics"]:
                children[ancestry[-1]].append((member, anchor, title))
            ancestry.append(member)
            branch = index + 1 < len(tree) and tree[index + 1][1] > level
            if branch:
                section_id = f"{key}#{node}"
                section_path = [*parent_path, *(self._sections[item]["title"] for item in stack), title]
                self._sections[section_id] = {
                    "section_id": section_id, "title": title, "parent_id": stack[-1],
                    "path": section_path, "depth": len(section_path) - 1,
                    "source": self._ref(key, member + ("#" + anchor if anchor else "")),
                }
                stack.append(section_id)
            if member in source["topics"]:
                if tuple(stack) not in paths[member]:
                    paths[member].append(tuple(stack))
                if anchor:
                    anchors[member].append(anchor)
        ordered = list(dict.fromkeys([*paths, *source["topics"]]))
        for member in ordered:
            data = source["topics"][member]
            title = data["title"] or Path(member).stem
            if " - " in title and data["member"].casefold() == member \
                    and key in {"animation3d_ru-ru", "cable3d_ru-ru", "ecad_ru-ru"}:
                # Website X5 appends the document name to every title.
                title = title.rsplit(" - ", 1)[0]
            kind, evidence = _kind(data, title, is_main, reference_only)
            if evidence == "application_command_instructions":
                title = title[len("Общие сведения о команде "):]
            source_anchor = data["anchor"] or next(iter(anchors[member]), "")
            source_anchor = source_anchor or next((anchor for _, anchor, _ in data["ids"] if anchor), "")
            chains = paths.get(member, [(root_id,)])
            if parent:
                chains = [tuple([parent, *chain]) for chain in chains]
            sections = [self._sections[chain[-1]] for chain in chains]
            variants = data.get("variants", [])
            primary = next((item for item in variants if folded(item["title"]) == folded(title)), None)
            self._add_entry(key, member, primary or data, title, kind, evidence, sections, chains,
                            app_name, source_anchor if primary is None else primary["anchor"])
            for variant in variants:
                if variant is not primary:
                    self._add_entry(key, member, variant, variant["title"],
                                    "command" if is_main else "application_command", "anchored_launch_path",
                                    sections, chains, app_name, variant["anchor"], suffix="#" + variant["anchor"])

    def _add_entry(self, key, member, data, title, kind, evidence, sections, chains,
                   app_name, anchor, suffix=""):
        section_names = [item for section in sections for item in section["path"]]
        references = data["ids"]
        tool_id = f"{key}:{member}{suffix}"
        if anchor:
            self._anchor_ids[key, member, anchor.casefold()] = tool_id
        self._entries[tool_id] = {
            "summary": {"tool_id": tool_id, "title": title, "kind": kind, "classification": evidence,
                        "contexts": _contexts([title, *section_names], data["launch_paths"], member, data["body"],
                                              key == "kompas_ru-ru"),
                        "sections": [{"section_id": item["section_id"], "path": item["path"]} for item in sections],
                        "source": self._ref(key, member + ("#" + anchor if anchor else ""))},
            "scope": set(item for chain in chains for item in chain),
            "title_key": folded(title),
            "name_index": folded(" ".join([title, tool_id, *section_names, *data["launch_paths"],
                                         re.sub(r"([a-z])([A-Z])", r"\1 \2", app_name),
                                         *(str(i) for i, _, _ in references)])),
            "body_index": folded(data["body"]),
            "key": key, "member": member, "topic": data,
        }
        if tool_id in self._preferred_ids:
            self._entries[tool_id]["preferred_names"] = {
                folded(title), *(folded(route_command(path)) for path in data["launch_paths"])}

    def _ranked_rows(self, query, section, kind):
        scope = self._scope(section)
        tokens = _words(query)
        ranked = [(score, entry["summary"]) for entry in self._entries.values()
                  if (scope is None or entry["scope"] & scope)
                  and (kind is None or entry["summary"]["kind"] == kind)
                  and (score := _rank(query, tokens, entry))]
        ranked.sort(key=lambda pair: (-pair[0], pair[1]["kind"] not in {"command", "application_command"}))
        return [row for _, row in ranked]

    def _scope(self, section):
        if section is None:
            return None
        exact = self._sections.get(section)
        if exact is not None:
            return {section}
        value = folded(section)
        return {key for key, row in self._sections.items()
                if value == folded(row["title"]) or value == folded(" / ".join(row["path"]))}

    def _get_entry(self, tool_id):
        entry = self._entries.get(tool_id)
        if entry is None:
            raise CadError("catalog_entry_not_found", "Укажите tool_id из списка или поиска команд.")
        return entry

    def _details(self, tool_id):
        entry = self._get_entry(tool_id)
        if tool_id in self._manuals:
            path, manual = self._manuals[tool_id]
            contents = manual["contents"]
            related = ([{"title": "Оглавление CHM", "relation": "contents",
                         "source": manual_ref(path, contents)}] if contents else [])
            return {**entry["summary"], "launch_paths": [], "help_ids": [], "help_id_refs": [],
                    "description": "Локальное руководство Windows HTML Help. Доступен переход в исходную справку.",
                    "parameters": [], "parameter_status": "linked_help" if manual.get("indexed") else "legacy_help_only",
                    "indexed_pages": manual.get("indexed", 0),
                    "directory_page_count": len(manual["members"]), "related": related}
        key, member = entry["key"], entry["member"]
        topics = self._sources[key][1]["topics"]
        topic = entry["topic"]
        params = {}
        related = {}
        specific = member == "cm_remote_element.html" and key == "kompas_ru-ru"
        links = [*topic["links"], *self._children[key].get(member, [])]
        if specific:
            for value in (detail_element_help.CONTROLS, detail_element_help.LETTERING,
                          detail_element_help.AUTOSORT, detail_element_help.UNITS, detail_element_help.VIEW):
                name, anchor = target(value)
                links.insert(0, (name, anchor, topics.get(name, {}).get("title", "")))

        param_topics = [(member, "")]
        for other, anchor, caption in links:
            if other == member or other not in topics or other in related:
                continue
            other_topic = topics[other]
            label = caption or other_topic["title"]
            relevant = bool(re.search(r"^(?:параметр|настройк\w* отрисов|оформлени\w* (?:текста|надписи))",
                                      folded(other_topic["title"]))) or folded(label) == "параметры"
            ref = self._ref(key, other + ("#" + anchor if anchor else ""))
            linked_id = self._anchor_ids.get((key, other, anchor.casefold()), f"{key}:{other}")
            related[other] = {"tool_id": linked_id, "title": other_topic["title"] or label, "source": ref,
                              "relation": "parameters" if relevant else "linked_topic"}
            if relevant:
                param_topics.append((other, anchor))

        if specific:
            for field in detail_element_help.fields(lambda value: self._ref(key, value)):
                params[folded(field["name"])] = field
            shelf = params.get("полка")
            if shelf is not None:
                shelf["instructions_source"] = self._ref(key, detail_element_help.MAIN)
        if not specific or not params:
            unit_source = self._ref(key, detail_element_help.UNITS)
            for other, link_anchor in param_topics:
                data = topic if other == member else topics[other]
                for field in data["fields"]:
                    ref_anchor = link_anchor or field["anchor"]
                    value = other + ("#" + ref_anchor if ref_anchor else "")
                    item = {name: val for name, val in field.items() if name != "anchor"}
                    item["source"] = self._ref(key, value)
                    name = folded(field["name"])
                    if unit_source and not item["options"]:
                        if name in {"диаметр", "радиус", "высота", "ширина", "длина", "радиус скругления",
                                    "длина пунктира", "максимальная длина штриха"}:
                            item["unit"] = {"default": "мм", "source": unit_source}
                        if name in {"угол", "угол поворота", "угол наклона"}:
                            item["unit"] = {"default": "°", "source": unit_source}
                    if name not in params or (params[name]["evidence"] != "table" and item["evidence"] == "table"):
                        params[name] = item

        parameter_status = "linked_help" if not params else "partial"
        if specific and len(params) == 12:
            parameter_status = "documented"
        return {**entry["summary"], "launch_paths": topic["launch_paths"][:12],
                "help_ids": sorted({row[0] for row in topic["ids"]}),
                "help_id_refs": [{"id": value, "anchor": anchor or None, "origin": origin}
                                 for value, anchor, origin in topic["ids"]][:24],
                "description": excerpt(topic["body"], 230), "parameters": list(params.values()),
                "parameter_status": parameter_status,
                "related": sorted(related.values(), key=lambda item: item["relation"] != "parameters")}

    def _describe(self, tool_id):
        card = self._details(tool_id)
        entry = self._entries[tool_id]
        return {**card, "parameters": card["parameters"][:16], "related": card["related"][:12],
                "parameter_count": len(card["parameters"]), "related_count": len(card["related"]),
                "description_truncated": len(entry.get("topic", {}).get("body", "")) > 230,
                "help": {"action": "help", "tool_id": tool_id}}

    def _help(self, tool_id, mode, offset, limit):
        entry = self._get_entry(tool_id)
        source = entry["summary"]["source"]
        limit = min(limit, HELP_LIMITS[mode])
        if mode == "text":
            chunks = list(_chunks(entry.get("topic", {}).get("body", "")))
            page = _page(chunks, offset, limit)
            page["items"] = [{"text": chunk, "source": source} for chunk in page["items"]]
        else:
            page = _page(self._details(tool_id)[mode], offset, limit)
        return {**page, "tool_id": tool_id, "source": source, "mode": mode}

    def _stats(self):
        counts = Counter(dict.fromkeys(("pages_read", "frame_pages", "unreadable_pages", "indexed_pages",
                                       "resolved_id_rows", "unresolved_id_rows", "toc_nodes"), 0))
        counts["sections"] = len(self._sections)
        for values in self._counts.values():
            counts.update(values)
        kinds = Counter({kind: 0 for kind in sorted(KINDS)})
        kinds.update(entry["summary"]["kind"] for tool_id, entry in self._entries.items()
                     if tool_id not in self._manuals)
        legacy = [manual for _, manual in self._manuals.values()]
        zip_counts = {key: values for key, values in self._counts.items() if not key.startswith("chm-")}
        chm_found = sum(path.suffix.casefold() == ".chm" for path in self._paths)
        chm_indexed = sum(bool(manual.get("indexed")) for manual in legacy)
        return {**counts, "kinds": dict(kinds), "archives": [
                    {"name": self._sources[key][0].name, **values} for key, values in zip_counts.items()
                ], "zip_found": sum(path.suffix.casefold() == ".zip" for path in self._paths),
                "zip_indexed": len(zip_counts),
                "legacy_chm": {"found": chm_found,
                               "entry_links": sum(bool(manual["home"]) for manual in legacy),
                               "html_members_in_directory": sum(len(manual["members"]) for manual in legacy),
                               "archives_indexed": chm_indexed,
                               "archives_help_only": len(legacy) - chm_indexed,
                               "html_pages_indexed": sum(manual.get("indexed", 0) for manual in legacy),
                               "section_id": "legacy_chm#root" if legacy else None},
                "warnings": self._issues,
                "count_method": ("pages_read: HTML/HTM, включая служебные страницы; indexed_pages: темы "
                                 "без служебных страниц; sections: корни архивов и ветви оглавлений; "
                                 "kinds: темы по архиву и пути плюс команды с отдельным якорем "
                                 "в общей теме. Классификация использует маршруты, названия "
                                 "команд и контекстные ID. CHM без доступного извлечения "
                                 "учтены по каталогу файлов и доступны по локальным ссылкам.")}

    def query(self, action, query=None, tool_id=None, section=None, offset=0, limit=20, *, kind=None):
        """Return paginated sections/topics, one documented entry, or coverage counts.

        A section title can match multiple branches. Use section_id to choose one.
        list and search include articles and panels by default; kind filters either.
        """
        if action not in {"sections", "list", "search", "describe", "help", "stats"}:
            raise CadError("invalid_catalog_action", "Доступны sections, list, search, describe, help и stats.")
        if type(offset) is not int or type(limit) is not int or offset < 0 or not 1 <= limit <= MAX_PAGE_SIZE:
            raise CadError("invalid_pagination", f"Нужны offset от 0 и limit от 1 до {MAX_PAGE_SIZE}.")
        if kind is not None and kind not in KINDS:
            raise CadError("invalid_catalog_kind", "Доступны command, application_command, panel и article.")
        if action == "search" and (not isinstance(query, str) or len(query) > 300 or not _words(query)):
            raise CadError("invalid_query", "Для поиска укажите запрос длиной до 300 символов.")
        if action == "help" and query is not None and query not in HELP_LIMITS:
            raise CadError("invalid_help_mode", "В действии help выберите text, parameters или related.")
        with self._lock:
            main_only = (action in ("describe", "help") and isinstance(tool_id, str)
                         and tool_id.startswith("kompas_ru-ru:"))
            self._ensure_index(main_only=main_only)
            if action == "stats":
                return self._stats()
            if action == "describe":
                return self._describe(tool_id)
            if action == "help":
                return self._help(tool_id, query or "text", offset, limit)
            if action == "search":
                return _page(self._search(folded(query), section, kind), offset, limit)
            scope = self._scope(section)
            if action == "sections":
                rows = list(self._sections.values())
                if scope is not None:
                    def has_ancestor(row):
                        parent = row["parent_id"]
                        while parent is not None:
                            if parent in scope:
                                return True
                            parent = self._sections[parent]["parent_id"]
                        return False

                    rows = [row for row in rows if has_ancestor(row)]
                return _page(rows, offset, limit)
            entries = [entry for entry in self._entries.values()
                       if (scope is None or entry["scope"] & scope)
                       and (kind is None or entry["summary"]["kind"] == kind)]
            return _page([entry["summary"] for entry in entries], offset, limit)
