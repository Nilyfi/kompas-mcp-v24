from types import SimpleNamespace
import unittest

from kompas_mcp24.native import native_sheets, configure_views
from test_native import Collection, TestDocument, TestPort


class Stamp:
    def __init__(self, values):
        self.cells = {k: SimpleNamespace(Str=v) for k, v in values.items()}

    def GetNextColumnId(self, previous):
        keys = sorted(self.cells)
        if previous == -1:
            return keys[0] if keys else -1
        if previous not in keys:
            return -1
        return next((k for k in keys if k > previous), -1)

    def Text(self, key):
        return self.cells.setdefault(key, SimpleNamespace(Str=""))

    def Update(self):
        return True


def document(values):
    d = TestDocument("fake.cdw")
    fmt = SimpleNamespace(Format=3, FormatMultiplicity=1, VerticalOrientation=False,
                          FormatWidth=420., FormatHeight=297.)
    d.LayoutSheets = Collection([SimpleNamespace(Format=fmt, Stamp=Stamp(values),
        LayoutStyleNumber=1, LayoutLibraryFileName="graphic.lyt", Update=lambda: True)])
    return d


class SheetLayoutTests(unittest.TestCase):
    def test_observe_paper_and_nonempty_stamp_cells_then_rebuild_on_new_sheet(self):
        source = document({1:"Образец", 2:"DEMO.001", 9:"DEMO-01"})
        sheet = native_sheets(source)[0]
        self.assertIn("layout",sheet)
        layout = sheet["layout"]
        self.assertEqual(layout["paper_mm"], [420.,297.])
        self.assertEqual(layout["stamp_cells"],{"1":"Образец", "2":"DEMO.001","9":"DEMO-01"})
        target = document({})
        target.LayoutSheets[0].Format.Format = 4
        configure_views(TestPort(), target, {"layout":layout}, True)
        self.assertEqual(native_sheets(target)[0]["layout"], layout)

    def test_layout_input_cannot_mutate_an_opened_reference_or_attached_sheet(self):
        from kompas_mcp24.common import CadError
        d = document({1:"Образец"})
        with self.assertRaises(CadError):
            configure_views(TestPort(), d, {"layout":{"format":4}}, False)
        self.assertEqual(d.LayoutSheets[0].Format.Format, 3)
