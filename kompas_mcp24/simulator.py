"""File-backed simulated drawings, independent of KOMPAS and its COM interfaces."""

from __future__ import annotations

import base64
import copy
import json
import math
import os
import tempfile
import uuid
from contextlib import suppress
from pathlib import Path

from .capabilities import simulated_capabilities
from .common import CadError, digest, inside
from .geometry import arc_geometry as circumcircle, dimension_line_offset, material_at
from .simulator_publish import publish, publish_new, read_current


FORMAT = "kompas-mcp24-simulation/1"
MAIN_STYLE = "Основная"
SHEET = {"number": 1, "name": "Лист 1"}


def arc_geometry(start, through, end):
    """Circumcircle and directed sweep of the stored three-point arc."""
    return {**circumcircle(start, through, end), "start": start, "end": end}


def stored_geometry(kind, params, bindings):
    """Translate requested *input* into fixture entities. Never read the expected result."""
    def ref(logical):
        try:
            return bindings[logical]
        except KeyError as exc:
            raise CadError("missing_binding", "Привязка объекта не найдена.", {"id": logical}) from exc

    if kind == "line":
        return {"start": params["start"], "end": params["end"], "style": params.get("style", MAIN_STYLE)}
    if kind == "circle":
        return {"center": params["center"], "radius": params["radius"], "style": params.get("style", MAIN_STYLE)}
    if kind == "arc":
        return {"start": params["start"], "point_on_arc": params["through"], "end": params["end"],
                "style": params.get("style", MAIN_STYLE)}
    if kind == "spline":
        return {"points": params["points"], "style": params.get("style", MAIN_STYLE)}
    if kind == "center_mark":
        if "target" not in params:
            return {key: params[key] for key in ("center", "axes", "angle_deg", "semi_axis_lengths")}
        return {"target": ref(params["target"]), "axes": params["axes"]}
    if kind == "hatch":
        return {"outer": [ref(i) for i in params["outer"]],
                "islands": [[ref(i) for i in ring] for ring in params.get("islands", [])],
                "angle_deg": params["angle_deg"], "spacing_mm": params["spacing_mm"],
                "probe_locations": [{k: p[k] for k in ("id", "point")} for p in params.get("probes", [])]}
    if kind == "position_leader":
        data = {k: params[k] for k in ("tip", "shelf", "text")}
        if "target" in params:
            data["target"] = ref(params["target"])
        return data
    if kind == "dimension":
        geometry = {k: params[k] for k in ("kind", "start", "end", "position", "orientation", "center", "radius",
                                           "dimension_layout", "angle_deg", "arrow_type1", "arrow_type2") if k in params}
        if "dimension_label" in params:
            from .dimension_label import normalize
            geometry["dimension_label"] = normalize(params["dimension_label"])
        if "target" in params:
            geometry["target"] = ref(params["target"])
        return geometry
    raise CadError("unsupported_operation", "В модели нет такого типа объекта.", {"op": kind})


def _hatch_loops(geometry, entities, view):
    def boundary(refs):
        edges = []
        for ref in refs:
            edge = entities.get(ref)
            if (not isinstance(edge, dict) or edge.get("view") != view
                    or edge.get("kind") not in ("line", "circle", "arc", "spline")):
                return []
            try:
                edges.append(read_geometry(edge, entities))
            except (KeyError, TypeError, ValueError, ArithmeticError):
                return []
        return edges

    return boundary(geometry["outer"]), [boundary(refs) for refs in geometry["islands"]]


def read_geometry(entity, all_entities):
    kind, data = entity["kind"], dict(entity["geometry"])
    if kind == "arc":
        geom = arc_geometry(data["start"], data.pop("point_on_arc"), data["end"])
        data.update(geom)
        data["through"] = geom
    elif kind == "center_mark":
        data["native_center_mark_or_circle_axes"] = True
        if "target" not in data:
            return {"native_type": kind, "has_base_object": False, **data}
        target = all_entities.get(data["target"])
        if target and target["kind"] == "circle":
            data["center"] = target["geometry"]["center"]
    elif kind == "position_leader" and "target" in data:
        target = all_entities.get(data["target"])
        if target and target["kind"] in ("circle", "line", "arc", "spline"):
            measured = material_at(data["tip"], [read_geometry(target, all_entities)], [])
            if measured is not None:
                data["tip_in_target"] = measured
    elif kind == "dimension":
        measure_kind = data["kind"]
        if measure_kind == "linear":
            a, b = data["start"], data["end"]
            orientation = data.get("orientation", "aligned")
            if a != b:
                data["line_offset_mm"] = dimension_line_offset(a, b, data["position"], orientation)
            data["nominal_value"] = (abs(a[0] - b[0]) if orientation == "horizontal" else
                                     abs(a[1] - b[1]) if orientation == "vertical" else math.dist(a, b))
        else:
            parent = all_entities.get(data.get("target"))
            if parent and parent["kind"] == "circle":
                data.update({k: parent["geometry"][k] for k in ("center", "radius")})
            if measure_kind == "radial" and "target" not in data:
                data["has_base_object"] = False
            if "radius" in data:
                data["nominal_value"] = data["radius"] * (2 if measure_kind in ("diameter", "diametral") else 1)
    elif kind == "hatch":
        locations = data.pop("probe_locations", [])
        if locations:
            outer, islands = _hatch_loops(data, all_entities, entity["view"])
            probes = [{**probe, "filled": material_at(probe["point"], outer, islands)} for probe in locations]
            if all(p["filled"] is not None for p in probes):
                data["material_probes"] = probes
    return {"native_type": kind, **data}


