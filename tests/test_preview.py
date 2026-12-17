import io
import unittest

from PIL import Image

from kompas_mcp24.common import CadError
from kompas_mcp24.preview import render_simulation


class PreviewTests(unittest.TestCase):
    def test_real_pixels_honor_inner_loop(self):
        objs = {k: {"view":"A", "properties":{"native_type":"circle","center":[0,0],"radius":r}}
                for k, r in [("outer", 6), ("inner", 3)]}
        objs["h"] = {"view":"A", "properties":{"native_type":"hatch","outer":["outer"],"islands":[["inner"]],
                                             "angle_deg":45,"spacing_mm":0.5}}
        png = render_simulation(objs, {"view":"A","bounds":[-8,-8,8,8]})
        with Image.open(io.BytesIO(png)) as img:
            img = img.convert("RGB")
            w, h = img.size
            self.assertGreater(w,100)
            self.assertEqual(len(img.crop((w//2-4,h//2-4,w//2+4,h//2+4)).getcolors()),1)
            colors = img.crop((int(w*.74), h//2-20, int(w*.80), h//2+20)).getcolors(1_000_000)
            self.assertGreater(len(colors),1)

    def test_degenerate_or_unbounded_region_rejected(self):
        for bounds in ([0,0,0,1],[-1,0,float("inf"),1], [0,0,1]):
            with self.assertRaises(CadError):
                render_simulation({}, {"view":"main","bounds":bounds})
