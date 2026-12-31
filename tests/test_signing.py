"""Test the signing tool with a disposable identity and a temporary DPAPI store."""
import importlib.util
from pathlib import Path
import secrets
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("release_tool", ROOT / "tools/release.py")
tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)
import ReleaseKey


class SigningTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.private = self.folder / "test.dpapi"
        self.key = tool.Ed25519PrivateKey.generate()
        self.enterContext(patch.object(tool, "PRIVATE", self.private))
        self.enterContext(patch.object(ReleaseKey, "PUBLIC_KEY", self.key.public_key().public_bytes_raw()))
        tool.save_key(self.key)

    def test_backup_restore(self):
        password = secrets.token_urlsafe(24)
        backup = self.folder / "backup.pem"
        with patch.object(tool.getpass, "getpass", return_value=password), patch.object(
                sys, "argv", ["release.py", "backup", str(backup)]):
            tool.main()
            self.assertIn(b"ENCRYPTED PRIVATE KEY", backup.read_bytes())
            with patch.object(tool, "PRIVATE", self.folder / "restored.dpapi"):
                sys.argv[1] = "restore"
                tool.main()
                self.assertEqual(self.key.public_key(), tool.read_key().public_key())

    def test_refuse_replacement_and_mismatch(self):
        with self.assertRaises(FileExistsError):
            tool.save_key(tool.Ed25519PrivateKey.generate())
        with patch.object(ReleaseKey, "PUBLIC_KEY", bytes(32)), self.assertRaises(SystemExit):
            tool.read_key()
