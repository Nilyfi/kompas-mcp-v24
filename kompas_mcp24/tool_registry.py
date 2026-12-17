"""Public contracts shared by command discovery, planning, native IO and in-place edits."""
from functools import cache
from importlib import import_module

from .common import CadError


PROVIDERS = ("remote_element", "designations", "detail_geometry", "rectangle", "tolerance")


@cache
def operations():
    result = {}
    for name in PROVIDERS:
        module = import_module(f"{__package__}.{name}")
        for kind, definition in module.TOOLS.items():
            if kind in result:
                raise RuntimeError(f"Duplicate CAD operation: {kind}")
            result[kind] = (module, definition)
    return result


@cache
def type_names():
    result = {}
    for kind, (_, spec) in operations().items():
        code = spec["type_number"]
        if code in result:
            raise RuntimeError(f"Duplicate drawing object type: {code}")
        result[code] = kind
    return result


def edit_entry(kind):
    from . import native_corrections

    if kind in native_corrections.SPECS:
        return native_corrections, native_corrections.SPECS[kind]
    return operations().get(kind)


def spec_for(kind):
    item = operations().get(kind)
    if item is None:
        raise CadError("unsupported_operation", "У операции нет типизированного исполнителя.", {"operation": kind})
    return item[1]


def normalize(kind, params, projection):
    module, definition = operations()[kind]
    if not isinstance(params, dict) or set(params) - set(definition["parameters"]):
        raise CadError("unknown_parameters", "Проверьте параметры по карточке команды.", {"operation": kind})
    return module.normalize(kind, params, projection)


def capabilities():
    result = {}
    for kind, (module, definition) in operations().items():
        fields = {"native_type", *definition["parameters"], *definition.get("evidence_fields", ())}
        fields.difference_update(definition.get("input_only_fields", ()))
        result[kind] = {"writers": ["api"], "readers": {field: ["api"] for field in sorted(fields)},
                        "status": "documented", "edit": callable(getattr(module, "update", None))}
        if "edit_fields" in definition:
            result[kind]["edit_fields"] = list(definition["edit_fields"])
    return result


def comparison(kind, field, value):
    """Nested geometric readings get numerical tolerance; labels and enum choices stay exact."""
    item = operations().get(kind)
    if not item:
        return None
    schema = item[1]["parameters"].get(field, {})
    if not isinstance(schema, dict):
        schema = {}
    unit = schema.get("units", schema.get("unit"))
    if unit in ("deg", "degrees", "градусы", "°") or field.endswith("_deg"):
        return "deg", 0.001
    if unit in ("mm", "мм") or field in item[1].get("coordinate_fields", ()):
        return "mm", 0.000001
    if isinstance(value, (list, dict)) or type(value) is float:
        return None, 0.000001
    return None, 0.0
