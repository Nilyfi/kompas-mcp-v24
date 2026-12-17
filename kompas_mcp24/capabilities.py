"""Property vocabulary for the offline fixture and the command catalogue."""

PROPERTIES = {
    "line": ("native_type", "start", "end", "style"),
    "circle": ("native_type", "center", "radius", "style"),
    "arc": ("native_type", "start", "through", "end", "center", "radius", "ccw", "style"),
    "spline": ("native_type", "points", "style"),
    "center_mark": ("native_type", "target", "center", "axes", "native_center_mark_or_circle_axes",
                    "has_base_object", "semi_axis_lengths", "angle_deg"),
    "hatch": ("native_type", "outer", "islands", "angle_deg", "spacing_mm", "material_probes"),
    "position_leader": ("native_type", "tip", "shelf", "text", "target", "tip_in_target"),
    "dimension": ("native_type", "kind", "start", "end", "target", "center", "radius",
                  "position", "orientation", "nominal_value", "dimension_label", "dimension_layout", "angle_deg",
                  "has_base_object", "arrow_type1", "arrow_type2", "line_offset_mm"),
}


def simulated_capabilities():
    result = {kind: {"writers": ["api", "ui"],
                   "readers": {name: ["api", "ui_properties"] for name in fields},
                   "status": "simulated"}
            for kind, fields in PROPERTIES.items()}
    for kind in ("hatch", "position_leader"):
        result[kind]["probe_curve_types"] = ["line", "circle"]
    return result
