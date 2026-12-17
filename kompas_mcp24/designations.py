"""2D designations for the KOMPAS-3D v24 Automation interfaces.

The caller establishes the read coordinate mode. Writers use ksViewAllParam.
The table describes the native variants exposed by this module. The UI help
index includes commands with a wider parameter space than those variants.
"""

import math
from copy import deepcopy
from functools import cache

from .common import CadError
from .geometry import number, point

HELP = "https://help.ascon.ru/KOMPAS/24/ru-RU/"
SDK = "https://help.ascon.ru/KOMPAS_SDK/24/ru-RU/"

SHELF = {"left": -1, "none": 0, "right": 1, "up": 2, "down": 3}
ARROW = {"none": 0, "point": 1, "arrow": 2, "upper_half": 3, "lower_half": 4,
         "notch": 5, "left_notch": 6, "right_angle": 7, "closed": 8, "open": 9,
         "dot": 10, "small_dot": 11, "triangle_60": 12, "triangle_90": 13}
LEADER_SIGN = {"none": 0, "glue": 1, "solder": 2, "sew": 3, "cramp": 4,
               "corner_cramp": 5, "assembly_joint": 6}
ROUGH_SIGN = {"unspecified": 0, "remove_material": 1, "no_material_removal": 2}
CHANGE_SIGN = {"square": 0, "circle": 1, "bracket_square": 2, "bracket_circle": 3, "bracket_corner": 4}
HFORMAT = {"none": 0, "narrow": 1, "wrap": 2}


def _field(kind, description, **schema):
    return {"type": kind, "description": description, **schema}


def _enum(values, description):
    return _field("string", description, enum=list(values))


def _flag(description):
    return _field("boolean", description)


def _text(description):
    return _field("string", description)


def _millimetres(description):
    return _field("number", description, units="mm", exclusiveMinimum=0)


def _point(description):
    return _field("array", description, units="view_mm", minItems=2, maxItems=2, items={"type": "number"})


def _points(description, minimum):
    return _field("array", description, minItems=minimum, items=_point("Точка в координатах физического вида."))


ANGLE = _field("number", "Угол против часовой стрелки относительно оси X вида.", units="deg")
ARROW_FIELD = _enum(ARROW, "Тип наконечника по ksArrowEnum. Выбирайте его по назначению обозначения.")
START_END = {"start": _point("Начало."), "end": _point("Конец.")}
BRANCH_FIELDS = {
    "shelf": _point("Начальная точка полки. Оставьте место для всей надписи с выбранной стороны."),
    "branches": _field("array", "Ответвления в порядке API. В каждом сначала наконечник, затем точки излома. "
                       "Точку полки в ответвление не включайте.",
                       minItems=1, items=_points("Вершины одного ответвления.", 1)),
    "arrow_type": ARROW_FIELD,
}
AUTO = _flag("Автосортировка букв. При true основной текст назначается КОМПАСом.")
LABEL_FIELDS = {
    "text": _text("Ручное обозначение. При auto_sorted=true оставьте поле пустым."),
    "additional_text": _text("Дополнительная ручная надпись. При auto_sheet или auto_zone оставьте поле пустым."),
    "auto_sorted": AUTO,
    "auto_sheet": _flag("Сформировать номер листа автоматически."),
    "auto_zone": _flag("Сформировать зону автоматически."),
    "arrow_type": ARROW_FIELD,
}
LEADER_TEXT = {
    "text_on_shelf": "TextOnShelf", "text_under_shelf": "TextUnderShelf",
    "text_on_branch": "TextOnBranch", "text_under_branch": "TextUnderBranch",
    "text_after_shelf": "TextAfterShelf",
}
FONT_ATTRS = {"font_name": "FontName", "font_height_mm": "Height", "width_factor": "WidthFactor",
              "bold": "Bold", "italic": "Italic", "underline": "Underline", "font_color": "Color"}


def _tool(kind, code, title, aliases, fields, example, help_pages, sdk_pages, **other):
    return {
        "type_number": code,
        "title": title,
        "aliases": aliases,
        "parameters": fields,
        "sources": [*(HELP + name for name in help_pages), *(SDK + name for name in sdk_pages)],
        "help_ids": help_pages,
        "example": {"id": kind + "_1", "op": kind, "view": "main", "params": example},
        **other,
    }


