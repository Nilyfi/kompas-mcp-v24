import math
import unittest
from types import SimpleNamespace

from kompas_mcp24 import remote_element as remote
from kompas_mcp24.common import CadError
from kompas_mcp24.logical_views import Projection, SHEET


class _Remote:
    DrawingObjectType = 47
    DrawingObjectParamType = -1
    Reference = 77
    TextDown = None
    AutoSorted = True
    AutoSheet = AutoZone = False

    def __init__(self):
        self.TextUp = SimpleNamespace(Str="")
        self.AdditionalText = SimpleNamespace(Str="")
        self.updates = 0

    def Update(self):
        self.updates += 1
        return True


class _Collection:
    def __init__(self):
        self.objects = []

    def Add(self):
        obj = _Remote()
        self.objects.append(obj)
        return obj


class _Port:
    def __init__(self):
        self.container = SimpleNamespace(RemoteElements=_Collection())

    def cast(self, obj, interface):
        return self.container if interface == "ISymbols2DContainer" else obj


class _NumerationGroup:
    Name = "#Автосортировка"
    IsSystem = True
    eligible = True

    def __init__(self):
        self.members = []

    def IsEnableAdd(self, obj):
        return self.eligible

    def Attach(self, obj):
        self.members.append(obj)
        obj.AutoSorted = True
        obj.TextUp.Str = "assigned by KOMPAS"
        return True

    def IsExist(self, obj):
        return obj in self.members



