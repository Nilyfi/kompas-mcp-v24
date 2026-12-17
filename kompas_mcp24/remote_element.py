"""Native КОМПАС-3D v24 mechanical detail callout (ksDrRemoteElement, type 47)."""

from math import dist, isfinite

from .common import CadError
from .geometry import number, point


TYPE_NUMBER = 47
FORMS = {"circle": 0, "rectangle": 1, "rounded_rectangle": 2}
DIRECTIONS = {"left": -1, "right": 1, "up": 2, "down": 3}
SHEET_ANGLES = {"right": 0, "up": 90, "left": 180, "down": 270}
FORM_NAMES = {code: name for name, code in FORMS.items()}
DIRECTION_NAMES = {code: name for name, code in DIRECTIONS.items()}

HELP_ROOT = "https://help.ascon.ru/KOMPAS/24/ru-RU/"
SDK_ROOT = "https://help.ascon.ru/KOMPAS_SDK/24/ru-RU/"
COMMAND = "cm_remote_element.html"
OPTIONS = "nastroyka_otrisovki_vynosnogo_elementa.html"
TEXT_HELP = "237_28_9_1_formirovanie_teksta_.html"
PANEL = "Черчение → Обозначения → Выносной элемент → Панель параметров"


def _point_field(description):
    return {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2,
            "units": "mm", "description": description}


def _length_field(description, *, zero=False):
    return {"type": "number", "units": "mm", "minimum" if zero else "exclusiveMinimum": 0,
            "description": description}


PARAMETERS = {
    "center": _point_field("Центр ограничивающего контура. Обязателен."),
    "form": {"type": "string", "enum": list(FORMS), "default": "circle",
             "description": "Форма контура. Стороны обеих прямоугольных форм параллельны осям физического вида."},
    "radius": _length_field("Радиус окружности. Для circle укажите одно из radius, diameter, through."),
    "diameter": _length_field("Диаметр окружности. После построения геометрия читается по радиусу."),
    "through": _point_field("Точка на окружности. Вместе с center задаёт радиус."),
    "width": _length_field("Ширина для rectangle, расстояние между центрами полуокружностей для rounded_rectangle."),
    "height": _length_field("Полная высота контура для rectangle или rounded_rectangle."),
    "fillet_radius": _length_field("Скругление углов для rectangle. По умолчанию 0, максимум половина меньшей стороны.",
                                  zero=True),
    "shelf_start": _point_field("Точка излома между выноской и полкой. Обязательна."),
    "shelf_direction": {"type": "string", "enum": list(DIRECTIONS), "default": "right",
                        "description": "Направление от начала полки по осям листа. Угол относительно вида зависит от поворота вида."},
    "text": {"type": "string", "description": "Строка обозначения на полке. Поле обязательно при auto_sorted=false."},
    "auto_sorted": {"type": "boolean", "description": "Автосортировка букв. По умолчанию включена при отсутствии text."},
    "additional_text": {"type": "string",
                        "description": "Дополнение в том же обозначении. Ручной ввод доступен при auto_sheet=false и auto_zone=false."},
    "auto_sheet": {"type": "boolean", "default": False,
                   "description": "Показывать лист связанного вида. Значение вычисляется при наличии связи."},
    "auto_zone": {"type": "boolean", "default": False,
                  "description": "Показывать зону связанного вида. Значение вычисляется при наличии связи."},
}