TOOLS = {
    "leader": _tool("leader", 20, "Линия-выноска",
        ["обычная линия-выноска", "стрелка оси", "стрелка направления движения", "стрелка без полки"],
        {**BRANCH_FIELDS,
         "shelf_direction": _enum(SHELF, "Для самостоятельной стрелки задайте none, хвост в shelf и остриё в branches=[[[x,y]]]. up и down относятся к параллельным ветвям."),
         "sign_type": _enum(LEADER_SIGN, "Знак на выносной линии."),
         "around": _flag("Знак обработки по контуру."),
         "parallel": _flag("Параллельные ответвления без изломов."),
         "branch_from_start": _field("array", "По одному признаку на ветвь. true от начала полки, false от конца. "
                                     "Для параллельных ветвей поле не используется.",
                                     items={"type": "boolean"}),
         "auto_sorted": AUTO,
         "text_on_shelf": _text("Над полкой. При auto_sorted=true оставьте поле пустым."),
         "text_under_shelf": _text("Под полкой."),
         "text_on_branch": _text("Наклонная надпись над ножкой."),
         "text_under_branch": _text("Наклонная надпись под ножкой."),
         "text_after_shelf": _text("За полкой.")},
        {"shelf": [50, 60], "branches": [[[26, 40]], [[32, 40], [40, 47]]],
         "shelf_direction": "right", "arrow_type": "arrow", "text_on_shelf": "Размер ⅜″",
         "text_under_shelf": "Элемент B"},
        ["cm_leader.html", "224_28_4_1_vvod_nadpisi_na_lini.html", "225_28_4_2_nastrojka_otrisovki_.html"],
        ["ibaseleader.html", "ileader_props.html", "ibranchs.html", "ileader_branchbegin.html",
         "ibranchs_branchpoints.html"]),
    "drawing_text": _tool("drawing_text", 4, "Надпись на чертеже", ["текст", "надпись", "создание надписи", "шрифт ГОСТ", "чертёжный шрифт"],
        {"position": _point("Точка привязки надписи. Учитывайте выбранное размещение относительно точки."),
         "angle_deg": ANGLE,
         "text": _text("Точная строка IText.Str. Для нескольких строк используйте перевод строки."),
         "allocation": _field("integer", "Привязка надписи по ksAllocationEnum. "
                              "0 — левый край, 1 — центр, 2 — правый край.", enum=[0, 1, 2]),
         "horizontal_format": _enum(HFORMAT, "Горизонтальное форматирование. narrow сужает, wrap разбивает строки."),
         "vertical_format": _flag("Форматировать блок по высоте изменением шага строк."),
         "block_width_mm": _millimetres("Ширина блока при включённом горизонтальном форматировании."),
         "block_height_mm": _millimetres("Высота блока при включённом вертикальном форматировании."),
         "mirrored": _flag("Зеркальное отображение."),
         "text_style": _field("integer", "Номер существующего стиля текста в данном документе.", minimum=0),
         "font_name": _text("Гарнитура надписи. Для новой надписи без заданного шрифта и text_style применяется GOST type AU курсивом."),
         "font_height_mm": _millimetres("Номинальная высота символов для всех компонентов надписи."),
         "width_factor": _field("number", "Коэффициент ширины символов.", exclusiveMinimum=0),
         "bold": _flag("Полужирное начертание."),
         "italic": _flag("Наклонное начертание."),
         "underline": _flag("Подчёркивание."),
         "font_color": _field("integer", "Цвет символов COLORREF по SDK.", minimum=0, maximum=0xffffff)},
        {"position": [60, 85], "angle_deg": 0, "text": "Б (2:1)", "font_name": "GOST type AU", "font_height_mm": 5, "italic": True},
        ["cm_text.html", "562_67_1_nadpisi.html", "563_67_1_1_redaktirovanie_poloz.html"],
        ["objtypes.html", "idrawingtext.html", "idrawingtext_props.html", "itextitem.html", "itextfont.html"],
        evidence_fields=["text_runs", "is_text_mark"]),
    "roughness": _tool("roughness", 16, "Шероховатость поверхности", ["шероховатость", "знак шероховатости"],
        {"position": _point("Точка на поверхности или конец выноски у поверхности."),
         "shelf": _point("Начало полки, когда знак вынесен с поверхности."),
         "angle_deg": _field("number", "Угол знака без выноски против часовой стрелки от оси X вида.", units="deg"),
         "shelf_direction": _enum(SHELF, "left или right для выносного знака. Без выноски указывается none."),
         "sign_type": _enum(ROUGH_SIGN, "Требование по удалению материала."),
         "around": _flag("Обработка по контуру."),
         "arrow_type": ARROW_FIELD,
         "arrow_inside": _flag("Поместить стрелку внутри."),
         "text": _text("Параметр шероховатости, например Ra 3,2."),
         "process_text": _text("Способ обработки поверхности."),
         "base_length_text": _text("Надпись базовой длины."),
         "trend_text": _text("Условное обозначение направления неровностей.")},
        {"position": [40, 42], "angle_deg": 0, "sign_type": "remove_material", "text": "Ra 3,2"},
        ["cm_rough.html", "221_28_3_1_vvod_nadpisi_oboznac.html",
         "223_28_3_2_nastrojka_otrisovki_.html", "rough_on_shelf.html"],
        ["objtypes.html", "irough.html", "irough_props.html", "iroughparams_props.html"]),
    "datum_base": _tool("datum_base", 17, "Обозначение базы", ["база", "обозначение базы"],
        {"position": _point("Точка треугольника у базовой поверхности."),
         "label_position": _point("Вторая точка. Положение рамки по ветви обозначения."),
         "draw_type": _flag("Булево поле IBase.DrawType для способа отрисовки базы."),
         "auto_sorted": AUTO,
         "text": _text("Буква базы при ручном вводе.")},
        {"position": [32, 32], "label_position": [32, 43], "text": "А"},
        ["cm_base.html", "245_28_12_1_vvod_nadpisi_obozna.html"],
        ["ibase.html", "ibase_props.html", "ibase_drawtype.html"]),
    "view_arrow": _tool("view_arrow", 18, "Стрелка направления взгляда", ["стрелка взгляда"],
        {**START_END, **LABEL_FIELDS, "end": _point("Вторая точка задаёт направление стрелки. "
                                                 "Фактическую длину берёт КОМПАС из настроек документа."),
         "label_position": _point("Точка привязки надписи стрелки.")},
        {"start": [12, 20], "end": [20, 20], "label_position": [13, 23], "text": "А", "arrow_type": "arrow"},
        ["cm_viewpointer.html", "237_28_9_1_formirovanie_teksta_.html", "239_28_9_3_avtosortirovka_bukve.html"],
        ["iviewpointer.html", "iviewpointer_props.html"], evidence_fields=["direction_deg"]),
    "cut_line": _tool("cut_line", 19, "Линия разреза/сечения", ["линия разреза", "линия сечения"],
        {**LABEL_FIELDS,
         "points": _points("Точки линии разреза по порядку от начала до конца. Две точки для простого разреза.", 2),
         "arrow_side": _enum({"left": True, "right": False}, "Сторона стрелок по направлению от первой точки к последней."),
         "additional_text_side": _enum({"first": True, "last": False}, "Стрелка для дополнительного текста."),
         "first_label_position": _point("Положение надписи у первой стрелки."),
         "last_label_position": _point("Положение надписи у последней стрелки.")},
        {"points": [[12, 22], [66, 22]], "arrow_side": "left", "text": "А"},
        ["liniya_razreza.html", "237_28_9_1_formirovanie_teksta_.html"],
        ["icutline.html", "icutline_props.html", "icutline_points.html", "icutline_arrowpos.html"]),
    "axis_line": _tool("axis_line", 48, "Осевая линия", ["осевая линия"],
        START_END, {"start": [20, 40], "end": [55, 40]},
        ["cm_axedlineseg.html", "fv3931033.html"], ["objtypes.html", "iaxisline.html"]),
    "wave_line": _tool("wave_line", 55, "Волнистая линия", ["волнистая линия", "волнистая линия обрыва"],
        {**START_END, "half_waves_count": _field("integer", "Число полуволн.", minimum=1),
         "direction": _flag("Направление отрисовки по IWaveLine.Direction.")},
        {"start": [20, 45], "end": [56, 45], "half_waves_count": 3, "direction": True},
        ["cm_waveline.html", "259_28_17_1_nastrojka_parametro.html"], ["objtypes.html", "iwaveline.html"]),
    "broken_line": _tool("broken_line", 57, "Линия с изломами", ["линия с изломами", "линия обрыва с изломами"],
        {**START_END, "breaks_count": _field("integer", "Число изломов по IBrokenLine.BreaksCount.", minimum=1),
         "break_displacement": _field("number", "Смещение по IBrokenLine.BreakDisplacement. "
                                      "Положительное значение сдвигает излом к концу."),
         "type_1": _flag("Вариант формы излома по булевому свойству IBrokenLine.Type1.")},
        {"start": [20, 50], "end": [56, 50], "breaks_count": 2, "break_displacement": 1, "type_1": True},
        ["cm_brokenline.html", "264_28_18_1_nastrojka_parametro.html"], ["objtypes.html", "ibrokenline.html"]),
}


