"""Raster preview of the simulation's geometry. All coordinates are view-local mm."""

from __future__ import annotations

import io
import math

from PIL import Image, ImageChops, ImageDraw

from .common import CadError


def _arc(center, radius, start, end, ccw, count=100):
    a = math.atan2(start[1] - center[1], start[0] - center[0])
    b = math.atan2(end[1] - center[1], end[0] - center[0])
    sweep = (b - a) % math.tau if ccw else -((a - b) % math.tau)
    return [(center[0] + radius * math.cos(a + sweep * i / count),
             center[1] + radius * math.sin(a + sweep * i / count)) for i in range(count + 1)]


def _spline(points):
    # Preview-only Catmull-Rom interpolation; it is not the numerical v24 curve.
    if len(points) < 3:
        return points
    padded = [points[0], *points, points[-1]]
    out = []
    for i in range(1, len(padded) - 2):
        a, b, c, d = padded[i-1:i+3]
        for j in range(12):
            u = j / 12
            out.append(tuple(0.5 * (2*b[k] + (-a[k]+c[k])*u
                    + (2*a[k]-5*b[k]+4*c[k]-d[k])*u*u
                    + (-a[k]+3*b[k]-3*c[k]+d[k])*u*u*u) for k in (0,1)))
    return [*out, points[-1]]


def _trace(p):
    kind = p.get("native_type")
    if kind == "line":
        return [p["start"], p["end"]]
    if kind == "circle":
        (x, y), r = p["center"], p["radius"]
        return [(x + r*math.cos(math.tau*i/128), y + r*math.sin(math.tau*i/128)) for i in range(129)]
    if kind == "arc":
        return _arc(p["center"],p["radius"],p["start"],p["end"],p["ccw"])
    if kind == "spline":
        return _spline(p["points"])
    return []


def _loop(ids, objects):
    pieces = [_trace(objects.get(i, {})) for i in ids]
    if not pieces or any(not seg for seg in pieces):
        return []
    path = list(pieces.pop(0))
    while pieces:
        found = False
        for i, seg in enumerate(pieces):
            if math.dist(path[-1], seg[0]) < 1e-6:
                path.extend(seg[1:])
            elif math.dist(path[-1], seg[-1]) < 1e-6:
                path.extend(reversed(seg[:-1]))
            else:
                continue
            pieces.pop(i)
            found = True
            break
        if not found:
            return []
    return path if len(path) > 2 and math.dist(path[0], path[-1]) < 1e-6 else []


def render_simulation(objects, region):
    try:
        x0, y0, x1, y1 = (float(v) for v in region["bounds"])
    except (ValueError, TypeError, KeyError) as exc:
        raise CadError("invalid_region", "Нужны четыре границы участка в миллиметрах вида.") from exc
    w, h = x1-x0, y1-y0
    if not all(math.isfinite(v) for v in (x0,y0,x1,y1,w,h)) or w < 1e-9 or h < 1e-9:
        raise CadError("invalid_region", "У участка должны быть конечные положительные размеры.")
    scale = min(900/w,700/h)
    size = (max(2,round(w*scale)),max(2,round(h*scale)))
    def pixel(point):
        # Extremely distant inputs can overflow even if the visible window is small.
        return (max(-1e6,min(1e6,(point[0]-x0)*scale)), max(-1e6,min(1e6,(y1-point[1])*scale)))
    visible = {key: record["properties"] for key, record in objects.items() if record["view"] == region["view"]}
    canvas = Image.new("RGB", size, "white")
    draw = ImageDraw.Draw(canvas)
    for obj in visible.values():
        if obj.get("native_type") != "hatch":
            continue
        outer = _loop(obj["outer"], visible)
        holes = [_loop(ring, visible) for ring in obj["islands"]]
        if not outer or any(not hole for hole in holes):
            continue
        exterior = Image.new("1", size)
        ImageDraw.Draw(exterior).polygon([pixel(p) for p in outer], fill=1)
        mask = exterior
        for hole in holes:
            ring = Image.new("1", size)
            ImageDraw.Draw(ring).polygon([pixel(p) for p in hole], fill=1)
            mask = ImageChops.logical_xor(mask, ring)
        if holes:
            mask = ImageChops.logical_and(mask, exterior)
        pattern = Image.new("RGB",size,"white")
        pd = ImageDraw.Draw(pattern)
        a = math.radians(obj["angle_deg"])
        dx, dy = math.cos(a), -math.sin(a)
        step = max(2, obj["spacing_mm"]*scale)
        length = math.hypot(*size)
        n = math.ceil(length/step)
        for i in range(-n,n+1):
            cx, cy = size[0]/2 - i*step*dy, size[1]/2 + i*step*dx
            pd.line([(cx-length*dx,cy-length*dy),(cx+length*dx,cy+length*dy)],fill="#5b6166")
        canvas.paste(pattern, (0,0), mask)
    for obj in visible.values():
        path = _trace(obj)
        if path:
            width = 2 if obj.get("style","Основная") == "Основная" else 1
            draw.line([pixel(p) for p in path], fill="#18232a", width=width)
        elif obj.get("native_type") == "center_mark" and "center" in obj:
            x,y = obj["center"]
            r = visible.get(obj["target"],{}).get("radius",1)*1.12
            if "horizontal" in obj["axes"]:
                draw.line([pixel((x-r,y)),pixel((x+r,y))],fill="#59737a")
            if "vertical" in obj["axes"]:
                draw.line([pixel((x,y-r)),pixel((x,y+r))],fill="#59737a")
        elif obj.get("native_type") == "position_leader":
            draw.line([pixel(obj["tip"]),pixel(obj["shelf"])],fill="black")
            draw.text(pixel(obj["shelf"]),obj["text"],fill="black")
        elif obj.get("native_type") == "dimension":
            pos=obj["position"]
            if "start" in obj and "end" in obj:
                a,b=obj["start"],obj["end"]
                if obj.get("orientation")=="horizontal":
                    p,q=(a[0],pos[1]),(b[0],pos[1])
                elif obj.get("orientation")=="vertical":
                    p,q=(pos[0],a[1]),(pos[0],b[1])
                else:
                    dx,dy=b[0]-a[0],b[1]-a[1]
                    length=math.hypot(dx,dy)
                    if length==0: continue
                    nx,ny=-dy/length,dx/length
                    off=(pos[0]-a[0])*nx+(pos[1]-a[1])*ny
                    p,q=(a[0]+off*nx,a[1]+off*ny),(b[0]+off*nx,b[1]+off*ny)
                draw.line([pixel(a),pixel(p),pixel(q),pixel(b)],fill="#354852")
            elif "center" in obj:
                draw.line([pixel(obj["center"]),pixel(pos)],fill="#354852")
            if "nominal_value" in obj:
                draw.text(pixel(pos),f"{obj['nominal_value']:.4g}",fill="black")
    output = io.BytesIO()
    canvas.save(output, format="PNG")
    return output.getvalue()