TOOLS = {
    "remote_element": {
        "type_number": TYPE_NUMBER,
        "title": "Выносной элемент",
        "parameters": PARAMETERS,
        "sources": [HELP_ROOT + COMMAND, HELP_ROOT + OPTIONS, HELP_ROOT + TEXT_HELP,
                    SDK_ROOT + "iremoteelement.html", SDK_ROOT + "iremoteelements_add.html",
                    SDK_ROOT + "iunitmarking_props.html", SDK_ROOT + "iremoteelement_props.html",
                    SDK_ROOT + "iautonumerationmanager.html", SDK_ROOT + "objtypes.html",
                    HELP_ROOT + "1373_1_3_1_dobavlenie_obj_v_gruppu_num.html"],
        "help_ids": [COMMAND, OPTIONS],
        "example": {"id": "detail_callout", "op": "remote_element", "center": [48, 112],
                    "form": "circle", "diameter": 24, "shelf_start": [78, 137],
                    "shelf_direction": "right", "text": "А"},
        "evidence_fields": ["diameter", "shelf_angle_deg"],
        "input_only_fields": ["through"],
        "ui_parameters": {
            "circle_input_mode": {
                "type": "string", "enum": ["diameter", "radius"], "condition": "Форма контура: Окружность",
                "description": "Кнопки «Параметр окружности» меняют способ ввода размера.",
                "ui_path": PANEL + " → Форма контура → Окружность → Параметр окружности",
                "observation": "Во время задания контура проверьте выбранную кнопку и подпись числового поля. После создания измерьте контур.",
            },
            "formatted_text": {
                "type": "string", "condition": "Доступно ручное редактирование соответствующего текстового поля",
                "description": "Подпроцесс «Текст» позволяет менять шрифт, размер и цвет. Форматирование символов требует наблюдения в КОМПАСе.",
                "ui_path": PANEL + " → Текст → надпись на фантоме",
                "observation": "Повторно откройте редактирование объекта и выделите интересующие символы в поле на фантоме.",
            },
            "shelf_end": {
                **_point_field("Конец полки вычисляет КОМПАС по надписи и направлению. Для него нет отдельного поля ввода."),
                "read_only": True,
                "observation": "На сохранённом чертеже измерьте конец отрезка штатной полки относительно начала, например по растру КОМПАСа с привязкой к листу.",
            },
            "shelf_length": {
                **_length_field("Штатная длина отрезка полки зависит от начертания надписи."),
                "read_only": True,
                "observation": "На отдельной копии разрушьте обозначение и измерьте отрезок полки по двум его концам.",
            },
            "shelf_angle_deg": {
                "type": "number", "units": "deg", "read_only": True,
                "description": "Угол отрезка полки по оси X вида следует из кнопки «Полка» и угла вида. Наклон соединительной линии определяется положением начала полки относительно контура.",
                "ui_path": PANEL + " → Полка",
                "observation": "Выберите одно из четырёх направлений и проверьте направление отрезка на чертеже.",
            },
        },
    },
}


def _invalid(message, field):
    return CadError("invalid_remote_element", message, {"field": field})


def _text(value, field):
    if not isinstance(value, str) or any(char in value for char in "\x00\r\n"):
        raise _invalid("Нужна одна строка текста.", field)
    return value


def _size(value, field, *, zero=False):
    value = number(value, field)
    if value < 0 or (not zero and not value):
        raise _invalid("Недопустимый размер контура.", field)
    return value


def _choice(value, values, field):
    if not isinstance(value, str) or value not in values:
        raise _invalid("Выберите один из доступных вариантов параметра.", field)
    return value


def _shelf_angle(direction, view_angle):
    return (SHEET_ANGLES[direction] - view_angle) % 360


def normalize(kind, params, projection):
    """Reduce input alternatives to one geometry in physical view millimetres."""
    for field in params:
        if field not in PARAMETERS:
            raise _invalid("Недоступный параметр выносного элемента.", field)
    form = _choice(params.get("form", "circle"), FORMS, "form")
    direction = _choice(params.get("shelf_direction", "right"), DIRECTIONS, "shelf_direction")
    center = projection.point(params.get("center"), "center")
    start = projection.point(params.get("shelf_start"), "shelf_start")
    if start == center:
        raise _invalid("Разместите начало полки отдельно от центра контура.", "shelf_start")
    result = {"form": form, "center": center, "shelf_start": start, "shelf_direction": direction}
    circle_fields = ("radius", "diameter", "through")
    used = [field for field in circle_fields if field in params]
    if form == "circle":
        if len(used) != 1 or any(field in params for field in ("height", "width", "fillet_radius")):
            raise _invalid("Для окружности укажите ровно одно из radius, diameter и through.", "form")
        field = used[0]
        if field == "through":
            radius = dist(center, projection.point(params["through"], "through"))
        else:
            length = projection.length(params[field], field)
            radius = length / 2 if field == "diameter" else length
        result["radius"] = _size(radius, "radius")
    else:
        if used or (form == "rounded_rectangle" and "fillet_radius" in params):
            raise _invalid("Поля размеров должны соответствовать выбранной форме контура.", "form")
        result["width"] = projection.length(params.get("width"), "width")
        result["height"] = projection.length(params.get("height"), "height")
        if form == "rectangle":
            fillet = _size(params.get("fillet_radius", 0), "fillet_radius", zero=True)
            fillet = projection.length(fillet, "fillet_radius") if fillet else 0.0
            if fillet > min(result["width"], result["height"]) / 2:
                raise _invalid("Скругление превышает половину меньшей стороны.", "fillet_radius")
            result["fillet_radius"] = fillet

    for field, default in (("auto_sorted", "text" not in params), ("auto_sheet", False), ("auto_zone", False)):
        flag = params.get(field, default)
        if type(flag) is not bool:
            raise _invalid("Требуется логическое значение.", field)
        result[field] = flag
    if result["auto_sorted"]:
        if "text" in params:
            raise _invalid("Ручное обозначение задаётся при auto_sorted=false.", "text")
    else:
        result["text"] = _text(params.get("text"), "text")
    if result["auto_sheet"] or result["auto_zone"]:
        if "additional_text" in params:
            raise _invalid("Ручное дополнение задаётся при выключенных auto_sheet и auto_zone.", "additional_text")
    else:
        result["additional_text"] = _text(params.get("additional_text", ""), "additional_text")

    expected = {**result, "shelf_angle_deg": _shelf_angle(direction, projection.target["angle_deg"])}
    if form == "circle":
        expected["diameter"] = _size(result["radius"] * 2, "diameter")
    return result, expected