def _leader_variant(kind, code, title, extra, example, help_pages, sdk_page):
    return _tool(kind, code, title, [title.lower()],
                 {**BRANCH_FIELDS, "text": _text("Надпись обозначения."), **extra},
                 {"shelf": [50, 60], "branches": [[[26, 40]]], "text": "1", **example},
                 help_pages, ["ibaseleader.html", "ibranchs.html", sdk_page])


for _kind, _code, _title, _extra, _example, _help, _sdk in (
    ("brand_leader", 22, "Обозначение клеймения",
     {"sign_direction": _enum({"left": False, "right": True}, "Направление знака клеймения."),
      "text_on_branch": _text("Текст над ножкой."), "text_under_branch": _text("Текст под ножкой.")},
     {}, ["cm_brandleader.html", "230_28_5_2_nastrojka_otrisovki_.html"], "ibrandleader.html"),
    ("mark_leader", 23, "Обозначение маркировки",
     {"text_on_branch": _text("Текст над ножкой."), "text_under_branch": _text("Текст под ножкой.")},
     {}, ["cm_brandleader.html", "230_28_5_2_nastrojka_otrisovki_.html"], "imarkleader.html"),
    ("change_leader", 46, "Обозначение изменения",
     {"sign_type": _enum(CHANGE_SIGN, "Форма знака изменения по ksChangeLeaderSignEnum."),
      "sign_height_mm": _millimetres("Высота знака изменения."),
      "leader_length_mm": _millimetres("Длина выносной линии."),
      "full_leader_length": _flag("Признак полной длины выносной линии.")},
     {"sign_type": "square"}, ["cm_changeleader.html", "235_28_8_2_nastrojka_otrisovki_.html"], "ichangeleader.html"),
):
    TOOLS[_kind] = _leader_variant(_kind, _code, _title, _extra, _example, _help, _sdk)