class SimulatorBackend:
    mode = "offline"

    def __init__(self, workspace: Path):
        self.workspace = Path(workspace).expanduser().resolve()
        self.instance = "simulation:" + digest(str(self.workspace))[:20]

    def capabilities(self):
        return simulated_capabilities()

    def _path(self, name):
        result = inside(self.workspace, name)
        if not result.name.lower().endswith(".cad24.json"):
            raise CadError("simulation_format", "Автономный документ должен иметь расширение .cad24.json.")
        return result

    @staticmethod
    def _load(path):
        try:
            raw = read_current(path)
            data = json.loads(raw.decode("utf-8"))
        except CadError:
            raise
        except (OSError, UnicodeError, ValueError) as exc:
            raise CadError("document_unreadable", "Не удалось прочитать автономный документ.") from exc
        if not isinstance(data, dict) or data.get("format") != FORMAT or not isinstance(data.get("entities"), dict):
            raise CadError("simulation_format", "Формат автономного документа не распознан.")
        return data, raw

    @staticmethod
    def _write(path, data, *, expected=None):
        encoded = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
        temporary = None
        try:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".cad24-", suffix=".tmp")
                with os.fdopen(fd, "wb") as out:
                    out.write(encoded)
                    out.flush()
                    os.fsync(out.fileno())
            except OSError as exc:
                raise CadError("write_conflict", "Не удалось подготовить полную редакцию автономного документа.",
                               {"write_status": "not_applied", "phase": "staging"}) from exc
            if expected is None:
                publish_new(path, temporary)
            else:
                publish(path, temporary, expected)
        finally:
            if temporary is not None:
                # A cleanup failure on a private staging name cannot change
                # the write result or hide a recovery path from the caller.
                with suppress(OSError):
                    Path(temporary).unlink(missing_ok=True)

    def open_document(self, path, create, metadata):
        path = self._path(path or (uuid.uuid4().hex + ".cad24.json"))
        sheets = [SHEET.copy()]
        if "sheets" in metadata:
            declared = metadata["sheets"]
            if declared != sheets or type(declared[0]["number"]) is not int:
                raise CadError("invalid_sheet", "Автономный чертёж содержит единственный лист с номером 1 и именем «Лист 1».")
        if create:
            views = metadata.get("views") or {"main": {"origin": [0, 0], "scale": 1, "angle_deg": 0}}
            data = {"format": FORMAT, "uid": uuid.uuid4().hex, "views": views, "entities": {},
                    "logical_views": copy.deepcopy(metadata.get("logical_views", {}))}
            self._write(path, data)
        data, _ = self._load(path)
        return {"path": str(path), "mode": self.mode, "instance": self.instance,
                "document_uid": data["uid"], "views": data["views"], "sheets": sheets,
                "logical_views": data.get("logical_views", {})}

    open_document_ui = open_document

    def _current(self, doc):
        path = self._path(doc["path"])
        data, raw = self._load(path)
        if data.get("uid") != doc["document_uid"] or doc["instance"] != self.instance:
            raise CadError("stale_document", "Автономный документ был заменён.")
        return path, data, raw

    def snapshot(self, doc):
        _, data, _ = self._current(doc)
        observations = {key: {"view": obj["view"], "properties": read_geometry(obj, data["entities"])}
                        for key, obj in data["entities"].items()}
        return {"source": "simulation", "objects": observations,
                "complete": True, "warnings": [], "views": data["views"],
                "sheets": [SHEET.copy()]}

    def snapshot_ui(self, doc):
        return {**self.snapshot(doc), "source": "simulated_ui"}

    def _create(self, doc, op, bindings, ref):
        path, data, raw = self._current(doc)
        if ref in data["entities"]:
            raise CadError("duplicate_ref", "Ссылка уже занята.")
        if op["view"] not in data["views"]:
            raise CadError("unknown_view", "Такого вида нет в документе.")
        geom = stored_geometry(op["op"], op["params"], bindings)
        if op["op"] == "hatch":
            outer, islands = _hatch_loops(geom, data["entities"], op["view"])
            filled = material_at(op["params"].get("seed"), outer, islands)
            if filled is False:
                raise CadError("invalid_hatch_seed", "По сохранённым границам точка штриховки находится вне материала.")
            if filled is not True:
                raise CadError("unverifiable_seed", "По сохранённым границам нельзя подтвердить выбор материала.")
        data["entities"][ref] = {"view": op["view"], "kind": op["op"], "geometry": copy.deepcopy(geom)}
        self._write(path, data, expected=raw)
        return ref

    @staticmethod
    def reserve_reference():
        return uuid.uuid4().hex

    def create(self, doc, op, bindings, *, reserved_ref=None):
        return self._create(doc, op, bindings, reserved_ref or self.reserve_reference())

    def observe_ui(self, doc, op, bindings, receipt):
        ref = receipt.get("object_ref")
        if not isinstance(ref, str) or not ref or len(ref) > 256:
            raise CadError("invalid_receipt", "Для моделирования шага нужна новая ссылка object_ref.")
        return self._create(doc, op, bindings, ref)

    def render_region(self, doc, region):
        from .preview import render_simulation
        snapshot = self.snapshot(doc)
        if region.get("view") not in snapshot["views"]:
            raise CadError("unknown_view", "Запрошен неизвестный вид.")
        png = render_simulation(snapshot["objects"], region)
        return {"mime_type": "image/png", "source": "simulation_geometry",
                "data": base64.b64encode(png).decode("ascii"), "region": region}

    def checkpoint(self, doc, destination):
        src, data, _ = self._current(doc)
        target = self._path(destination)
        if src == target:
            raise CadError("file_exists", "Контрольная копия должна иметь отдельное имя.")
        self._write(target, data)

    def close(self):
        pass