def _read_bool(value, field):
    if type(value) not in (int, bool) or value not in (-1, 0, 1):
        raise ValueError(f"SDK не вернул логическое значение {field}.")
    return bool(value)


def _read_text(text):
    value = text.Str
    if not isinstance(value, str):
        raise ValueError("SDK не вернул строку текста.")
    return value


def _dimensions(form):
    if form == "circle":
        return (("radius", "Radius"),)
    if form == "rectangle":
        return (("width", "Width"), ("height", "Height"), ("fillet_radius", "FilletRadius"))
    return (("width", "Width"), ("height", "Height"))


def _observed(properties, field):
    if field not in properties:
        raise CadError("remote_element_readback_incomplete",
                       "Для частичной правки сначала прочитайте текущее свойство выносного элемента.",
                       {"field": field})
    return properties[field]


def edit_parameters(kind, properties, patch):
    """Merge a patch in view coordinates using only active, observed inputs."""
    result = dict(patch)
    for field in ("form", "center", "shelf_start", "shelf_direction", "auto_sheet", "auto_zone"):
        if field not in result:
            result[field] = _observed(properties, field)
    form = _choice(result["form"], FORMS, "form")
    if form == properties.get("form"):
        if form == "circle":
            if not {"radius", "diameter", "through"} & result.keys():
                result["radius"] = _observed(properties, "radius")
        else:
            for field, _ in _dimensions(form):
                if field not in result:
                    result[field] = _observed(properties, field)

    if "auto_sorted" not in result:
        result["auto_sorted"] = False if "text" in patch else _observed(properties, "auto_sorted")
    if result["auto_sorted"] is False and "text" not in patch and properties.get("auto_sorted") is False:
        result["text"] = _observed(properties, "text")
    manual_extra = result["auto_sheet"] is False and result["auto_zone"] is False
    was_manual = properties.get("auto_sheet") is False and properties.get("auto_zone") is False
    if manual_extra and was_manual and "additional_text" not in patch:
        result["additional_text"] = _observed(properties, "additional_text")
    return result


def read(kind, port, raw, view):
    """Read a fresh handle under the caller's view matrix."""
    obj = port.cast(raw, "IRemoteElement")
    actual, warnings = {}, {}

    def observe(field, getter):
        try:
            actual[field] = getter()
        except Exception as exc:
            warnings[field] = str(exc)

    observe("center", lambda: point([obj.Xc, obj.Yc], "center"))
    observe("shelf_start", lambda: point([obj.ShelfX, obj.ShelfY], "shelf_start"))
    observe("shelf_direction", lambda: DIRECTION_NAMES[obj.ShelfDirection])
    observe("form", lambda: FORM_NAMES[obj.Form])
    if "shelf_direction" in actual:
        observe("shelf_angle_deg", lambda: _shelf_angle(actual["shelf_direction"], number(view.Angle, "view.angle_deg")))
    else:
        warnings["shelf_angle_deg"] = "Направление полки недоступно."
    for field, member in (("auto_sorted", "AutoSorted"), ("auto_sheet", "AutoSheet"), ("auto_zone", "AutoZone")):
        observe(field, lambda: _read_bool(getattr(obj, member), field))
    observe("text", lambda: _read_text(obj.TextUp))
    observe("additional_text", lambda: _read_text(obj.AdditionalText))
    if "form" in actual:
        for field, member in _dimensions(actual["form"]):
            observe(field, lambda: _size(number(getattr(obj, member), field) / _size(view.Scale, "view.scale"), field,
                                         zero=field == "fillet_radius"))
    if actual.get("form") == "circle":
        if "radius" in actual:
            observe("diameter", lambda: _size(2 * actual["radius"], "diameter"))
        else:
            warnings["diameter"] = "Радиус окружности недоступен."
    if warnings:
        actual["_warnings"] = warnings
    return actual