# Routes outside this adapter are documented by their installed panel or command.
UI_HELP = {
    "Панель «Обозначения»": ["fv3640968.html", "214_glava28_oboznachenija_eskd.html", "designations_general.html"],
    "Обозначение позиции": ["cm_positionleader.html", "233_28_7_2_nastrojka_otrisovki_.html"],
    "Неуказанная шероховатость": ["cm_sheetrough.html", "manage_unspec_rough_2d.html"],
    "Допуск формы": ["cm_formtolerance.html", "247_28_13_1_formirovanie_tablic.html"],
    "Выносной элемент": ["cm_remote_element.html"],
    "Осевая линия и центры": ["fv3931033.html", "cm_axedlineseg.html", "cm_axedarc.html",
                             "cm_smartaxedlineseg.html", "oboznachenya_centrov_obzor.html",
                             "cm_centre_marker.html", "cm_circular_centres.html", "cm_linear_centres.html"],
    "Условное пересечение": ["cm_condition_intersect.html"],
    "Линии обрыва": ["cm_waveline.html", "259_28_17_1_nastrojka_parametro.html",
                    "cm_brokenline.html", "264_28_18_1_nastrojka_parametro.html"],
    "Обозначения СПДС": ["267_glava29_oboznachenija_spds.html", "mark_reference.html", "414_37_6_liniy_razreza.html",
                        "obozn_uzla.html", "cm_knotnumber.html", "cm_multilineleader.html", "cm_brace.html",
                        "direct_axes.html"],
}

SYMBOLS = "ISymbols2DContainer"
_LEADERS = {"leader": "ILeader", "brand_leader": "IBrandLeader",
            "mark_leader": "IMarkLeader", "change_leader": "IChangeLeader"}
FACTORIES = {
    **{kind: (SYMBOLS, "Leaders", interface) for kind, interface in _LEADERS.items()},
    "drawing_text": ("IDrawingContainer", "DrawingTexts", "IDrawingText"),
    "roughness": (SYMBOLS, "Roughs", "IRough"),
    "datum_base": (SYMBOLS, "Bases", "IBase"),
    "view_arrow": (SYMBOLS, "ViewPointers", "IViewPointer"),
    "cut_line": (SYMBOLS, "CutLines", "ICutLine"),
    "axis_line": (SYMBOLS, "AxisLines", "IAxisLine"),
    "wave_line": (SYMBOLS, "WaveLines", "IWaveLine"),
    "broken_line": (SYMBOLS, "BrokenLines", "IBrokenLine"),
}

_PAIRS = {
    **{kind: {"shelf": ("IBranchs", "X0", "Y0")} for kind in _LEADERS},
    "drawing_text": {"position": ("IDrawingText", "X", "Y")},
    "roughness": {},
    "datum_base": {"position": ("IBase", "X0", "Y0"), "label_position": ("IBase", "BranchX", "BranchY")},
    "view_arrow": {"start": ("IViewPointer", "X1", "Y1"), "end": ("IViewPointer", "X2", "Y2"),
                   "label_position": ("IViewPointer", "TextX", "TextY")},
    "cut_line": {"first_label_position": ("ICutLine", "X1", "Y1"), "last_label_position": ("ICutLine", "X2", "Y2")},
}
_LINE_KINDS = ("axis_line", "wave_line", "broken_line")
for _kind in _LINE_KINDS:
    _interface = FACTORIES[_kind][2]
    _PAIRS[_kind] = {"start": (_interface, "X1", "Y1"), "end": (_interface, "X2", "Y2")}

# Explicit SDK property maps keep variants with different Automation interfaces distinct.
_SCALARS = {
    "leader": {"shelf_direction": ("ILeader", "ShelfDirection", SHELF),
               "sign_type": ("ILeader", "SignType", LEADER_SIGN), "around": ("ILeader", "Arround", bool),
               "parallel": ("ILeader", "ParallelBranch", bool), "auto_sorted": ("ILeader", "AutoSorted", bool)},
    "drawing_text": {"angle_deg": ("IDrawingText", "Angle", float),
                     "allocation": ("IDrawingText", "Allocation", int), "mirrored": ("IDrawingText", "MirrorSymmetry", bool),
                     "horizontal_format": ("IDrawingText", "HFormat", HFORMAT),
                     "vertical_format": ("IDrawingText", "VFormat", bool),
                     "block_width_mm": ("IDrawingText", "Width", float), "block_height_mm": ("IDrawingText", "Height", float),
                     "text_style": ("IText", "Style", int)},
    "roughness": {"sign_type": ("IRoughParams", "SignType", ROUGH_SIGN),
                  "around": ("IRoughParams", "ProcessingByContour", bool),
                  "shelf_direction": ("IRoughParams", "ShelfDirection", SHELF),
                  "arrow_type": ("IRoughParams", "ArrowType", ARROW), "arrow_inside": ("IRoughParams", "ArrowInside", bool)},
    "datum_base": {"draw_type": ("IBase", "DrawType", bool), "auto_sorted": ("IBase", "AutoSorted", bool)},
    "view_arrow": {},
    "cut_line": {"arrow_side": ("ICutLine", "ArrowPos", {"left": True, "right": False}),
                 "additional_text_side": ("ICutLine", "AdditionalTextPos", {"first": True, "last": False})},
    "brand_leader": {"sign_direction": ("IBrandLeader", "Direction", {"left": False, "right": True})},
    "mark_leader": {},
    "change_leader": {"sign_type": ("IChangeLeader", "SignType", CHANGE_SIGN),
                      "sign_height_mm": ("IChangeLeader", "SignHeight", float),
                      "leader_length_mm": ("IChangeLeader", "LeaderLength", float),
                      "full_leader_length": ("IChangeLeader", "FullLeaderLength", bool)},
    "axis_line": {},
    "wave_line": {"half_waves_count": ("IWaveLine", "HalfWavesCount", int),
                  "direction": ("IWaveLine", "Direction", bool)},
    "broken_line": {"breaks_count": ("IBrokenLine", "BreaksCount", int),
                    "break_displacement": ("IBrokenLine", "BreakDisplacement", float),
                    "type_1": ("IBrokenLine", "Type1", bool)},
}
for _kind in _LEADERS:
    _SCALARS[_kind]["arrow_type"] = ("IBaseLeader", "ArrowType", ARROW)
