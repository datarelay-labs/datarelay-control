"""Native-only differential and normative correctness tests (explicit invocation)."""
import random
import unittest

from app.runtime.copy_utils import copy_json_value
from scripts.perf.rust_copy_poc.probe import load_native, python_copy


class NativeCopyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.native = load_native()

    def candidate(self, value):
        out = self.native.try_copy_json(value)
        return python_copy(value) if out is None else out

    def test_random_holdout(self):
        rng = random.Random(46620261129)
        atoms = [None, True, False, 2**130, -(2**130), -0.0, 0.25,
                 "한글\U0001f6e1", "\ud800", ""]
        def gen(depth):
            if not depth or rng.randrange(3) == 0:
                return rng.choice(atoms)
            if rng.randrange(2):
                return [gen(depth - 1) for _ in range(rng.randrange(5))]
            return {str(i): gen(depth - 1) for i in range(rng.randrange(5))}
        for _ in range(2400):
            source = gen(5)
            actual = self.candidate(source)
            self.assertEqual(actual, copy_json_value(source))
            self.assertIs(type(actual), type(source))

    def test_no_aliases_and_scalar_identity(self):
        scalar = 2**130
        shared = [scalar, {"x": "한글"}]
        source = {"a": shared, "b": shared}
        actual = self.candidate(source)
        self.assertIs(actual["a"][0], scalar)
        self.assertIsNot(actual["a"], shared)
        self.assertIsNot(actual["a"], actual["b"])
        actual["a"][1]["x"] = "changed"
        self.assertEqual(source["a"][1]["x"], "한글")
        self.assertEqual(actual["b"][1]["x"], "한글")

    def test_unsupported_and_depth(self):
        class DictSubclass(dict):
            def items(self):
                return [("override", 42)]
        for value in [DictSubclass(), {1: [2]}, {"x": (1, 2)}, {"x": object()}]:
            self.assertIsNone(self.native.try_copy_json(value))
            self.assertEqual(self.candidate(value), copy_json_value(value))
        value = []
        for _ in range(80):
            value = [value]
        self.assertIsNone(self.native.try_copy_json(value))
        self.assertEqual(self.candidate(value), copy_json_value(value))

    def test_cycles_keep_python_error(self):
        value = []
        value.append(value)
        self.assertIsNone(self.native.try_copy_json(value))
        with self.assertRaises(RecursionError):
            self.candidate(value)


if __name__ == "__main__":
    unittest.main()
