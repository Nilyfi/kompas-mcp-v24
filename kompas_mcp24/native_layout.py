"""Observe paper and plain stamp text, and apply these properties to a new blank sheet."""
import math
import ntpath
import re

from .common import CadError


_SCALE_FIELD = re.compile(r"\^\(#(\d+)~([^()~]*)\)(brackets=[01];param=1;type=view;viewName=[^;~]+;~)")


def same_layout_after_scale_evaluation(before, after, view_scale):
    """v24 fills cell 6's scale when the first entity is committed to its referenced view."""
    if not isinstance(before, list) or not isinstance(after, list) or len(before) != 1 or len(after) != 1:
        return False
    old, new = before[0], after[0]
    left, right = old.get("layout",{}).get("stamp_cells",{}), new.get("layout",{}).get("stamp_cells",{})
    first, last = (_SCALE_FIELD.fullmatch(cells.get("6","")) for cells in (left,right))
    if not first or not last or first[3] != last[3]:
        return False
    if any(int(match[1]) != len(match[2]) for match in (first,last)):
        return False
    ratio = re.fullmatch(r"(\d+(?:[.,]\d+)?):(\d+(?:[.,]\d+)?)", last[2])
    if not ratio or type(view_scale) not in (float,int):
        return False
    a,b = (float(term.replace(",",".")) for term in ratio.groups())
    if not b or not math.isclose(a / b, view_scale, rel_tol=1e-9):
        return False
    evaluated = {**old,"layout":{**old["layout"],"stamp_cells":{**left,"6":right["6"]}}}
    return evaluated == new


def read_stamp(stamp):
    cells = {}
    number = -1  # v24's first-column sentinel; 0 can return an empty list for a filled stamp.
    while True:
        number = int(stamp.GetNextColumnId(number))
        if number <= 0:
            return cells
        key = str(number)
        if key in cells or len(cells) >= 4096:
            raise ValueError("Не подтверждён конец перечня ячеек штампа.")
        value = stamp.Text(number).Str
        if not isinstance(value, str):
            raise ValueError("Не удалось прочитать текст ячейки штампа.")
        cells[key] = value


def read_layout(sheet):
    fmt = sheet.Format
    layout = {"format":int(fmt.Format), "multiplicity":int(fmt.FormatMultiplicity),
              "vertical":bool(fmt.VerticalOrientation)}
    paper = [float(fmt.FormatWidth), float(fmt.FormatHeight)]
    if all(math.isfinite(v) and v > 0 for v in paper):
        layout["paper_mm"] = paper
    try:
        layout["library"] = ntpath.basename(str(sheet.LayoutLibraryFileName))
        layout["style_number"] = int(sheet.LayoutStyleNumber)
    except Exception:
        pass
    try:
        layout["stamp_cells"] = read_stamp(sheet.Stamp)
    except Exception:
        layout["stamp_readable"] = False
    return layout


def blank_sheet_definition(snapshot):
    """Settings that can be replayed on a blank sheet, with source-local object IDs removed."""
    sheets = snapshot.get("sheets") or []
    views = snapshot.get("views") or {}
    if len(sheets) != 1 or not isinstance(sheets[0].get("layout"), dict) or not views:
        return {}
    layout = sheets[0]["layout"]
    if "format" not in layout or "vertical" not in layout:
        return {}
    output, aliases = {}, {}
    for alias, view in views.items():
        if not all(key in view for key in ("origin", "angle_deg", "scale", "native_view")):
            return {}
        number = view["native_view"]
        name = "main" if number == 0 else view.get("native_name") or alias
        if name in output:
            return {}
        output[name] = {field: view[field] for field in ("origin", "angle_deg", "scale")}
        if number == 0:
            output[name]["native_view"] = 0
        aliases[alias] = name
    fields = ("format", "vertical", "multiplicity", "library", "style_number", "paper_mm", "stamp_cells")
    return {"blank_metadata": {"views": output, "layout": {k: layout[k] for k in fields if k in layout}},
            "blank_view_names": aliases}


def configure_layout(doc, layout):
    if (not isinstance(layout, dict) or type(layout.get("format")) is not int or
            layout["format"] not in range(7) or int(doc.LayoutSheets.Count) != 1):
        raise CadError("invalid_layout", "Для одного нового листа укажите формат SDK от 0 до 6.")
    sheet = doc.LayoutSheets.Item(0)
    fmt = sheet.Format
    multiplicity = layout.get("multiplicity", 1)
    vertical = layout.get("vertical", bool(fmt.VerticalOrientation))
    if type(multiplicity) is not int or multiplicity < 1 or type(vertical) is not bool:
        raise CadError("invalid_layout", "Проверьте кратность и ориентацию листа.")
    if "library" in layout and ntpath.basename(str(sheet.LayoutLibraryFileName)).casefold() != str(layout["library"]).casefold():
        raise CadError("layout_library_mismatch", "Для нового листа выбрана другая библиотека оформления.")
    cells = layout.get("stamp_cells", {})
    if not isinstance(cells, dict) or len(cells) > 4096 or any(
            not isinstance(k,str) or not k.isascii() or not k.isdecimal() or not 0 < int(k) < 2**31
            or not isinstance(v,str) for k,v in cells.items()):
        raise CadError("invalid_layout", "Укажите числовые идентификаторы и текст ячеек основной надписи.")
    style = layout.get("style_number")
    if style is not None and (type(style) is not int or style < 0):
        raise CadError("invalid_layout", "Проверьте номер оформления листа.")
    if layout["format"] == 6:
        paper = layout.get("paper_mm")
        if not isinstance(paper, list) or len(paper) != 2 or not all(
                type(x) in (float, int) and math.isfinite(x) and x > 0 for x in paper):
            raise CadError("invalid_layout", "Для пользовательского формата нужны ширина и высота в миллиметрах.")
    fmt.Format = layout["format"]
    fmt.FormatMultiplicity = multiplicity
    fmt.VerticalOrientation = vertical
    if layout["format"] == 6:
        fmt.FormatWidth, fmt.FormatHeight = paper
    if style is not None:
        sheet.LayoutStyleNumber = style
    if not sheet.Update():
        raise CadError("layout_unconfirmed", "КОМПАС не подтвердил формат и оформление листа.")
    if cells:
        stamp = sheet.Stamp
        for key, value in cells.items():
            stamp.Text(int(key)).Str = value
        if not stamp.Update():
            raise CadError("layout_unconfirmed", "КОМПАС не подтвердил запись основной надписи.")
    observed = read_layout(sheet)
    for key in ("format", "multiplicity", "vertical", "style_number", "paper_mm"):
        if key in layout and layout[key] != observed.get(key):
            raise CadError("layout_mismatch", "Оформление нового листа отличается от запроса.",
                           {"field":key, "expected":layout[key], "observed":observed.get(key)})
    missing = [key for key, val in cells.items() if observed.get("stamp_cells", {}).get(key) != val]
    if missing:
        raise CadError("stamp_mismatch", "Текст ячеек не подтвердился после записи.", {"cells":missing})