for _kind in ("view_arrow", "cut_line"):
    _interface = FACTORIES[_kind][2]
    _SCALARS[_kind].update({"auto_sorted": (_interface, "AutoSorted", bool),
                            "auto_sheet": (_interface, "AutoSheet", bool),
                            "auto_zone": (_interface, "AutoZone", bool),
                            "arrow_type": (_interface, "ArrowType", ARROW)})

_TEXTS = {
    "leader": {name: ("ILeader", attr) for name, attr in LEADER_TEXT.items()},
    "drawing_text": {"text": ("IText", None)},
    "roughness": {key: ("IRoughParams", attr) for key, attr in (
        ("text", "RoughParamText"), ("process_text", "ProcessText"), ("base_length_text", "BaseLengthText"),
        ("trend_text", "TrendText"))},
    "datum_base": {"text": ("IBase", "Text")},
    "view_arrow": {"text": ("IViewPointer", "Text"), "additional_text": ("IViewPointer", "AdditionalText")},
    "cut_line": {"text": ("ICutLine", "Text"), "additional_text": ("ICutLine", "AdditionalText")},
    "brand_leader": {"text": ("IBrandLeader", "Designation"), "text_on_branch": ("IBrandLeader", "TextOnBranch"),
                     "text_under_branch": ("IBrandLeader", "TextUnderBranch")},
    "mark_leader": {"text": ("IMarkLeader", "Designation"), "text_on_branch": ("IMarkLeader", "TextOnBranch"),
                    "text_under_branch": ("IMarkLeader", "TextUnderBranch")},
    "change_leader": {"text": ("IChangeLeader", "Designation")},
}

for _kind, _tool_info in TOOLS.items():
    _tool_info["coordinate_fields"] = [*_PAIRS[_kind], *(
        field for field in ("points", "branches", "angle_deg")
        if field in _tool_info["parameters"])]
TOOLS["roughness"]["coordinate_fields"].extend(("position", "shelf"))

_REQUIRED = {
    "leader": ("shelf", "branches"), "drawing_text": ("position", "text"),
    "roughness": ("position", "text"), "datum_base": ("position", "label_position"),
    "view_arrow": ("start", "end"), "cut_line": ("points",),
    **{kind: ("shelf", "branches", "text") for kind in _LEADERS if kind != "leader"},
    **{kind: ("start", "end") for kind in _LINE_KINDS},
}


def _invalid(field, message):
    raise CadError("invalid_designation", message, {"field": field})


def _string(value, field):
    if not isinstance(value, str) or "\x00" in value:
        _invalid(field, "Ожидается текстовое поле КОМПАС.")
    return value.replace("\r\n", "\n").replace("\r", "\n")


def _plain_value(value, field, schema):
    kind = schema["type"]
    if kind == "string":
        value = _string(value, field)
    elif kind == "boolean":
        if type(value) is not bool:
            _invalid(field, "Требуется true или false.")
    elif kind == "integer":
        if type(value) is not int or not schema.get("minimum", -2147483648) <= value <= schema.get("maximum", 2147483647):
            _invalid(field, "Ожидается допустимое целое число.")
    elif kind == "number":
        value = number(value, field)
        if "exclusiveMinimum" in schema and value <= schema["exclusiveMinimum"]:
            _invalid(field, "Ожидается положительное значение.")
    if "enum" in schema and value not in schema["enum"]:
        _invalid(field, "Значение отсутствует в перечне вариантов.")
    return value


def _path(value, minimum, projection, field):
    if not isinstance(value, list) or len(value) < minimum:
        _invalid(field, f"Требуется список из не менее чем {minimum} точек.")
    path = [projection.point(item, field) for item in value]
    if any(a == b for a, b in zip(path, path[1:])):
        _invalid(field, "Соседние вершины должны различаться.")
    return path


