"""Auxiliary facts from a saved CDW container; this reader never opens the CAD application."""

from __future__ import annotations

import base64
import hashlib
import io
import math
import re
import struct
import zipfile
import zlib
from pathlib import Path

from PIL import Image

from .common import CadError, inside


def _member(archive, name, limit):
    try:
        entry = archive.getinfo(name)
    except KeyError:
        return None
    if entry.file_size > limit:
        raise CadError("member_too_large", "Секция CDW превышает допустимый размер.", {"member": name})
    return archive.read(entry)


def _thumbnail(data):
    signatures = (b"II*\x00", b"MM\x00*", b"\x89PNG\r\n\x1a\n")
    # The saved v24 preview has a short KF header, followed by an embedded standard TIFF.
    candidates = [data.find(sig, 0, 256) for sig in signatures]
    start = min((p for p in candidates if p >= 0), default=-1)
    if start < 0:
        return None
    try:
        with Image.open(io.BytesIO(data[start:])) as img:
            if img.width * img.height > 12_000_000:
                return None
            size = list(img.size)
            img.thumbnail((1600,1600))
            out = io.BytesIO()
            img.convert("RGB").save(out, format="PNG")
    except (OSError, ValueError, Image.DecompressionBombError):
        return None
    return {"mime_type":"image/png", "source":"embedded_saved_preview", "size_px":size,
            "data":base64.b64encode(out.getvalue()).decode("ascii")}


def direct_segments(contents, region):
    """Auxiliary marker observed in v24, not an enumeration of every drawing object."""
    bounds = region.get("bounds") if isinstance(region,dict) else None
    if (not isinstance(bounds,list) or len(bounds)!=4 or
            any(type(v) not in (int,float) or not math.isfinite(v) for v in bounds)
            or bounds[2]<=bounds[0] or bounds[3]<=bounds[1]):
        raise CadError("invalid_region","Запросите прямоугольник [xmin,ymin,xmax,ymax] в миллиметрах листа.")
    marker = re.compile(bytes.fromhex("090000183c00001800000000") + rb"(.)(..)\x47\x08", re.S)
    stream = contents[2:]
    seen = matched = excluded = expanded = 0
    result=[]
    while len(stream)>=2 and stream[0] & 15 == 8 and int.from_bytes(stream[:2],"big")%31==0:
        dec=zlib.decompressobj()
        block=dec.decompress(stream, min(32*1024*1024, 128*1024*1024-expanded)+1)
        expanded += len(block)
        if not dec.eof or len(block)>32*1024*1024 or expanded>128*1024*1024:
            raise ValueError("Неполный или слишком большой блок Contents")
        stream=dec.unused_data
        for entry in marker.finditer(block):
            if int.from_bytes(entry[2],"little"):
                excluded += 1
                continue
            if entry.end()+32>len(block):
                raise ValueError("Неполная запись отрезка")
            x,y,u,v=struct.unpack_from("<4d",block,entry.end())
            if not all(math.isfinite(n) for n in (x,y,u,v)):
                raise ValueError("Недоступны координаты отрезка")
            seen+=1
            if max(x,u)<bounds[0] or min(x,u)>bounds[2] or max(y,v)<bounds[1] or min(y,v)>bounds[3]:
                continue
            matched+=1
            if len(result)<80:
                result.append({"start":[x,y], "end":[u,v], "file_style_code":entry[1][0]})
    return {"source":"v24_file_line_records","frame":"sheet_mm","bounds":bounds,
            "recognized_direct_segments":seen,"candidates_in_region":matched,"excluded_flagged":excluded,
            "selection":"overlapping_bounding_boxes","segments":result,"truncated":len(result)<matched}


def read_saved(workspace: Path, path: str, region=None):
    name = inside(workspace, path)
    if name.suffix.casefold() != ".cdw":
        raise CadError("invalid_format", "Ожидается сохранённая копия .cdw.")
    warnings = []
    try:
        with name.open("rb") as stream:
            first = hashlib.file_digest(stream, "sha256").hexdigest()
            stream.seek(0)
            with zipfile.ZipFile(stream) as archive:
                info = _member(archive, "FileInfo", 256_000)
                preview = _member(archive, "Preview", 16_000_000)
                contents = _member(archive, "Contents", 64_000_000) if region is not None else None
                if info is None:
                    raise CadError("unsupported_cdw", "В этой упаковке CDW отсутствует FileInfo.")
            stream.seek(0)
            if hashlib.file_digest(stream,"sha256").hexdigest() != first:
                raise CadError("stale_revision","Снимок CDW изменился во время чтения.")
    except (OSError, zipfile.BadZipFile) as exc:
        raise CadError("unreadable_saved_cdw","Не удалось прочитать архив сохранённого чертежа.") from exc
    encoding = "utf-16" if info.startswith((b"\xff\xfe",b"\xfe\xff")) else "utf-8-sig"
    tags = {}
    for line in info.decode(encoding, errors="replace").splitlines():
        key, sep, value = line.partition("=")
        if sep and key in ("AppName","AppVersion"):
            tags[key] = value.strip()
    image = _thumbnail(preview) if preview else None
    if image is None:
        warnings.append("Встроенная миниатюра отсутствует или её формат не распознан.")
    result = {"status":"saved_snapshot", "path":str(name), "sha256":first, "application":tags.get("AppName"),
            "application_version":tags.get("AppVersion"), "source":"saved_container",
            "scope_complete":False, "preview":image, "warnings":warnings}
    if region is not None:
        if not contents or not tags.get("AppVersion","").startswith("KOMPAS_24."):
            warnings.append("Чтение прямых отрезков доступно для распознанного сохранённого формата v24.")
        else:
            try:
                result["direct_segments"]=direct_segments(contents,region)
            except CadError:
                raise
            except (ValueError,zlib.error,struct.error) as exc:
                warnings.append(str(exc))
    return result
