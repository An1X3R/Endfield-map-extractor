"""Compare streamed and parallel asset digests with the reference algorithm."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from extractor_core.digests import sha256_blocks, sha256_bytes, sha256_path


class DigestTests(unittest.TestCase):
    def test_bytes_blocks_and_concurrent_files_match_hashlib(self) -> None:
        payload: bytes = bytes(range(256)) * 4101 + b"\0tail"
        expected: str = hashlib.sha256(payload).hexdigest()
        self.assertEqual(sha256_blocks(()), hashlib.sha256(b"").hexdigest())
        self.assertEqual(sha256_blocks((payload[:3], b"", payload[3:-5], payload[-5:])), expected)
        self.assertEqual(sha256_bytes(payload), expected)
        with TemporaryDirectory() as folder:
            path = Path(folder) / "bundle"
            path.write_bytes(payload)
            with ThreadPoolExecutor(max_workers=4) as pool:
                self.assertEqual(list(pool.map(sha256_path, [path] * 12)), [expected] * 12)
