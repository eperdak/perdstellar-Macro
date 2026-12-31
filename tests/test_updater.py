"""Offline release checks. No real GitHub calls, process launches or production keys."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import Updater as u
from Release import NAME, signed_data, version_tuple
from UpdateUI import Updates


class UpdateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.target = self.directory / NAME
        self.target.write_bytes(b"old")
        self.config = self.directory / "config.ini"
        self.config.write_bytes(b"settings")
        self.key = Ed25519PrivateKey.generate()
        self.enterContext(patch.object(u, "PUBLIC_KEY", self.key.public_key().public_bytes_raw()))
        self.enterContext(patch.object(u, "VERSION", (1, 9, 0, 0)))
        self.get = self.enterContext(patch.object(u.requests, "get"))
        self.release = u.Release("v1.10", "Notes", 3)
        self.info = {"tag_name": self.release.tag, "body": "Notes", "assets": [
            {"name": NAME, "state": "uploaded", "size": 3},
            {"name": u.SIGNATURE, "state": "uploaded", "size": 64}]}
        self.response = self.get.return_value.__enter__.return_value
        self.response.json.return_value = self.info

    def prepare(self, payload=b"new", signature=None):
        data = self.directory / "signed"
        data.write_bytes(b"new")
        signature = signature or self.key.sign(signed_data(self.release.version, data))
        self.response.iter_content.side_effect = [[signature], [payload]]
        return u.prepare(self.release, self.target, Mock())

    def test_numeric_version_order_and_assets(self):
        self.assertEqual(u.latest(), self.release)
        self.assertEqual(version_tuple("v1.5"), version_tuple("1.5.0.0"))
        for bad in ["../v2", "v2.0-beta", "2.0.0.1.1", "v2.65536"]:
            with self.assertRaises(ValueError):
                version_tuple(bad)

    def test_skip_old_draft_and_prerelease(self):
        for overrides in [{"draft": True}, {"prerelease": True}, {"tag_name": "v1.9"}, {"tag_name": "v1.8"}]:
            self.response.json.return_value = dict(self.info, **overrides)
            self.assertIsNone(u.latest())

    def test_missing_signature_or_exe(self):
        for asset in self.info["assets"]:
            self.response.json.return_value = dict(self.info, assets=[asset])
            with self.assertRaises(u.UpdateError):
                u.latest()

    def test_bad_signature_or_partial_payload(self):
        for args in [dict(payload=b"alt"), dict(signature=b"x"*64), dict(payload=b"n"), dict(payload=b"newer")]:
            with self.assertRaises(u.UpdateError):
                self.prepare(**args)
            self.assertFalse(list(self.directory.glob(".perdstellar-*")))
            self.assertEqual(self.target.read_bytes(), b"old")

    def test_prepared_files_checked_again(self):
        stage = self.prepare()
        (stage / NAME).write_bytes(b"alt")
        with self.assertRaises(u.UpdateError):
            u.install(stage)
        (stage / NAME).write_bytes(b"new")
        (stage / "version").write_text("v9.0")
        with self.assertRaises(u.UpdateError):
            u.install(stage)
        self.assertEqual(self.target.read_bytes(), b"old")

    def test_install_backup_config(self):
        stage = self.prepare()
        with patch.object(u, "_boot") as boot:
            u.install(stage)
            boot.assert_called_once_with(self.target, stage)
        self.assertEqual(self.target.read_bytes(), b"new")
        self.assertEqual(self.target.with_suffix(".exe.bak").read_bytes(), b"old")
        self.assertEqual(self.config.read_bytes(), b"settings")

    def test_failed_launch_restores_old_exe(self):
        stage = self.prepare()
        with patch.object(u, "_boot", side_effect=OSError), self.assertRaises(OSError):
            u.install(stage)
        self.assertEqual(self.target.read_bytes(), b"old")
        self.assertEqual(self.config.read_bytes(), b"settings")

    def test_stale_helper_cannot_overwrite_changed_installation(self):
        stage = self.prepare()
        self.target.write_bytes(b"another")
        with self.assertRaises(u.UpdateError):
            u.install(stage)
        self.assertEqual(self.target.read_bytes(), b"another")

    def test_active_session_requires_confirmation(self):
        ui = Updates(Mock(started=True))
        with patch.object(sys, "frozen", True, create=True), patch("UpdateUI.messagebox.askyesno", return_value=False):
            ui._confirm(self.release)
        self.assertFalse(ui.installing)
        self.get.assert_not_called()
        ui.app.stop_macro.assert_not_called()

    def test_automatic_check_can_be_disabled(self):
        ui = Updates(Mock())
        ui.app.auto_updates.get.return_value = False
        with patch.object(sys, "frozen", True, create=True), patch.object(ui, "check") as check:
            ui.startup()
            check.assert_not_called()
            ui.app.auto_updates.get.return_value = True
            ui.startup()
            check.assert_called_once_with(manual=False)
