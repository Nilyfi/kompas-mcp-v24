"""Native single-sheet raster export and registration to coordinates of a drawing view.

The raster settings adapt export_drawing_image in visualization.py, noki1928/kompas-mcp
9ebbd007c9691299817c2bb185ffb02e6e47e8c4 (MIT). The region uses the measured sheet
dimensions and observed view transform. Nothing is drawn from a plan or snapshot.
"""
import base64
import io
import math

from PIL import Image

from .common import CadError


def unavailable(reason):
    return CadError("preview_unavailable", reason)


def export_api7(port, doc, dpi):
    # The document-scoped exporter also supports a hidden document in a shared session.
    # https://help.ascon.ru/KOMPAS_SDK/24/ru-RU/ikompasdocument1_saveastorasterformat.html
    extension = port.cast(doc, "IKompasDocument1")
    params = port.cast(extension.GetInterface(10130), "IRasterConvertParameters")
    params.RasterFormat, params.ColorBPP = 3, 24  # ksRasterFormatPNG
    params.Resolution, params.Scale = dpi, 1.
    params.SheetsRange, params.Sheets = 0, "1"
    params.SaveWorkArea = params.MultiPageOutput = False
    params.ReturnResultAsArrayBytes = True
    measured, x0, y0, x1, y1 = extension.GetDocumentGabarit()
    calculated, width, height, pw, ph = params.CalcRasterGabarits(doc)
    if (not measured or not calculated or not all(map(math.isfinite, (x0, y0, x1, y1, width, height, pw, ph)))
            or min(width, height, pw, ph) <= 0 or pw*ph > 25_000_000
            or not math.isclose(x1-x0, width, abs_tol=1e-6) or not math.isclose(y1-y0, height, abs_tol=1e-6)):
        raise unavailable("КОМПАС не подтвердил габариты документа и растра.")
    if not extension.SaveAsToRasterFormat("", params):
        raise unavailable("КОМПАС не подтвердил экспорт растра листа.")
    data = params.ResultArrayBytes  # SDK: VT_ARRAY | VT_UI1 for a single page.
    if not isinstance(data, (bytes, bytearray, memoryview)) or not data:
        raise unavailable("КОМПАС не вернул байты изображения листа.")
    return data, (x0, y0, x1, y1), (pw, ph)


def render(port, doc, view, region):
    if int(doc.LayoutSheets.Count) != 1:
        raise unavailable("Координатная привязка растра поддерживается для одного листа.")
    fmt = doc.LayoutSheets.Item(0).Format
    width, height = float(fmt.FormatWidth), float(fmt.FormatHeight)
    if not all(math.isfinite(v) and v > 0 for v in (width, height)):
        raise unavailable("КОМПАС не предоставил размеры бумаги.")
    # Prevent accidental full-size rendering of a huge custom sheet; 24M pixels.
    dpi = min(600, int(25.4 * math.sqrt(24_000_000 / (width * height))))
    if dpi < 72:
        raise unavailable("Размер листа превышает предел растрового просмотра.")
    x0, y0, x1, y1 = map(float, region["bounds"])
    if not all(map(math.isfinite, (x0, y0, x1, y1))) or x0 >= x1 or y0 >= y1:
        raise CadError("invalid_region", "Нужен непустой прямоугольник в координатах вида.")
    angle = math.radians(view["angle_deg"])
    c, s = math.cos(angle), math.sin(angle)
    ox, oy = view["origin"]
    scale = view["scale"]
    vertices = [(ox + scale * (c*x - s*y), oy + scale * (s*x + c*y))
                for x, y in ((x0,y0), (x1,y0), (x1,y1), (x0,y1))]
    xs, ys = zip(*vertices)
    bounds = [min(xs), min(ys), max(xs), max(ys)]
    if bounds[0] < 0 or bounds[1] < 0 or bounds[2] > width or bounds[3] > height:
        raise unavailable("Запрошенный прямоугольник выходит за границы первого листа.")
    data, native_bounds, expected_px = export_api7(port, doc, dpi)
    left, bottom, right, top = native_bounds
    if bounds[0] < left or bounds[1] < bottom or bounds[2] > right or bounds[3] > top:
        raise unavailable("Запрошенный участок выходит за габарит экспорта КОМПАС.")
    with Image.open(io.BytesIO(data)) as image:
        pw, ph = image.size
        if image.format != "PNG":
            raise unavailable("КОМПАС вернул изображение другого формата.")
        if (pw, ph) != expected_px:
            # A borderless A1 can produce a tight ink crop despite a successful full-paper
            # CalcRasterGabarits. The crop has no proven sheet origin. Preserve its native
            # pixels only when the caller explicitly accepts the full content fallback.
            if (region.get("fallback") == "document_content" and region.get("quality") == "native"
                    and 0 < pw <= expected_px[0] and 0 < ph <= expected_px[1]):
                image.verify()
                return {"source": "kompas_native_content_raster", "coverage": "document_content",
                        "registration": "unavailable", "mime_type": "image/png", "sheet": 1,
                        "data": base64.b64encode(data).decode("ascii"), "requested_region": region,
                        "source_dpi": dpi, "output_size_px": [pw, ph], "reported_sheet_size_px": list(expected_px),
                        "downsampled": False}
            raise unavailable(f"КОМПАС вернул {image.format} {pw}×{ph} пикс., по расчёту {expected_px[0]}×{expected_px[1]}.")
        # At scale 1 the converter centers the drawing and adds a thin border.
        # On v24.0.7 the A3 sheet edges at 352 dpi are seven pixels inside the PNG.
        dots = dpi / 25.4
        mx, my = (pw - (right-left)*dots)/2, (ph - (top-bottom)*dots)/2
        if not all(-1 <= margin <= dots/2 + 2 for margin in (mx, my)):
            raise unavailable("Поля растра не согласуются с масштабом 1:1 и разрешением.")
        box = (max(0, math.floor(mx + (bounds[0]-left)*dots)), max(0, math.floor(my + (top-bounds[3])*dots)),
               min(pw, math.ceil(mx + (bounds[2]-left)*dots)), min(ph, math.ceil(my + (top-bounds[1])*dots)))
        cropped = image.crop(box)
        if region.get("quality") != "native":
            cropped.thumbnail((1400, 1000), Image.Resampling.LANCZOS)
        output_size = list(cropped.size)
        encoded = io.BytesIO()
        cropped.save(encoded, format="PNG")
    return {"source":"kompas_native_raster", "mime_type":"image/png",
            "data":base64.b64encode(encoded.getvalue()).decode("ascii"), "region":region,
            "sheet":1, "sheet_bounds_mm":bounds, "sheet_polygon_mm":vertices,
            "source_dpi":dpi, "raster_size_px":[pw, ph], "document_bounds_mm":native_bounds,
            "source_pixel_bounds":box, "output_size_px":output_size,
            "downsampled":output_size != [box[2]-box[0], box[3]-box[1]]}