class RemoteElementTests(unittest.TestCase):
    def sample(self, **changes):
        params = {"center": [10, 14], "shelf_start": [24, 27], "shelf_direction": "down",
                  "text": "А", "radius": 5}
        params.update(changes)
        return params

    def normalize(self, params, projection=None):
        return remote.normalize("remote_element", params, projection or Projection(SHEET, SHEET))

    def test_circle_entry_methods_have_the_same_canonical_geometry(self):
        radius = self.sample()
        sized = {k: v for k, v in radius.items() if k != "radius"}
        variants = [radius, {**sized, "diameter": 10}, {**sized, "through": [13, 18]}]
        for variant in variants:
            with self.subTest(variant=variant):
                params, expected = self.normalize(variant)
                self.assertEqual(params, self.normalize(radius)[0])
                self.assertEqual(expected["diameter"], 10)
                self.assertNotIn("diameter", params)
                self.assertNotIn("through", expected)
                self.assertNotIn("native_type", expected)

    def test_physical_view_projection_keeps_shelf_direction_relative_to_sheet(self):
        view = {"origin": [10, 12], "angle_deg": 30, "scale": 2}
        params, expected = self.normalize(self.sample(), Projection(SHEET, view))
        self.assertEqual(params["radius"], 2.5)
        self.assertEqual(params["shelf_direction"], "down")
        self.assertEqual(expected["shelf_angle_deg"], 240)
        self.assertAlmostEqual(params["center"][0], 0.5)
        self.assertAlmostEqual(params["center"][1], math.sqrt(3) / 2)

    def test_conditional_parameters(self):
        for invalid in (
            self.sample(diameter=10),
            self.sample(radius=True),
            self.sample(form="rectangle", width=12, height=6),
            self.sample(auto_sorted=True),
            self.sample(shelf_direction="none"),
            self.sample(shelf_end=[31, 27]),
            self.sample(additional_text="Z1", auto_zone=True),
        ):
            with self.subTest(invalid=invalid), self.assertRaises(CadError):
                self.normalize(invalid)
        rect = {k: v for k, v in self.sample().items() if k != "radius"}
        rect.update(form="rectangle", width=12, height=6)
        self.assertEqual(self.normalize(rect)[1]["fillet_radius"], 0)
        with self.assertRaises(CadError):
            self.normalize({**rect, "fillet_radius": 4})
        with self.assertRaises(CadError):
            self.normalize({**rect, "form": "rounded_rectangle", "fillet_radius": 2})
        self.assertNotIn("fillet_radius", self.normalize({**rect, "form": "rounded_rectangle"})[1])

    def test_automatic_text_is_readable_but_its_value_comes_from_cad(self):
        params, expected = self.normalize({"center": [10, 14], "shelf_start": [24, 27],
                                           "radius": 5, "auto_sheet": True})
        self.assertIs(params["auto_sorted"], True)
        self.assertNotIn("text", expected)
        self.assertNotIn("additional_text", expected)
        self.assertIs(expected["auto_sheet"], True)

    def test_create_update_read_same_native_object(self):
        view = SimpleNamespace(Scale=2, Angle=0)
        port = _Port()
        p, _ = self.normalize(self.sample(radius=9))
        ref = remote.create("remote_element", port, view, p, {})
        objects = port.container.RemoteElements.objects
        first = objects[0]
        self.assertEqual(first.Radius, 18)
        self.assertEqual(ref, "77")
        first.DrawingObjectParamType = -1
        p, expected = self.normalize(self.sample(radius=7, text="Б", shelf_start=[32, 50],
                                                  shelf_direction="up", additional_text="C4"))
        updated = remote.update("remote_element", port, view, first, p, {})
        self.assertEqual(updated, ref)
        self.assertEqual(objects, [first])
        self.assertEqual(first.updates, 2)
        self.assertEqual(first.Radius, 14)
        self.assertEqual(first.DrawingObjectParamType, -1)
        first.DrawingObjectParamType = -7  # Owned and restored by the snapshot caller.
        self.assertEqual(remote.read("remote_element", port, first, view), expected)

    def test_edit_circle_size_alternative_preserves_native_fields(self):
        _, saved = self.normalize(self.sample(additional_text="Z3"))
        patched = remote.edit_parameters("remote_element", saved, {"diameter": 16, "shelf_start": [34, 48]})
        self.assertNotIn("radius", patched)
        self.assertNotIn("shelf_angle_deg", patched)
        self.assertEqual(patched["additional_text"], "Z3")
        _, expected = self.normalize(patched)
        self.assertEqual(expected["radius"], 8)
        self.assertEqual(expected["shelf_start"], [34, 48])
        self.assertEqual(expected["center"], saved["center"])

    def test_edit_form_requires_dimensions_of_the_new_form(self):
        _, saved = self.normalize(self.sample())
        changed = remote.edit_parameters("remote_element", saved,
                                         {"form": "rounded_rectangle", "width": 16, "height": 8})
        self.assertNotIn("radius", changed)
        self.assertNotIn("diameter", changed)
        self.assertEqual(self.normalize(changed)[1]["width"], 16)
        with self.assertRaises(CadError):
            self.normalize(remote.edit_parameters("remote_element", saved, {"form": "rounded_rectangle"}))

    def test_edit_switches_between_manual_and_generated_label(self):
        _, manual = self.normalize(self.sample(additional_text="C4"))
        automatic = remote.edit_parameters("remote_element", manual, {"auto_sorted": True, "auto_zone": True})
        self.assertNotIn("text", automatic)
        self.assertNotIn("additional_text", automatic)
        self.normalize(automatic)
        observed = {**manual, "auto_sorted": True, "auto_zone": True,
                    "text": "generated SDK link", "additional_text": "generated zone"}
        new_manual = remote.edit_parameters("remote_element", observed, {"auto_zone": False, "text": "Б"})
        _, expected = self.normalize(new_manual)
        self.assertIs(expected["auto_sorted"], False)
        self.assertEqual(expected["text"], "Б")
        self.assertEqual(expected["additional_text"], "")
        with self.assertRaises(CadError):
            self.normalize(remote.edit_parameters("remote_element", observed, {"auto_sorted": False}))

    def test_edit_preserves_an_existing_empty_manual_label(self):
        _, saved = self.normalize(self.sample())
        saved["text"] = ""
        patched = remote.edit_parameters("remote_element", saved, {"shelf_start": [31, 40]})
        self.assertEqual(self.normalize(patched)[1]["text"], "")

    def test_edit_requires_observation_of_untouched_properties(self):
        _, saved = self.normalize(self.sample())
        del saved["center"]
        with self.assertRaises(CadError):
            remote.edit_parameters("remote_element", saved, {"shelf_start": [31, 40]})

    def test_update_can_return_the_same_manual_object_to_autosort(self):
        port, group = _Port(), _NumerationGroup()
        manager = SimpleNamespace(NumericGroup=lambda name: group if name == group.Name else None)
        view = SimpleNamespace(Scale=1, Angle=0, Parent=manager)
        p, _ = self.normalize(self.sample(additional_text="Z3"))
        ref = remote.create("remote_element", port, view, p, {})
        obj = port.container.RemoteElements.objects[0]
        props = remote.read("remote_element", port, obj, view)
        patch = remote.edit_parameters("remote_element", props, {"auto_sorted": True, "shelf_start": [36, 44]})
        p, expected = self.normalize(patch)
        self.assertEqual(remote.update("remote_element", port, view, obj, p, {}), ref)
        self.assertEqual(group.members, [obj])
        self.assertEqual(port.container.RemoteElements.objects, [obj])
        self.assertEqual(obj.TextUp.Str, "assigned by KOMPAS")
        self.assertEqual(obj.AdditionalText.Str, "Z3")
        self.assertEqual(remote.read("remote_element", port, obj, view)["shelf_start"], expected["shelf_start"])

    def test_autosort_ineligible_object_keeps_original_values(self):
        port, group = _Port(), _NumerationGroup()
        group.eligible = False
        view = SimpleNamespace(Scale=1, Angle=0, Parent=SimpleNamespace(NumericGroup=lambda _: group))
        p, _ = self.normalize(self.sample())
        remote.create("remote_element", port, view, p, {})
        obj = port.container.RemoteElements.objects[0]
        props = remote.read("remote_element", port, obj, view)
        p, _ = self.normalize(remote.edit_parameters("remote_element", props, {"auto_sorted": True, "shelf_start": [36, 44]}))
        with self.assertRaises(CadError):
            remote.update("remote_element", port, view, obj, p, {})
        self.assertEqual(obj.updates, 1)
        self.assertEqual(remote.read("remote_element", port, obj, view), props)
        self.assertEqual(group.members, [])


    def test_partial_readback_never_invents_unavailable_size(self):
        obj = _Remote()
        obj.Form = 0
        obj.Xc, obj.Yc = 1, 2
        obj.ShelfX, obj.ShelfY = 5, 8
        obj.ShelfDirection = 1
        actual = remote.read("remote_element", _Port(), obj, SimpleNamespace(Scale=1, Angle=0))
        self.assertEqual(actual["shelf_start"], [5.0, 8.0])
        self.assertNotIn("radius", actual)
        self.assertNotIn("diameter", actual)
        self.assertIn("radius", actual["_warnings"])
        self.assertIn("diameter", actual["_warnings"])


if __name__ == "__main__":
    unittest.main()
