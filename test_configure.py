import os
from pathlib import Path
import plistlib
import shutil
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch

import configure


class ConfigureTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "Project & Data"
        self.root.mkdir()
        shutil.copytree(configure.ROOT / "launchd", self.root / "launchd",
                        ignore=shutil.ignore_patterns("local"))
        self.key = self.root / "ssh & key"
        self.key.touch()
        self.values = {
            "MTEAM_API_KEY": "fake-api-key",
            "QBT_USER": "fake-user",
            "QBT_PASS": "fake=# & password",
            "QBT_URL": configure.QBT_URL,
            "MTEAM_SAVEPATH": "Z:/mteam-free",
            "MTEAM_W_PATH": "/mnt/z",
            "MTEAM_WSL_HOST": "seed-box",
            "MTEAM_WSL_SSH_HOST": "seeduser@127.0.0.1",
            "MTEAM_WSL_SSH_PORT": configure.SSH_PORT,
            "MTEAM_WSL_HOSTKEY_ALIAS": "seed-box",
            "MTEAM_SSH_KEY": str(self.key),
            "MTEAM_QBT_REMOTE_PORT": "8765",
            "MTEAM_PYTHON": sys.executable,
        }

    def test_generation_and_offline_check(self):
        configure.write_settings(self.root, self.values)
        configure.check_settings(self.root)
        env = self.root / ".env"
        self.assertEqual(stat.S_IMODE(env.stat().st_mode), 0o600)
        self.assertIn("QBT_PASS=fake=# & password\n", env.read_text())
        local = self.root / configure.LOCAL_PLISTS
        self.assertEqual(len(list(local.glob("*.plist"))), 3)
        for path in local.glob("*.plist"):
            self.assertNotIn("fake", path.read_text())
            self.assertNotIn("REPLACE_", path.read_text())
        with (local / "com.smas.mteam-auto-seed.tunnel.plist").open("rb") as file:
            args = plistlib.load(file)["ProgramArguments"]
        self.assertIn("127.0.0.1:9876:127.0.0.1:8765", args)
        self.assertIn("127.0.0.1:9877:127.0.0.1:22", args)
        self.assertIn("HostKeyAlias=seed-box", args)
        self.assertIn("seeduser@seed-box", args)
        self.assertIn(str(self.key), args)

    def test_existing_env_is_preserved(self):
        env = self.root / ".env"
        env.write_text("keep this")
        with self.assertRaisesRegex(ValueError, "已存在"):
            configure.write_settings(self.root, self.values)
        self.assertEqual(env.read_text(), "keep this")
        self.assertFalse((self.root / configure.LOCAL_PLISTS).exists())

    def test_rollback_if_env_is_created_concurrently(self):
        env = self.root / ".env"
        link = os.link

        def create_competing_env(source, target):
            if target == env:
                env.write_text("other process")
            link(source, target)

        with patch("configure.os.link", side_effect=create_competing_env):
            with self.assertRaises(FileExistsError):
                configure.write_settings(self.root, self.values)
        self.assertEqual(env.read_text(), "other process")
        self.assertFalse((self.root / configure.LOCAL_PLISTS).exists())

    def test_check_rejects_public_permissions_and_changed_plist(self):
        configure.write_settings(self.root, self.values)
        env = self.root / ".env"
        env.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "0600"):
            configure.check_settings(self.root)
        env.chmod(0o600)
        path = self.root / configure.LOCAL_PLISTS / "com.smas.mteam-auto-seed.tunnel.plist"
        path.write_bytes(plistlib.dumps({"Label": "other"}))
        with self.assertRaisesRegex(ValueError, "不一致"):
            configure.check_settings(self.root)

    def test_invalid_values_do_not_create_files(self):
        for field, value in {
            "MTEAM_WSL_HOST": "-oProxyCommand=bad",
            "MTEAM_WSL_SSH_HOST": "seeduser@other-host",
            "MTEAM_QBT_REMOTE_PORT": "65536",
            "MTEAM_W_PATH": "/mnt/w; echo bad",
            "QBT_PASS": "password\nQBT_URL=http://example.com",
        }.items():
            with self.subTest(field=field):
                with self.assertRaisesRegex(ValueError, field):
                    configure.write_settings(self.root, {**self.values, field: value})
                self.assertFalse((self.root / ".env").exists())
                self.assertFalse((self.root / configure.LOCAL_PLISTS).exists())


if __name__ == "__main__":
    unittest.main()
