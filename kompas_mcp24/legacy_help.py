"""CHM references and bounded HTML extraction through an installed 7-Zip."""

from html.parser import HTMLParser
from contextlib import suppress
import os
from pathlib import Path
from pathlib import PurePosixPath
import re
from struct import unpack_from
import subprocess

from .help_archive import HTML_SUFFIXES, analyze_topic, decode, target, topic_markup


def _integer(data, position):
    value = 0
    for _ in range(10):
        byte = data[position]
        position += 1
        value = (value << 7) | (byte & 0x7F)
        if byte < 0x80:
            return value, position
    raise ValueError("Invalid CHM directory integer")


def _directory(stream):
    header = stream.read(0x60)
    if header[:8] != b"ITSF\x03\0\0\0":
        raise ValueError("Unsupported CHM directory header")
    offset, length, start = unpack_from("<QQQ", header, 0x48)
    stream.seek(offset)
    header = stream.read(0x54)
    if header[:4] != b"ITSP":
        raise ValueError("Invalid CHM directory header")
    size, chunk_size = unpack_from("<I4xI", header, 8)
    if not 20 < chunk_size <= 1_048_576 or not size < length <= 67_108_864:
        raise ValueError("Invalid CHM directory size")
    stream.seek(offset + size)
    members = {}
    for _ in range((length - size) // chunk_size):
        chunk = stream.read(chunk_size)
        if chunk[:4] != b"PMGL":
            continue
        limit = chunk_size - unpack_from("<I", chunk, 4)[0]
        position = 20
        while position < limit:
            name_size, position = _integer(chunk, position)
            end = position + name_size
            if end > limit:
                raise ValueError("Invalid CHM member")
            name = decode(chunk[position:end])
            section, position = _integer(chunk, end)
            item_offset, position = _integer(chunk, position)
            item_size, position = _integer(chunk, position)
            members[name] = (section, item_offset, item_size)
    return start, members


def _system(stream, start, item):
    if item is None or item[0] != 0 or item[2] > 1_048_576:
        return {}
    _, offset, size = item
    stream.seek(start + offset)
    data = stream.read(size)
    position = 4
    records = {}
    while position + 4 <= len(data):
        kind, length = unpack_from("<HH", data, position)
        position += 4
        if kind in {0, 2, 3}:
            records[kind] = decode(data[position:position + length].rstrip(b"\0")).strip()
        position += length
    return records


def read_manual(path):
    """Return directory entries and the authored default topic; no viewer is started."""
    with path.open("rb") as stream:
        start, members = _directory(stream)
        records = _system(stream, start, members.get("/#SYSTEM"))
    case_map = {name.casefold(): name for name in members}
    pages = sorted(name for name in members
                   if PurePosixPath(name).suffix.casefold() in HTML_SUFFIXES)
    return {
        "title": records.get(3) or path.stem,
        "home": case_map.get("/" + records.get(2, "").replace("\\", "/").lstrip("/").casefold()),
        "contents": case_map.get("/" + records.get(0, "").replace("\\", "/").lstrip("/").casefold()),
        "members": pages,
    }


def manual_ref(path, member=None):
    return {"archive": path.name, "path": str(path), "member": member, "anchor": None,
            "help_uri": f"ms-its:{path}::{member}" if member else None}


def find_extractor():
    if os.name != "nt":
        return None
    import winreg
    folders = [os.environ.get(name) for name in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)")]
    # The MCP stdio transport supplies a minimal Windows environment. The registry
    # identifies installed program folders even when ProgramFiles was not inherited.
    with suppress(OSError):
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion",
                            access=winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as key:
            for name in ("ProgramFilesDir", "ProgramFilesDir (x86)"):
                with suppress(OSError):
                    folders.append(winreg.QueryValueEx(key, name)[0])
    for folder in dict.fromkeys(folders):
        if folder:
            for relative in ("7-Zip", "AMD/CIM/Bin64", "NVIDIA Corporation/NVIDIA App"):
                candidate = Path(folder) / relative / "7z.exe"
                if candidate.is_file() and candidate.with_name("7z.dll").is_file():
                    return candidate
    return None


class ChmContents(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.depth = 0
        self.entry = None
        self.tree = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "ul":
            self.depth += 1
        elif tag == "object" and attrs.get("type", "").casefold() == "text/sitemap":
            self.entry = {}
        elif tag == "param" and self.entry is not None:
            self.entry[attrs.get("name", "").casefold()] = attrs.get("value", "")

    def handle_endtag(self, tag):
        if tag == "ul":
            self.depth = max(0, self.depth - 1)
        if tag == "object" and self.entry is not None:
            name = self.entry.get("name", "").strip()
            member, anchor = target(self.entry.get("local", ""))
            if name:
                self.tree.append([f"chm-{len(self.tree)}", max(1, self.depth), name, member, anchor])
            self.entry = None


def _run(extractor, *args):
    return subprocess.run(
        [str(extractor), *args], cwd=extractor.parent, shell=False, check=True,
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        creationflags=subprocess.CREATE_NO_WINDOW, timeout=30,
    ).stdout


def extract_help(path, extractor, manual):
    """Read only bounded HTML/TOC data. No members are written to the filesystem."""
    suffixes = (*HTML_SUFFIXES, ".hhc")
    switches = ("-sccUTF-8", "-bsp0", "-bd")
    listing = _run(extractor, "l", "-slt", *switches, "--", str(path)).decode("utf-8-sig")
    files = listing.partition("----------")[2].replace("\r\n", "\n")
    ordered = [(name.replace("\\", "/"), int(size)) for name, size in
               re.findall(r"^Path = (.+)\nSize = (\d+)$", files, re.M) if name.casefold().endswith(suffixes)]
    budget = sum(size for _, size in ordered)
    if not ordered or any(size > 2_097_152 for _, size in ordered) or budget > 62_914_560:
        raise ValueError("CHM HTML budget exceeded")
    packed = _run(extractor, "x", "-so", "-r", "-y", "-bso0", *switches,
                  "--", str(path), *("*" + suffix for suffix in suffixes))
    if len(packed) != budget:
        raise ValueError("CHM HTML byte count differs from its directory")
    topics = {}
    contents = {}
    offset = 0
    for member, size in ordered:
        data = packed[offset:offset + size]
        offset += size
        name = member.casefold().lstrip("/")
        if name.endswith(".hhc"):
            contents[name] = data
            continue
        title, raw = topic_markup(data)
        topics[name] = {"title": title, "member": member.lstrip("/"),
                        **analyze_topic(raw, name), "ids": []}
    tree = ChmContents()
    if contents:
        chosen = (manual["contents"] or "").casefold().lstrip("/")
        tree.feed(decode(contents.get(chosen, next(iter(contents.values())))))
    counts = {"pages_read": len(topics), "indexed_pages": len(topics), "frame_pages": 0,
              "unreadable_pages": 0, "resolved_id_rows": 0, "unresolved_id_rows": 0,
              "toc_nodes": len(tree.tree)}
    return {"topics": topics, "tree": tree.tree, "counts": counts, "issues": []}
