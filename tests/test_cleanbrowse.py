"""Browser-free tests for the wipe/keep contract and leftover-session cleanup.

Run with:  python -m unittest discover -s tests -v
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import cleanbrowse as cb  # noqa: E402

EXT_ID = "cjnjffajlomfogmgighbcomnennojnbe"


def _touch(path: Path, text: str = "x") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class WorkingProfileTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.template = Path(self.tmp.name) / "template"
        d = self.template / "Default"
        # Things that must SURVIVE (extensions and their settings).
        _touch(d / "Extensions" / EXT_ID / "1.0_0" / "manifest.json", "{}")
        _touch(d / "Local Extension Settings" / EXT_ID / "000003.log", "vault")
        _touch(d / "Extension State" / "LOG")
        _touch(d / "Secure Preferences", "{}")
        _touch(self.template / "Local State", "{}")
        prefs = {
            "extensions": {"settings": {EXT_ID: {"state": 1}}},
            "profile": {"content_settings": {"exceptions": {
                "site_engagement": {"https://visited.example,*": {"setting": {"rawScore": 4}}},
                "media_engagement": {"https://visited.example,*": {}},
                "notifications": {"https://blocked.example,*": {"setting": 2}},
            }}},
        }
        _touch(d / "Preferences", json.dumps(prefs))
        # Things that must be WIPED (website/user data), old and new layouts.
        for rel in ["Cookies", "Cookies-journal", "History", "Login Data", "Web Data",
                    "Local Storage/leveldb/000003.log", "LocalStorage", "LocalStorage-wal",
                    "SessionStorage", "Sessions/Tabs_1", "Sessions_Encrypted/Tabs_1",
                    "IndexedDB/https_site_0.indexeddb.leveldb/LOG",
                    "Network/Cookies", "annotated_page_contents_db", "DIPS",
                    "Service Worker/Database/000003.log", "Cache/Cache_Data/data_0"]:
            _touch(d / rel)
        _touch(self.template / "segmentation_platform" / "ukm_db")
        self.work = cb.build_working_profile(self.template)
        self.profile = self.work / "profile"

    def tearDown(self):
        cb._remove(self.work, tries=1)
        self.tmp.cleanup()

    def test_extensions_and_settings_kept(self):
        d = self.profile / "Default"
        self.assertTrue((d / "Extensions" / EXT_ID / "1.0_0" / "manifest.json").exists())
        self.assertTrue((d / "Local Extension Settings" / EXT_ID / "000003.log").exists())
        self.assertTrue((d / "Secure Preferences").exists())
        prefs = json.loads((d / "Preferences").read_text(encoding="utf-8"))
        self.assertIn(EXT_ID, prefs["extensions"]["settings"])

    def test_browsing_data_wiped(self):
        d = self.profile / "Default"
        for rel in ["Cookies", "Cookies-journal", "History", "Login Data", "Web Data",
                    "Local Storage", "LocalStorage", "LocalStorage-wal", "SessionStorage",
                    "Sessions", "Sessions_Encrypted", "IndexedDB", "Network",
                    "annotated_page_contents_db", "DIPS", "Service Worker", "Cache"]:
            self.assertFalse((d / rel).exists(), f"{rel} should have been wiped")
        self.assertFalse((self.profile / "segmentation_platform").exists())

    def test_site_history_removed_from_preferences_but_permissions_kept(self):
        prefs = json.loads((self.profile / "Default" / "Preferences").read_text(encoding="utf-8"))
        exc = prefs["profile"]["content_settings"]["exceptions"]
        self.assertEqual(exc["site_engagement"], {})
        self.assertEqual(exc["media_engagement"], {})
        self.assertIn("https://blocked.example,*", exc["notifications"])

    def test_template_untouched(self):
        self.assertTrue((self.template / "Default" / "LocalStorage").exists())
        prefs = json.loads((self.template / "Default" / "Preferences").read_text(encoding="utf-8"))
        self.assertTrue(prefs["profile"]["content_settings"]["exceptions"]["site_engagement"])


class LeftoverSweepTest(unittest.TestCase):
    def _dead_pid(self) -> int:
        p = subprocess.Popen([sys.executable, "-c", "pass"])
        p.wait()
        return p.pid

    def test_pid_alive(self):
        self.assertTrue(cb._pid_alive(os.getpid()))
        self.assertFalse(cb._pid_alive(self._dead_pid()))

    def test_sweep(self):
        tmp = Path(tempfile.gettempdir())
        dead = Path(tempfile.mkdtemp(prefix="cleanbrowse-", dir=tmp))
        _touch(dead / "profile" / "Default" / "History")
        cb._write_pids(dead, self._dead_pid())
        live = Path(tempfile.mkdtemp(prefix="cleanbrowse-", dir=tmp))
        cb._write_pids(live, os.getpid())
        kept = Path(tempfile.mkdtemp(prefix="cleanbrowse-", dir=tmp))
        cb._write_pids(kept, self._dead_pid())
        (kept / cb.KEEP_FILE).touch()
        try:
            cb.sweep_leftovers()
            self.assertFalse(dead.exists(), "abandoned session should be removed")
            self.assertTrue(live.exists(), "running session must not be touched")
            self.assertTrue(kept.exists(), "--keep session must not be touched")
        finally:
            for w in (dead, live, kept):
                cb._remove(w, tries=1)


class RunArgsTest(unittest.TestCase):
    def test_double_dash_not_passed_to_browser(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        template = Path(tmp.name) / "t"
        _touch(template / "Default" / "Preferences", "{}")
        out = Path(tmp.name) / "args.json"
        fake = Path(tmp.name) / "fake_browser.py"
        fake.write_text("import json,sys\nopen(%r,'w').write(json.dumps(sys.argv[1:]))\n" % str(out))
        cfg = {"default_variant": "v", "variants": {"v": {
            "browser": "chrome", "executable": sys.executable,
            "template": str(template), "flags": ["--from-config"]}}}
        # The "browser" is python running fake_browser.py, which records its argv.
        orig = cb.BASE_FLAGS
        cb.BASE_FLAGS = []
        try:
            args = type("A", (), {"variant": None, "keep": False,
                                  "extra": ["--", "--user-agent=X", "https://a.example"]})
            real_popen = cb.subprocess.Popen

            def popen(cmd, *a, **k):
                return real_popen([cmd[0], str(fake), *cmd[1:]], *a, **k)
            cb.subprocess.Popen = popen
            try:
                cb.cmd_run(cfg, args)
            finally:
                cb.subprocess.Popen = real_popen
        finally:
            cb.BASE_FLAGS = orig
        argv = json.loads(out.read_text())
        self.assertNotIn("--", argv)
        self.assertIn("--from-config", argv)
        self.assertTrue(any(a.startswith("--user-data-dir=") for a in argv))
        self.assertIn("--user-agent=X", argv)
        self.assertIn("https://a.example", argv)


if __name__ == "__main__":
    unittest.main()