def _reference(obj):
    value = obj.Reference
    if type(value) is not int or value <= 0:
        raise CadError("native_update_failed", "КОМПАС не вернул ссылку на выносной элемент.")
    return str(value)


def _write(obj, view, params, *, defer_autosort=False):
    form = params["form"]
    # v24 keeps sizes of this symbol in sheet mm; only the two points follow
    # the drawing object's coordinate matrix. The shelf direction is a sheet axis.
    scale = _size(view.Scale, "view.scale")
    sizes = {member: params[field] * scale for field, member in _dimensions(form)}
    if any(not isfinite(value) or value < 0 or (not value and member != "FilletRadius")
           for member, value in sizes.items()):
        raise _invalid("Невозможно пересчитать размеры выносного элемента в миллиметры листа.", "form")
    obj.Form = FORMS[form]
    obj.Xc, obj.Yc = params["center"]
    obj.ShelfX, obj.ShelfY = params["shelf_start"]
    obj.ShelfDirection = DIRECTIONS[params["shelf_direction"]]
    for member, value in sizes.items():
        setattr(obj, member, value)

    if not params["auto_sorted"] and _read_text(obj.TextUp) != params["text"]:
        obj.TextUp.Str = params["text"]
    obj.AutoSorted = params["auto_sorted"] and not defer_autosort
    obj.AutoSheet, obj.AutoZone = params["auto_sheet"], params["auto_zone"]
    if "additional_text" in params and _read_text(obj.AdditionalText) != params["additional_text"]:
        obj.AdditionalText.Str = params["additional_text"]
    if not obj.Update():
        raise CadError("native_update_failed", "КОМПАС не подтвердил изменение выносного элемента.")


def _set_view_matrix(obj):
    obj.DrawingObjectParamType = -7
    if int(obj.DrawingObjectParamType) != -7:
        raise CadError("coordinate_frame_unavailable", "Не подтверждена запись в системе координат вида.")


def create(kind, port, view, params, bindings):
    raw = port.cast(view, "ISymbols2DContainer").RemoteElements.Add()
    obj = port.cast(raw, "IRemoteElement")
    _set_view_matrix(obj)
    _write(obj, view, params)
    return _reference(obj)


def update(kind, port, view, raw, params, bindings):
    if int(raw.DrawingObjectType) != TYPE_NUMBER:
        raise CadError("invalid_target", "Указанный объект не является выносным элементом.")
    ref = _reference(raw)
    obj = port.cast(raw, "IRemoteElement")
    group = None
    if params["auto_sorted"] and not obj.AutoSorted:
        # IView.Parent is the owning 2D document. Attach assigns the actual label
        # and persists the association. A bare AutoSorted setter cannot do so.
        manager = port.cast(view.Parent, "IAutoNumerationManager")
        group = manager.NumericGroup("#Автосортировка")
        if group is None or not group.IsSystem or not group.IsEnableAdd(obj):
            raise CadError("autosort_unavailable", "Группа «#Автосортировка» не принимает это обозначение.")
    previous = int(obj.DrawingObjectParamType)
    try:
        _set_view_matrix(obj)
        _write(obj, view, params, defer_autosort=group is not None)
        if _reference(obj) != ref:
            raise CadError("native_update_failed", "Ссылка на выносной элемент изменилась при обновлении.")
        if group is not None:
            if not group.Attach(obj) or not group.IsExist(obj) or _reference(obj) != ref:
                raise CadError("native_update_failed", "КОМПАС не подтвердил включение выносного элемента в автосортировку.")
        return ref
    finally:
        if previous != -7:
            obj.DrawingObjectParamType = previous
