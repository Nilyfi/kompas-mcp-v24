"""Small API7 patches for built-in operations that have their own construction path."""

from . import dimension_label
from .common import CadError
from .detail_geometry import DIMENSION_HEADS, HEAD_FIELDS, write_dimension_heads


SPECS = {
    kind: {"type_number": code, "parameters": {"style": {}}}
    for kind, code in (("line", 1), ("circle", 2), ("arc", 3), ("spline", 80))
}
SPECS["dimension"] = {"type_number": 9, "parameters": {
    "kind": {}, "dimension_label": {}, **{key: {} for key in HEAD_FIELDS}}}


def normalize(kind, params, projection):
    from .native_drawing import named_style, STYLES

    if kind == "dimension":
        if params.get("kind") != "linear":
            raise CadError("unsupported_edit", "Редактирование надписи и стрелок доступно для линейного размера.")
        if not {"dimension_label", *HEAD_FIELDS} <= params.keys():
            raise CadError("scope_unobservable", "Не прочитаны надпись или стрелки линейного размера.")
        if any(not isinstance(params[k], str) or params[k] not in DIMENSION_HEADS for k in HEAD_FIELDS):
            raise CadError("invalid_parameters", "Проверьте типы наконечников линейного размера.")
        values = {**params, "dimension_label": dimension_label.normalize(params["dimension_label"])}
    else:
        style = params.get("style")
        if not isinstance(style, str):
            raise CadError("unsupported_style", "Укажите имя стандартного стиля линии.")
        values = {"style": STYLES[named_style(style)]}
    return values, dict(values)


def read(kind, port, raw, view):
    from .native_drawing import properties

    warnings = {}
    observed = properties(port, raw, SPECS[kind]["type_number"], view, warnings.__setitem__, read_only=True)
    if warnings:
        raise CadError("scope_unobservable", "Не подтверждены свойства объекта перед правкой.", {"warnings": warnings})
    return observed


def update(kind, port, view, raw, params, bindings):
    from .native_drawing import TYPES, named_style, reference, sdk_flag

    code = SPECS[kind]["type_number"]
    if int(raw.DrawingObjectType) != code or int(raw.DrawingObjectParamType) != -7:
        raise CadError("invalid_target", "Для правки не подтверждён тип или система координат объекта.")
    if kind == "dimension":
        if params.keys() & HEAD_FIELDS.keys():
            write_dimension_heads(port.cast(raw, "IDimensionParams"), params)
        if "dimension_label" in params:
            text = port.cast(raw, "IDimensionText")
            label = params["dimension_label"]
            before = dimension_label.read(text)
            # Assigning ITextLine.Str rebuilds formatted runs. Leave unrelated
            # slots and the measured nominal alone when only a suffix is edited.
            if before["auto_nominal"] != label["auto_nominal"]:
                text.AutoNominalValue = label["auto_nominal"]
            if before["sign"] != label["sign"]:
                text.Sign = label["sign"]
            if "sign_font" in label and before.get("sign_font") != label["sign_font"]:
                text.SignFont = label["sign_font"]
            for field, attr in (("prefix", "Prefix"), ("suffix", "Suffix"), ("text_under", "TextUnder"),
                                ("nominal_text", "NominalText")):
                if field in label and before.get(field) != label[field]:
                    getattr(text, attr).Str = label[field]
    else:
        port.cast(raw, TYPES[code][3]).Style = named_style(params["style"])
    if not sdk_flag(raw.Update()):
        raise CadError("native_update_failed", "КОМПАС не подтвердил изменение оформления.")
    return reference(raw)
