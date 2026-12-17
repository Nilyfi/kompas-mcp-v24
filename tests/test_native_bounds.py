import unittest
from types import SimpleNamespace

from kompas_mcp24.native_bounds import read_bounds


class NativeBoundsTests(unittest.TestCase):
    def test_dispatch_is_passed_directly_and_only_in_the_requested_view(self):
        good = SimpleNamespace(Reference=1)
        failed = SimpleNamespace(Reference=2)
        unsupported = SimpleNamespace(Reference=3)
        nonfinite = SimpleNamespace(Reference=4)
        reversed_box = SimpleNamespace(Reference=5)
        unrequested = SimpleNamespace(Reference=9)
        calls = []

        def measure(obj):
            calls.append(obj)
            if obj is good:
                return True, 5., 2., 5., 8.  # A vertical line has zero width.
            if obj is failed:
                return False, 0., 0., 0., 0.
            if obj is unsupported:
                raise ValueError("native failure")
            if obj is nonfinite:
                return True, 0., 0., float("nan"), 1.
            return True, 2., 0., 1., 1.

        view = SimpleNamespace(Reference=200, Objects=lambda _: (
            good, failed, unsupported, nonfinite, reversed_box, unrequested))
        other = SimpleNamespace(Reference=201, Objects=lambda _: (_ for _ in ()).throw(
            AssertionError("unrequested view")))
        doc = SimpleNamespace(GetObjectsGabarit=measure)
        port = SimpleNamespace(cast=lambda obj, _: obj)
        result = read_bounds(port, doc, {"view": view, "other": other},
                             {"view": ["1", "2", "3", "4", "5", "404"]})
        self.assertEqual(calls, [good, failed, unsupported, nonfinite, reversed_box])
        self.assertIs(calls[0], good)
        self.assertEqual(result, {"boxes": {"1": [5., 2., 5., 8.]}, "view_refs": {"view": "200"}})

    def test_ambiguous_reference_is_not_measured(self):
        duplicate = SimpleNamespace(Reference=1)
        view = SimpleNamespace(Reference=200, Objects=lambda _: (duplicate, duplicate))
        doc = SimpleNamespace(GetObjectsGabarit=lambda _: self.fail("ambiguous dispatch"))
        port = SimpleNamespace(cast=lambda obj, _: obj)
        result = read_bounds(port, doc, {"view": view}, {"view": ["1"]})
        self.assertEqual(result["boxes"], {})

    def test_unreadable_view_does_not_drop_other_views(self):
        def unavailable(_):
            raise ValueError("cannot enumerate view")

        bad = SimpleNamespace(Reference=200, Objects=unavailable)
        good = SimpleNamespace(Objects=lambda _: SimpleNamespace(Reference=1))
        doc = SimpleNamespace(GetObjectsGabarit=lambda _: (True, 0., 1., 2., 1.))
        port = SimpleNamespace(cast=lambda obj, _: obj)
        result = read_bounds(port, doc, {"bad": bad, "good": good}, {"bad": ["2"], "good": ["1"]})
        self.assertEqual(result, {"boxes": {"1": [0., 1., 2., 1.]}, "view_refs": {"bad": "200"}})


if __name__ == "__main__":
    unittest.main()