def normalize(kind, params, projection):
    """Normalize one complete operation into view coordinates and expected readback."""
    fields = TOOLS[kind]["parameters"]
    if not isinstance(params, dict) or params.keys() - fields.keys():
        _invalid(kind, "Проверьте допустимые поля обозначения.")
    for field in _REQUIRED[kind]:
        if field not in params:
            _invalid(field, "Укажите обязательное поле обозначения.")
    result = {}
    for field, value in params.items():
        if field in _PAIRS[kind] or kind == "roughness" and field in ("position", "shelf"):
            value = projection.point(value, field)
        elif field == "points":
            value = _path(value, 2, projection, field)
        elif field == "branches":
            if not isinstance(value, list) or not value:
                _invalid(field, "Укажите хотя бы одно ответвление.")
            value = [_path(branch, 1, projection, field) for branch in value]
        elif field == "branch_from_start":
            if not isinstance(value, list) or any(type(item) is not bool for item in value):
                _invalid(field, "Укажите список логических признаков.")
        else:
            value = _plain_value(value, field, fields[field])
            if field == "angle_deg":
                value = (value + projection.rotation_deg) % 360
        result[field] = value

    if kind in ("leader", "datum_base", "view_arrow", "cut_line"):
        manual = "text_on_shelf" if kind == "leader" else "text"
        auto = result.setdefault("auto_sorted", False)
        if auto and manual in result:
            _invalid(manual, "При автосортировке основную надпись формирует КОМПАС.")
        if kind != "leader" and not auto and not result.get(manual, "").strip():
            _invalid(manual, "Укажите непустую ручную надпись или выберите автосортировку.")
    if kind in ("view_arrow", "cut_line"):
        auto_sheet = result.setdefault("auto_sheet", False)
        auto_zone = result.setdefault("auto_zone", False)
        if (auto_sheet or auto_zone) and "additional_text" in result:
            _invalid("additional_text", "Ручной дополнительный текст доступен при выключенных листе и зоне.")
    if kind in _LEADERS:
        if any(result["shelf"] in branch for branch in result["branches"]):
            _invalid("branches", "Уберите точку полки из массива вершин ответвления.")
    if kind == "leader":
        parallel = result.setdefault("parallel", False)
        if parallel:
            if "branch_from_start" in result or any(len(branch) != 1 for branch in result["branches"]):
                _invalid("branches", "Параллельные ветви задаются наконечниками без изломов и выбора начала.")
            if result.get("shelf_direction", "right") == "none":
                _invalid("shelf_direction", "Для параллельных ветвей выберите направление полки.")
        else:
            starts = result.get("branch_from_start", [True] * len(result["branches"]))
            if len(starts) != len(result["branches"]):
                _invalid("branch_from_start", "Укажите по одному признаку на ответвление.")
            if result.get("shelf_direction") in ("up", "down"):
                _invalid("shelf_direction", "Вертикальная полка относится к параллельным ветвям.")
            result["branch_from_start"] = starts
    if kind in ("view_arrow", *_LINE_KINDS) and result["start"] == result["end"]:
        _invalid("end", "Начало и конец должны различаться.")
    if kind == "roughness":
        shelf = "shelf" in result
        direction = result.setdefault("shelf_direction", "right" if shelf else "none")
        if direction not in (("left", "right") if shelf else ("none",)):
            _invalid("shelf_direction", "Выносной знак требует точку и горизонтальное направление полки.")
        if shelf and result["shelf"] == result["position"]:
            _invalid("shelf", "Начало полки должно отличаться от точки указания.")
        if shelf and "angle_deg" in result:
            _invalid("angle_deg", "У выносного знака ориентацию определяет полка.")
        if not shelf and ({"arrow_type", "arrow_inside"} & result.keys()):
            _invalid("arrow_type", "Параметры стрелки принадлежат выносному знаку.")
    if kind == "datum_base" and result["position"] == result["label_position"]:
        _invalid("label_position", "Разведите точку треугольника и точку надписи.")
    if kind == "drawing_text":
        for enabled, size in ((result.get("horizontal_format", "none") != "none", "block_width_mm"),
                              (result.get("vertical_format", False), "block_height_mm")):
            if enabled != (size in result):
                _invalid(size, "Укажите размер блока вместе с соответствующим форматированием.")
        if "font_name" in result and not result["font_name"].strip():
            _invalid("font_name", "Укажите имя шрифта.")
    if "text" in _REQUIRED[kind] and not result["text"].strip():
        _invalid("text", "Укажите непустой текст.")
    expected = deepcopy(result)
    if kind == "view_arrow":
        expected["direction_deg"] = _direction(expected["start"], expected.pop("end"))
    return result, expected


def _direction(start, end):
    return math.degrees(math.atan2(end[1] - start[1], end[0] - start[0])) % 360


def _bound(port, raw):
    @cache
    def interface(name):
        return port.cast(raw, name)
    return interface


def _bool(value):
    if type(value) not in (int, bool) or value not in (0, 1, -1):
        raise ValueError("Не прочитан логический параметр SDK.")
    return bool(value)


