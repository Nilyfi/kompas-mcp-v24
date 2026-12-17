import unittest
from types import SimpleNamespace

from kompas_mcp24 import designations
from kompas_mcp24.common import CadError
from kompas_mcp24.logical_views import Projection, SHEET


class DesignationPlanning(unittest.TestCase):
    def setUp(self):
        self.projection = Projection(SHEET, SHEET)

    def test_schema_examples_have_readable_expected_properties(self):
        for kind, tool in designations.TOOLS.items():
            with self.subTest(kind=kind):
                self.assertEqual(tool['example']['op'], kind)
                _, expected = designations.normalize(kind, tool['example']['params'], self.projection)
                self.assertNotIn('native_type', expected)
                self.assertLessEqual(expected.keys(), tool['parameters'].keys() | set(tool.get('evidence_fields', [])))

    def test_leader_keeps_both_text_fields_and_projects_all_vertices(self):
        projection = Projection(SHEET, {'origin': [10, 20], 'scale': 2, 'angle_deg': 90})
        params = {'shelf': [10, 24], 'branches': [[[8, 24]], [[6, 20], [8, 22]]],
                  'text_on_shelf': 'Размер ⅜″', 'text_under_shelf': 'Элемент B'}
        _, expected = designations.normalize('leader', params, projection)
        self.assertEqual(expected['shelf'], [2, 0])
        self.assertEqual(expected['branches'], [[[2, 1]], [[0, 2], [1, 1]]])
        self.assertEqual(expected['text_under_shelf'], 'Элемент B')
        self.assertEqual(expected['text_on_shelf'], 'Размер ⅜″')
        self.assertIs(expected['auto_sorted'], False)

    def test_automatic_labels_and_parallel_geometry_are_validated(self):
        bad = [
            ('leader', {'shelf': [2, 2], 'branches': [[[0, 0]]], 'auto_sorted': True,
                        'text_on_shelf': 'А'}),
            ('leader', {'shelf': [2, 2], 'branches': [[[0, 0], [1, 0]]], 'parallel': True}),
            ('leader', {'shelf': [2, 2], 'branches': [[[0, 0]]], 'branch_from_start': [True, False]}),
            ('view_arrow', {'start': [0, 0], 'end': [1, 0], 'text': 'А', 'auto_zone': True,
                            'additional_text': '2'}),
            ('cut_line', {'points': [[0, 0], [0, 0]], 'text': 'А'}),
            ('drawing_text', {'position': [0, 0], 'text': 'А', 'font_height_mm': 0}),
            ('drawing_text', {'position': [0, 0], 'text': 'А', 'allocation': 6}),
            ('roughness', {'position': [0, 0], 'shelf': [2, 3], 'angle_deg': 15, 'text': 'Ra 1,6'}),
        ]
        for kind, params in bad:
            with self.subTest(kind=kind, params=params), self.assertRaises(CadError):
                designations.normalize(kind, params, self.projection)

    def test_automatic_view_arrow_checks_orientation_and_not_document_length(self):
        params = {'start': [8, 5], 'end': [3, 5], 'auto_sorted': True, 'auto_sheet': True}
        normalized, expected = designations.normalize('view_arrow', params, self.projection)
        self.assertEqual(normalized['end'], [3, 5])
        self.assertEqual(expected, {'start': [8, 5], 'direction_deg': 180, 'auto_sorted': True,
                                    'auto_sheet': True, 'auto_zone': False})

    def test_drawing_text_projection_keeps_nominal_font_size(self):
        projection = Projection(SHEET, {'origin': [10, 20], 'scale': 4, 'angle_deg': 90})
        params = {'position': [10, 28], 'angle_deg': 0, 'text': 'Б  (2:1)', 'font_height_mm': 5,
                  'horizontal_format': 'narrow', 'block_width_mm': 12}
        _, expected = designations.normalize('drawing_text', params, projection)
        self.assertEqual(expected, {**params, 'position': [2, 0], 'angle_deg': 270})


class FakePort:
    def cast(self, raw, interface):
        return raw.interfaces[interface]


