"""Synthetic source exports and owned local Git repositories; no application imports."""
from __future__ import annotations

import contextlib
import copy
import hashlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import check_public_source as checker

MANIFEST = "PUBLIC_SOURCE_MANIFEST.json"


class PublicSourceTests(unittest.TestCase):
    def setUp(self):
        owned = tempfile.TemporaryDirectory(prefix="dli-public-source-")
        self.addCleanup(owned.cleanup)
        self.root = Path(owned.name) / "source"
        self.root.mkdir()
        (self.root / "README.md").write_bytes(b"alpha\n")
        self.rows = [self.row("README.md")]
        self.write_manifest()

    def row(self, name):
        data = (self.root / name).read_bytes()
        return {"path": name, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}

    def write_manifest(self, **changes):
        manifest = {"schema": 1, "kind": "public_source_manifest",
                    "excludes_itself": True, "files": copy.deepcopy(self.rows)}
        manifest.update(changes)
        (self.root / MANIFEST).write_text(json.dumps(manifest), encoding="utf-8")

    def make_git(self, autocrlf="false"):
        if not shutil.which("git"):
            self.skipTest("Git is required for tracked-file coverage")
        subprocess.run(["git", "-C", str(self.root), "init", "-q"],
                       check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.root), "-c", f"core.autocrlf={autocrlf}",
                        "add", "--all"], check=True, capture_output=True)

    def check(self):
        output = io.StringIO()
        with patch.object(checker, "ROOT", self.root), contextlib.redirect_stdout(output):
            status = checker.main()
        result = json.loads(output.getvalue())
        self.assertEqual(result["ok"], status == 0)
        return status, {item["type"] for item in result["failures"]}

    def test_clean_export_and_git(self):
        self.assertEqual(self.check(), (0, set()))
        self.make_git()
        self.assertEqual(self.check(), (0, set()))

    def test_autocrlf_checkout_preserves_manifest_bytes(self):
        attributes = Path(__file__).resolve().parents[1] / ".gitattributes"
        (self.root / ".gitattributes").write_bytes(attributes.read_bytes())
        originals = {"README.md": b"first\nsecond\n", "dos.txt": b"first\r\nsecond\r\n"}
        for name, data in originals.items():
            (self.root / name).write_bytes(data)
        self.rows = [self.row(name) for name in (*originals, ".gitattributes")]
        self.write_manifest()
        self.make_git(autocrlf="true")
        for name in originals:
            (self.root / name).unlink()
        subprocess.run(["git", "-C", str(self.root), "-c", "core.autocrlf=true",
                        "checkout-index", "--all", "--force"], check=True, capture_output=True)
        for name, data in originals.items():
            self.assertEqual((self.root / name).read_bytes(), data)
        self.assertEqual(self.check(), (0, set()))

    def test_same_length_edit_fails_sha256(self):
        (self.root / "README.md").write_bytes(b"omega\n")
        status, failures = self.check()
        self.assertEqual(status, 1)
        self.assertIn("manifest_sha256_mismatch", failures)
        self.assertNotIn("manifest_size_mismatch", failures)

    def test_wrong_declared_size_fails(self):
        self.rows[0]["bytes"] += 1
        self.write_manifest()
        status, failures = self.check()
        self.assertEqual(status, 1)
        self.assertIn("manifest_size_mismatch", failures)
        self.assertNotIn("manifest_sha256_mismatch", failures)

    def test_unlisted_file_fails_export_and_git(self):
        (self.root / "llms.txt").write_text("New documentation\n", encoding="utf-8")
        for mode in ("export", "git"):
            with self.subTest(mode=mode):
                if mode == "git":
                    self.make_git()
                status, failures = self.check()
                self.assertEqual(status, 1)
                self.assertIn("source_not_in_manifest", failures)

    def test_missing_source_fails_export_and_git(self):
        (self.root / "README.md").unlink()
        status, failures = self.check()
        self.assertEqual(status, 1)
        self.assertIn("manifest_missing_source", failures)
        (self.root / "README.md").write_bytes(b"alpha\n")
        self.make_git()
        (self.root / "README.md").unlink()
        status, failures = self.check()
        self.assertEqual(status, 1)
        self.assertIn("missing_or_linked_source", failures)

    def test_invalid_manifest_rejected(self):
        cases = [
            {"schema": 2}, {"excludes_itself": False}, {"files": {}},
            {"files": [None]}, {"files": self.rows * 2},
            {"files": [{**self.rows[0], "path": MANIFEST}]},
            *({"files": [{**self.rows[0], "bytes": value}]} for value in (-1, True, "6")),
            *({"files": [{**self.rows[0], "sha256": value}]}
              for value in ("A" * 64, "a" * 63, "z" * 64)),
            {"files": [{**self.rows[0], "path": 12}]},
        ]
        for changes in cases:
            with self.subTest(changes=changes):
                self.write_manifest(**changes)
                self.assertEqual(self.check(), (1, {"invalid_source_manifest"}))
        for content in ("{broken", "[]"):
            with self.subTest(content=content):
                (self.root / MANIFEST).write_text(content, encoding="utf-8")
                self.assertEqual(self.check(), (1, {"invalid_source_manifest"}))

    def test_unsafe_manifest_paths_are_not_read(self):
        outside = self.root.parent / "outside.txt"
        outside.write_bytes(b"alpha\n")
        original_read = Path.read_bytes

        def guarded_read(path):
            if path.resolve() == outside.resolve():
                raise AssertionError("Validator read outside the source directory")
            return original_read(path)

        for name in ("../outside.txt", "/outside.txt", "C:/outside.txt",
                     "a\\outside.txt", "safe/../outside.txt"):
            with self.subTest(path=name):
                self.write_manifest(files=[{**self.rows[0], "path": name}])
                with patch.object(Path, "read_bytes", guarded_read):
                    status, failures = self.check()
                self.assertEqual(status, 1)
                self.assertIn("forbidden_public_path", failures)

    def test_symlinked_source_rejected(self):
        outside = self.root.parent / "outside.txt"
        outside.write_bytes(b"alpha\n")
        (self.root / "README.md").unlink()
        try:
            (self.root / "README.md").symlink_to(outside)
        except (OSError, NotImplementedError) as error:
            self.skipTest(f"Symlinks unavailable: {error}")
        status, failures = self.check()
        self.assertEqual(status, 1)
        self.assertIn("missing_or_linked_source", failures)

    def test_existing_text_and_path_guards_remain(self):
        (self.root / "bad.py").write_text("def broken(:\n", encoding="utf-8")
        self.write_manifest(files=self.rows + [self.row("bad.py")])
        self.assertIn("invalid_text_or_syntax", self.check()[1])
        (self.root / "bad.py").unlink()
        (self.root / "config.json").write_text("{}", encoding="utf-8")
        self.write_manifest(files=self.rows + [self.row("config.json")])
        self.assertIn("forbidden_public_path", self.check()[1])


if __name__ == "__main__":
    unittest.main()