def _decode(value, conversion, field):
    if isinstance(conversion, dict):
        if type(next(iter(conversion.values()))) is bool:
            value = _bool(value)
        for name, code in conversion.items():
            if code == value:
                return name
        raise ValueError(f"Значение SDK {value!r} отсутствует в перечне вариантов поля {field}.")
    if conversion is bool:
        return _bool(value)
    if conversion is float:
        value = number(value, field)
        return value % 360 if field == "angle_deg" else value
    if conversion is str:
        return _string(value, field)
    return int(value)


def _read_point(obj, x, y, field):
    return point([getattr(obj, x), getattr(obj, y)], field)


def _text_slot(bound, spec):
    interface, prop = spec
    obj = bound(interface)
    return obj if prop is None else getattr(obj, prop)


def _pairs(value, field):
    if not isinstance(value, (tuple, list)) or len(value) % 2:
        raise ValueError("Ожидается массив пар координат SDK.")
    return [point(value[index:index + 2], field) for index in range(0, len(value), 2)]


def _doubles(port, points):
    values = tuple(coordinate for pair in points for coordinate in pair)
    desktop = getattr(port, "desktop", None)
    if desktop is None:
        return values  # The model port consumes the same ordered doubles.
    com = desktop.pythoncom
    return desktop.com.VARIANT(com.VT_ARRAY | com.VT_R8, values)


def _text_lines(text):
    for i in range(int(text.Count)):
        line = text.TextLine(i)
        yield [line.TextItem(j) for j in range(int(line.Count))]


def _text_runs(port, text):
    result = []
    for line in _text_lines(text):
        runs = []
        for item in line:
            font = port.cast(item, "ITextFont")
            values = {key: _decode(getattr(font, attr), bool if key in ("bold", "italic", "underline") else
                                  str if key == "font_name" else int if key == "font_color" else float, key)
                      for key, attr in FONT_ATTRS.items()}
            runs.append({"text": _string(item.Str, "text"), "item_type": int(item.ItemType), **values})
        result.append(runs)
    return result


def _uniform(runs, field):
    values = {item[field] for line in runs for item in line}
    if len(values) == 1:
        return values.pop()
    return None


def _check_type(kind, raw):
    if int(raw.DrawingObjectType) != TOOLS[kind]["type_number"]:
        raise CadError("designation_type_mismatch", "Переданный объект имеет другой нативный тип.")


def read(kind, port, raw, view):
    """Read IDrawingObject independently of the requested values and without writes."""
    _check_type(kind, raw)
    bound = _bound(port, raw)
    result, warnings = {}, {}

    def put(field, reader):
        try:
            result[field] = reader()
        except Exception as exc:
            warnings[field] = str(exc) or type(exc).__name__

    for field, (interface, x, y) in _PAIRS[kind].items():
        put(field, lambda: _read_point(bound(interface), x, y, field))
    for field, (interface, prop, conversion) in _SCALARS[kind].items():
        put(field, lambda: _decode(getattr(bound(interface), prop), conversion, field))
    for field, spec in _TEXTS.get(kind, {}).items():
        put(field, lambda: _string(_text_slot(bound, spec).Str, field))
    if kind in ("datum_base", "roughness"):
        from .native_drawing import reference

        try:
            base = bound("IBase" if kind == "datum_base" else "IRough").BaseObject
        except AttributeError:
            pass  # An adapter without this SDK property cannot attest a free annotation.
        except Exception as exc:
            warnings["base_ref"] = str(exc)
        else:
            put("base_ref", lambda: reference(base) if base is not None else None)
    if kind == "roughness" and "shelf_direction" in result:
        shelf = result["shelf_direction"] != "none"
        attrs = ("BranchX0", "BranchY0") if shelf else ("ShelfX", "ShelfY")
        put("position", lambda: _read_point(bound("IRough"), *attrs, "position"))
        if shelf:
            put("shelf", lambda: _read_point(bound("IRough"), "ShelfX", "ShelfY", "shelf"))
        put("angle_deg", lambda: _decode(bound("IRough").Angle, float, "angle_deg"))
    if kind in _LEADERS:
        put("branches", lambda: [_pairs(bound("IBranchs").BranchPoints(i), "branches")
                                 for i in range(int(bound("IBranchs").BranchCount))])
        if "branches" in result and hasattr(bound("IBranchs"), "GetBaseObject"):
            from .native_drawing import reference

            def branch_refs():
                refs = []
                for i in range(len(result["branches"])):
                    owner = bound("IBranchs").GetBaseObject(i)
                    refs.append(None if owner is None else reference(owner))
                return refs

            put("branch_base_refs", branch_refs)
    if kind == "leader" and result.get("parallel") is not True:
        put("branch_from_start", lambda: [_bool(bound("ILeader").BranchBegin(i))
                                         for i in range(int(bound("IBranchs").BranchCount))])
    if kind == "cut_line":
        put("points", lambda: _pairs(bound("ICutLine").Points, "points"))
    if kind == "view_arrow" and {"start", "end"} <= result.keys():
        put("direction_deg", lambda: _direction(result["start"], result["end"]))
    if kind == "drawing_text":
        put("is_text_mark", lambda: _bool(bound("IDrawingText").IsTextMark))
        put("text_runs", lambda: _text_runs(port, bound("IText")))
        if "text_runs" in result:
            for field in FONT_ATTRS:
                value = _uniform(result["text_runs"], field)
                if value is not None:
                    result[field] = value
    if warnings:
        result["_warnings"] = warnings
    return result


