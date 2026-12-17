"""Import explicitly bound legacy drawing data. This module only consumes JSON."""

from .common import CadError, digest
from .geometry import is_point
from .planning import _array, _error, _fields, _frame, _name, _names


COLLECTIONS = {
    "paths":None, "thin":None, "axes":None, "circles":"circle", "arcs":"arc",
    "splines":"spline", "hatches":"hatch", "positions":"position_leader",
    "dimensions":"dimension", "center_marks":"center_mark", "operations":None,
}
DEFAULT_STYLE = {"paths":"Основная", "thin":"Тонкая", "axes":"Осевая"}


def _sections(source):
    sections = {}
    for key in ("main","annotate"):
        if key in source:
            sections[key] = source[key]
    views = source.get("views", {})
    if not isinstance(views,dict):
        _error("ambiguous_binding", "Для старых видов нужны именованные разделы.")
    for key, section in views.items():
        _name(key,"legacy.view")
        if key in ("main", "annotate"):
            _error("ambiguous_binding", "Имя вида совпадает с именем раздела.", section=key)
        sections[key] = section
    return sections


def _binding(bindings, key):
    if not isinstance(bindings,dict) or key not in bindings:
        _error("ambiguous_binding", "Для раздела нужны логический вид и система координат.", section=key)
    value = bindings[key]
    _fields(value, {"view","frame","group"}, "binding." + key)
    if "view" not in value or "frame" not in value:
        _error("ambiguous_binding", "Привязка раздела неполна.", section=key)
    result = {"view":_name(value["view"],"view"), "frame":_frame(value["frame"])}
    if "group" in value:
        result["group"] = _name(value["group"],"group")
    return result


def _element(key, raw, section, collection, n, binding, revision, **origin):
    return {"id":key, "raw":raw, "collection":collection, "binding":binding,
            "provenance":{"source_revision":revision, "section":section, "collection":collection,
                          "index":n, "source_id":key, **origin}}


def _collect(source, bindings, revision):
    result = {}
    for section, data in _sections(source).items():
        if isinstance(data,list):
            data = {"operations":data}
        _fields(data,COLLECTIONS,"legacy." + section)
        for collection, rows in data.items():
            for n, raw in enumerate(_array(rows, "legacy." + collection)):
                binding = _binding(bindings,section)
                default = f"{section}.{collection}.{n+1}"
                key = _name(raw.get("id",default) if isinstance(raw,dict) else default, "id")
                if key in result:
                    _error("duplicate_id","В старом описании повторяется идентификатор.",operation=key)
                result[key] = _element(key,raw,section,collection,n,binding,revision)
    return result


def _apply_corrections(records, corrections, bindings, base):
    seen = {base}
    for n, change in enumerate(_array(corrections,"legacy.corrections")):
        _fields(change,{"base_revision","source_revision","binding","replaces","operations"}, "correction")
        if change.get("base_revision") != base:
            _error("revision_conflict","Поправка относится к другой редакции.", expected=base, observed=change.get("base_revision"))
        revision = _name(change.get("source_revision"),"source_revision")
        if revision in seen:
            _error("revision_conflict","Редакция поправки уже встречалась.", revision=revision)
        seen.add(revision)
        section = _name(change.get("binding"),"binding")
        binding = _binding(bindings,section)
        replaces = _names(change.get("replaces"),"replaces")
        for old in replaces:
            if old not in records:
                _error("ambiguous_replacement","Уточнение не определяет заменяемую геометрию.", operation=old)
        operations = _array(change.get("operations"),"operations")
        if not operations:
            _error("ambiguous_replacement","Для поправки требуется уточнённая геометрия.")
        # Remove superseded *source entries* before guessing any primitive type.
        # An obsolete ambiguous point chain may be exactly what the correction resolves.
        for old in replaces:
            del records[old]
        for i, op in enumerate(operations):
            if not isinstance(op,dict):
                _error("invalid_operation","Поправке требуется операция с явным типом.")
            key = _name(op.get("id"),"id")
            if key in records:
                _error("ambiguous_replacement","Уточнение перезаписало бы несвязанную геометрию.", operation=key)
            records[key] = _element(key,op,section,"operations",i,binding,revision,
                                    correction=n,base_revision=base,replaces=list(replaces))
        base = revision
    return base


def _path(key, raw, collection):
    if isinstance(raw,list):
        raw = {"points":raw}
    if isinstance(raw,dict) and "op" in raw:
        if raw["op"] not in ("line","arc","spline"):
            _error("legacy_geometry_conflict","Тип объекта расходится с группой кривых.", operation=key)
        return [dict(raw, style=raw.get("style",DEFAULT_STYLE[collection]))]
    _fields(raw, {"id","points","geometry","closed","style","start","end","x1","y1","x2","y2"}, key)
    style = raw.get("style",DEFAULT_STYLE[collection])
    if "points" not in raw:
        if "geometry" in raw or "closed" in raw:
            _error("ambiguous_path","Недостаточно данных для указанной геометрии.", operation=key)
        return [{"id":key,"op":"line",**raw,"style":style}]
    if any(k in raw for k in ("start","end","x1","y1","x2","y2")):
        _error("ambiguous_path","В пути указаны две формы координат.", operation=key)
    points = _array(raw["points"], "points")
    if len(points) < 2 or not all(map(is_point,points)):
        _error("invalid_path","Нужен список минимум из двух точек.", operation=key)
    closed = raw.get("closed",False)
    if type(closed) is not bool:
        _error("invalid_path","Признак closed должен быть логическим.", operation=key)
    kind = raw.get("geometry")
    if kind is None and len(points) == 2 and not closed:
        kind = "line"
    if kind == "arc" and len(points) == 3 and not closed:
        return [{"id":key,"op":"arc","start":points[0],"through":points[1],"end":points[2],"style":style}]
    if kind == "spline":
        if closed and points[0] != points[-1]:
            points = [*points,points[0]]
        return [{"id":key,"op":"spline","points":points,"style":style}]
    if kind == "line" and len(points) == 2 and not closed:
        return [{"id":key,"op":"line","start":points[0],"end":points[1],"style":style}]
    if kind != "segments":
        _error("ambiguous_path","Явно укажите цепочку отрезков, дугу или сплайн.", operation=key)
    if closed and points[0] != points[-1]:
        points = [*points,points[0]]
    return [{"id":f"{key}.{i+1}", "op":"line", "start":a, "end":b, "style":style}
            for i,(a,b) in enumerate(zip(points,points[1:]))]