class DesignationObservation(unittest.TestCase):
    def test_leader_reads_true_branch_vertices_and_independent_text_slots(self):
        raw = SimpleNamespace(DrawingObjectType=20)
        raw.interfaces = {
            'IBaseLeader': SimpleNamespace(ArrowType=2),
            'ILeader': SimpleNamespace(AutoSorted=False, ParallelBranch=False, Arround=False,
                                       ShelfDirection=-1, SignType=0, BranchBegin=lambda i: i == 0,
                                       TextOnShelf=SimpleNamespace(Str='Размер ⅜″'),
                                       TextUnderShelf=SimpleNamespace(Str='Элемент B')),
            'IBranchs': SimpleNamespace(X0=12, Y0=13, BranchCount=2,
                                        BranchPoints=lambda i: [(1, 2), (3, 4, 5, 6)][i]),
        }
        values = designations.read('leader', FakePort(), raw, None)
        self.assertEqual(values['shelf'], [12, 13])
        self.assertEqual(values['branches'], [[[1, 2]], [[3, 4], [5, 6]]])
        self.assertEqual(values['branch_from_start'], [True, False])
        self.assertEqual(values['shelf_direction'], 'left')
        self.assertEqual(values['text_on_shelf'], 'Размер ⅜″')
        self.assertEqual(values['text_under_shelf'], 'Элемент B')
        self.assertIn('text_after_shelf', values['_warnings'])
        self.assertNotIn('text_after_shelf', values)

    def test_update_refuses_wrong_native_type_before_cast_or_write(self):
        with self.assertRaises(CadError):
            designations.update('leader', FakePort(), None, SimpleNamespace(DrawingObjectType=21), {}, {})

    def test_update_uses_passed_base_and_the_documented_surface_point(self):
        obj = SimpleNamespace(Text=SimpleNamespace(Str='А'), AutoSorted=False, DrawType=True)
        updates = []
        raw = SimpleNamespace(DrawingObjectType=17, Reference=90210, DrawingObjectParamType=-2,
                              Update=lambda: not updates.append(obj.Text.Str), interfaces={'IBase': obj})
        params = {'position': [11, 12], 'label_position': [13, 14], 'text': 'Б', 'auto_sorted': False}
        self.assertEqual(designations.update('datum_base', FakePort(), None, raw, params, {}), '90210')
        self.assertEqual((obj.X0, obj.Y0, obj.BranchX, obj.BranchY), (11, 12, 13, 14))
        self.assertEqual(updates, ['Б'])
        self.assertEqual(designations.read('datum_base', FakePort(), raw, None), {**params, 'draw_type': True})

    def test_roughness_uses_actual_shelf_point_only_when_there_is_no_leader(self):
        obj = SimpleNamespace(BranchX0=40, BranchY0=42, ShelfX=46, ShelfY=48, Angle=90)
        settings = SimpleNamespace(ShelfDirection=0, SignType=1, RoughParamText=SimpleNamespace(Str='Ra 1,6'))
        raw = SimpleNamespace(DrawingObjectType=16, interfaces={'IRough': obj, 'IRoughParams': settings})
        direct = designations.read('roughness', FakePort(), raw, None)
        self.assertEqual(direct['position'], [46, 48])
        self.assertNotIn('shelf', direct)
        settings.ShelfDirection = 1
        with_leader = designations.read('roughness', FakePort(), raw, None)
        self.assertEqual(with_leader['position'], [40, 42])
        self.assertEqual(with_leader['shelf'], [46, 48])

    def test_drawing_text_reads_font_and_exact_text_from_separate_interfaces(self):
        font = SimpleNamespace(FontName='GOST Type AU', Height=5, Bold=False, Italic=True,
                               Underline=False, WidthFactor=1, Color=0)
        native_item = SimpleNamespace(Str='Б (2:1)', ItemType=0, interfaces={'ITextFont': font})
        line = SimpleNamespace(Count=1, TextItem=lambda i: native_item)
        text = SimpleNamespace(Count=1, TextLine=lambda i: line, Str='Б (2:1)', Style=1)
        obj = SimpleNamespace(X=3, Y=4, Angle=270, Allocation=1, MirrorSymmetry=False,
                              HFormat=0, VFormat=False, Width=20, Height=8, IsTextMark=False)
        raw = SimpleNamespace(DrawingObjectType=4, interfaces={'IDrawingText': obj, 'IText': text})
        values = designations.read('drawing_text', FakePort(), raw, None)
        self.assertEqual(values['angle_deg'], 270)
        self.assertEqual(values['position'], [3, 4])
        self.assertEqual(values['text'], 'Б (2:1)')
        self.assertEqual(values['font_name'], 'GOST Type AU')
        self.assertEqual(values['font_height_mm'], 5)
        self.assertIs(values['italic'], True)
        self.assertNotIn('_warnings', values)
