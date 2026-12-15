from __future__ import annotations

import unittest

from tool_bundle_policy import is_runtime_bundle_file


class RuntimeToolBundlePolicyTests(unittest.TestCase):
    def test_excludes_debug_symbols_but_keeps_runtime_files(self) -> None:
        for path in ("tools/Reader.pdb", "tools/Reader.PDB"):
            with self.subTest(path=path):
                self.assertFalse(is_runtime_bundle_file(path))
        for path in ("tools/Reader.exe", "tools/Reader.dll", "tools/Reader.deps.json"):
            with self.subTest(path=path):
                self.assertTrue(is_runtime_bundle_file(path))


if __name__ == "__main__":
    unittest.main()