def _operations(record, style_map):
    raw, collection, key = (record[k] for k in ("raw","collection","id"))
    if collection in DEFAULT_STYLE:
        operations = _path(key,raw,collection)
    else:
        if collection == "circles" and isinstance(raw,list):
            if len(raw) == 2 and is_point(raw[0]):
                raw = {"center":raw[0], "radius":raw[1]}
            elif len(raw) == 3:
                raw = {"center":raw[:2], "radius":raw[2]}
        if not isinstance(raw,dict):
            _error("ambiguous_geometry","Неизвестная запись в старом формате.", operation=key, collection=collection)
        kind = COLLECTIONS[collection]
        if kind and "op" in raw and raw["op"] != kind:
            _error("legacy_geometry_conflict","Явный тип расходится с группой.", operation=key)
        op = raw.get("op",kind)
        if not isinstance(op,str):
            _error("ambiguous_geometry","У старой операции отсутствует явный тип.", operation=key)
        operations = [{**raw, "id":key, "op":op}]
    for row in operations:
        binding = record["binding"]
        for field in ("view","frame","group"):
            if field in binding and field in row and binding[field] != row[field]:
                _error("ambiguous_binding", "Привязка расходится с координатами записи.", operation=key, field=field)
        if "provenance" in row:
            _error("ambiguous_provenance","Происхождение старой записи задаётся редакцией источника.", operation=key)
        if type(row.get("style")) in (int,float):
            number = str(row["style"])
            if number not in style_map:
                _error("ambiguous_style","Числовому стилю нужно явное соответствие имени.", operation=key, style=row["style"])
            row["style"] = style_map[number]
        yield {**binding, "id":key, **row, "provenance":record["provenance"]}


def import_legacy(payload, metadata=None):
    """Convert raw main/views/annotate or their explicit envelope into v1.

    An absent historical revision is the digest of the supplied base JSON.
    Corrections explicitly name the base and the source entries they supersede.
    No live paths or historical drawings are opened.
    """
    metadata = {} if metadata is None else metadata
    options = {"bindings","source_revision","style_map","corrections","checks","relations","sources","sheet"}
    if "legacy" in payload:
        _fields(payload, options | {"legacy","format"}, "legacy envelope")
        if payload.get("format","legacy") != "legacy":
            _error("unsupported_schema", "Неизвестный формат старой редакции.")
        source = payload["legacy"]
        if not isinstance(source,dict):
            _error("invalid_legacy","Требуется содержимое JSON старой редакции.")
        extras = {k:v for k,v in payload.items() if k in options}
        if any(k in source and source[k] != v for k,v in extras.items()):
            _error("legacy_conflict","В оболочке и источнике расходятся параметры импорта.")
        source = {**source, **extras}
    else:
        source = payload
    _fields(source, options | {"format","main","views","annotate"}, "legacy")
    if "format" in source and source["format"] != "legacy":
        _error("unsupported_schema","Неизвестный формат старого чертежа.")
    bindings = source.get("bindings", metadata.get("bindings",{}))
    if "bindings" in source and "bindings" in metadata and bindings != metadata["bindings"]:
        _error("ambiguous_binding","Карта привязок расходится с метаданными.")
    base_data = {k:source[k] for k in ("main","views","annotate") if k in source}
    if not base_data:
        _error("empty_plan","В старом JSON нет разделов геометрии.")
    revision = source.get("source_revision", metadata.get("source_revision"))
    if revision is None:
        try:
            revision = "sha256:" + digest(base_data)
        except (ValueError,TypeError,OverflowError) as exc:
            raise CadError("invalid_legacy", "Исходные данные не являются конечным JSON.") from exc
    revision = _name(revision,"source_revision")
    records = _collect(source,bindings,revision)
    revision = _apply_corrections(records,source.get("corrections",[]),bindings,revision)
    styles = source.get("style_map",{})
    if not isinstance(styles,dict) or not all(isinstance(k,str) and isinstance(v,str) and v.strip() for k,v in styles.items()):
        _error("ambiguous_style","Карта стилей сопоставляет строковый код имени стиля.")
    ops = [row for record in records.values() for row in _operations(record,styles)]
    return {"schema_version":1, "units":"mm", "source_revision":revision, "operations":ops,
            **{k:source[k] for k in ("checks","relations","sources","sheet") if k in source}}
