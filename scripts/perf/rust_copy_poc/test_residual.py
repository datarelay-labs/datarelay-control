"""Independent native residual contract and randomized concrete-path tests."""
import copy
import random
import unittest

from app.mappers.pass_through import _apply_selected_removals
from scripts.perf.rust_copy_poc.probe import load_native


class NativeResidualTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.native = load_native()

    def check_projection(self, source, paths, expected):
        before = copy.deepcopy(source)
        result = self.native.try_residual(source, tuple(paths))
        self.assertIsNotNone(result, "native path must be exercised")
        self.assertEqual(result, expected)
        self.assertEqual(source, before)
        self.assertEqual(list(result), list(expected))
        return result

    def test_original_array_indices_and_empty_containers(self):
        source = {"a": [{"x": 1}, {"x": 2}, {"x": 3}, {}],
                  "untouched": {"empty": [], "obj": {}}, "a.b": 2**130}
        result = self.check_projection(
            source, [("a", 0), ("a", 2, "x")],
            {"a": [{"x": 2}, {}], "untouched": {"empty": [], "obj": {}},
             "a.b": 2**130})
        result["a"][0]["x"] = 99
        result["untouched"]["empty"].append(1)
        self.assertEqual(source["a"][1]["x"], 2)
        self.assertEqual(source["untouched"]["empty"], [])

    def test_overlapping_and_root(self):
        source = {"a": {"x": 1, "y": 2}, "b": 3}
        self.check_projection(source, [("a",), ("a", "x")], {"b": 3})
        self.check_projection(source, [(), ("a", "x")], {})
        self.check_projection(source, [], source)

    def test_literal_keys_and_unicode(self):
        source = {"": 1, "a.b": 2, "a": {"b": 3}, "\ud800": 4, "한글": 5}
        self.check_projection(source, [("",), ("a.b",), ("\ud800",)],
                              {"a": {"b": 3}, "한글": 5})

    def test_unsupported_inputs(self):
        class DictSubclass(dict):
            pass
        for source, paths in [
            ({"a": DictSubclass(x=1)}, (("a",),)),
            ({"a": object()}, (("a",),)),
            ({"a": [1]}, (("a", -1),)),
            ({"a": [1]}, (("a", 4),)),
            ({"a": 1}, (("missing",),)),
            ({"a": [1]}, (("a", True),)),
            ({1: "non-json"}, ((),)),
        ]:
            self.assertIsNone(self.native.try_residual(source, paths))
        deep = []
        for _ in range(80):
            deep = [deep]
        self.assertIsNone(self.native.try_residual({"a": deep}, (("a",),)))

    def test_random_holdout(self):
        rng = random.Random(46620261130)
        atoms = [None, True, False, 2**130, -0.0, "한글", "\ud800"]
        keys = ["", "x", "a.b", "한글", "\ud800", "z"]
        def gen(depth):
            if depth == 0 or rng.randrange(3) == 0:
                return rng.choice(atoms)
            if rng.randrange(2):
                return [gen(depth - 1) for _ in range(rng.randrange(5))]
            return {k: gen(depth - 1) for k in rng.sample(keys, rng.randrange(5))}
        def collect(value, prefix=()):
            yield prefix
            if isinstance(value, dict):
                for key, child in value.items():
                    yield from collect(child, (*prefix, key))
            elif isinstance(value, list):
                for i, child in enumerate(value):
                    yield from collect(child, (*prefix, i))
        for _ in range(3000):
            source = {k: gen(4) for k in rng.sample(keys, rng.randrange(1, 6))}
            possible = list(collect(source))
            paths = set(rng.sample(possible, rng.randrange(min(8, len(possible)) + 1)))
            expected = copy.deepcopy(source)
            _apply_selected_removals(expected, paths)
            self.check_projection(source, paths, expected)


if __name__ == "__main__":
    unittest.main()