def _confirmed(value, action):
    if not _bool(value):
        raise CadError("native_update_failed", f"КОМПАС не подтвердил действие «{action}».")


def _branch_write(port, branch, points, index):
    if index < int(branch.BranchCount):
        branch.SetBranchPoints(index, _doubles(port, points))
    elif len(points) == 1:
        _confirmed(branch.AddBranchByPoint(index, *points[0]), "добавить прямое ответвление")
    else:
        _confirmed(branch.AddBranch(index, _doubles(port, points)), "добавить ответвление с изломом")


def _write_roughness(bound, view, params):
    obj = bound("IRough")
    position = params["position"]
    if "shelf" in params:
        # BranchX0/Y0 place the tip. Writing ShelfX/Y would move that tip
        # again. The SDK length uses sheet millimetres and angle uses view axes.
        obj.BranchX0, obj.BranchY0 = position
        settings = bound("IRoughParams")
        settings.LeaderLength = math.dist(position, params["shelf"]) * number(view.Scale, "scale")
        settings.LeaderAngle = _direction(position, params["shelf"])
    else:
        obj.ShelfX, obj.ShelfY = position
        if "angle_deg" in params:
            obj.Angle = params["angle_deg"]


def _write(kind, port, view, raw, params):
    _check_type(kind, raw)
    raw.DrawingObjectParamType = -7
    if int(raw.DrawingObjectParamType) != -7:
        raise CadError("coordinate_frame_unavailable", "Не подтверждена система координат физического вида.")
    bound = _bound(port, raw)
    if kind == "drawing_text" and _bool(bound("IDrawingText").IsTextMark):
        raise CadError("ui_required", "Измените связанную текстовую метку в её штатном редакторе.")
    # Mode flags precede geometry and text because KOMPAS can regenerate dependent content.
    for field, (interface, prop, conversion) in _SCALARS[kind].items():
        if kind in _LINE_KINDS:
            continue
        if field in params:
            value = params[field]
            setattr(bound(interface), prop, conversion[value] if isinstance(conversion, dict) else value)
    if kind == "roughness":
        _write_roughness(bound, view, params)
    if kind == "cut_line" and "points" in params:
        bound("ICutLine").Points = _doubles(port, params["points"])
    for field, (interface, x, y) in _PAIRS[kind].items():
        if field in params:
            obj = bound(interface)
            setattr(obj, x, params[field][0])
            setattr(obj, y, params[field][1])
    if kind in _LINE_KINDS:
        for field, (interface, prop, _) in _SCALARS[kind].items():
            if field in params:
                setattr(bound(interface), prop, params[field])
    if kind in _LEADERS and "branches" in params:
        branches = bound("IBranchs")
        for i in range(int(branches.BranchCount) - 1, len(params["branches"]) - 1, -1):
            _confirmed(branches.DeleteBranch(i), "удалить лишнее ответвление")
        for i, points in enumerate(params["branches"]):
            _branch_write(port, branches, points, i)
        for i, start in enumerate(params.get("branch_from_start", ())):
            bound("ILeader").SetBranchBegin(i, start)
    for field, spec in _TEXTS.get(kind, {}).items():
        if field in params:
            slot = _text_slot(bound, spec)
            if _string(slot.Str, field) != params[field]:
                slot.Str = params[field].replace("\n", "\r\n")
    if kind == "drawing_text" and FONT_ATTRS.keys() & params.keys():
        for line in _text_lines(bound("IText")):
            for item in line:
                font = port.cast(item, "ITextFont")
                for field, prop in FONT_ATTRS.items():
                    if field in params:
                        setattr(font, prop, params[field])
                _confirmed(item.Update(), "изменить шрифт компонента строки")
    _confirmed(raw.Update(), "сохранить параметры обозначения")
    _check_type(kind, raw)


def _reference(raw):
    value = int(raw.Reference)
    if value <= 0:
        raise CadError("native_update_failed", "КОМПАС не возвратил ссылку обозначения.")
    return str(value)


def create(kind, port, view, params, bindings, *, collection_cache=None):
    from .native_drawing import creation_collection

    container, name, _ = FACTORIES[kind]
    collection = creation_collection(port, view, container, name, collection_cache)
    obj = collection.Add(TOOLS[kind]["type_number"]) if kind in _LEADERS else collection.Add()
    raw = port.cast(obj, "IDrawingObject")
    _write(kind, port, view, raw, params)
    return _reference(raw)


def update(kind, port, view, raw, params, bindings):
    _check_type(kind, raw)
    ref = _reference(raw)
    _write(kind, port, view, raw, params)
    if _reference(raw) != ref:
        raise CadError("native_update_failed", "После обновления изменилась ссылка обозначения.")
    return ref
