"""On-demand bounds for objects in a held CDW. Called only on the owning STA."""

from . import native_drawing as drawing
from .layout_check import valid_box


def read_bounds(port, doc, views, refs_by_view):
    extension = port.cast(doc, "IKompasDocument2D1")
    boxes, view_refs = {}, {}
    for name, refs in refs_by_view.items():
        view = views.get(name)
        if view is None:
            continue
        try:
            view_refs[name] = drawing.reference(view)
        except Exception:
            pass  # The view's alias still locates its measured objects.
        try:
            container = port.cast(view, "IDrawingContainer")
            items = drawing.all_objects(container)
        except Exception:
            continue  # Count the view's requested objects as unmeasured.
        requested = set(refs)
        dispatches, duplicates = {}, set()
        for item in items:
            try:
                obj = port.cast(item, "IDrawingObject")
                ref = drawing.reference(obj)
            except Exception:
                continue
            if ref in requested:
                if ref in dispatches:
                    duplicates.add(ref)
                dispatches[ref] = obj
        for ref, obj in dispatches.items():
            if ref in duplicates:
                continue
            try:
                # The generated pywin32 wrapper marshals this dispatch as VT_DISPATCH
                # inside the VARIANT and returns the BOOL followed by four [out] doubles.
                success, *coords = extension.GetObjectsGabarit(obj)
                if drawing.sdk_flag(success) and valid_box(coords):
                    boxes[ref] = coords
            except Exception:
                # Some drawing object types do not expose a measurable rectangle.
                continue
    return {"boxes": boxes, "view_refs": view_refs}
