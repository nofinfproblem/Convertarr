"""Patch 7 updater tests: Smart App Control (WinError 4551)
restart handling.

Live failure Dec 8 08:12/08:15 MST: the updater patched to
10.7.0, the programmatic restart launch was blocked with
WinError 4551 (Application Control), and the updater rolled
back to 10.3.0 — twice, looping. A 4551 is not a patch
failure: the updater must keep the patched state, retry
through the Windows shell, then ask for a manual double-click
start and verify (HTTP 200, ~2 min poll). Rollback happens
only when verification still fails after the manual attempt,
with the 4551 cause named.

Run: TZ=America/Phoenix python3 -m unittest discover -s tests
"""
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

V10 = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(V10 / "updater_app"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import updater as upmod  # noqa: E402
from test_updater import FakeOps, FakeReg, make_fake_tools  # noqa: E402

MASTER_1030 = V10.parent / "Encode-Automation-v10.12.0.ps1"


def sac_error():
    err = OSError("An Application Control policy has blocked this file")
    err.winerror = 4551
    return err


class SacOps(FakeOps):
    """Direct launch blocked by SAC; shell behavior configurable."""

    def __init__(self, shell_blocked=True, http_sequence=(200,), **kw):
        super().__init__(http_sequence=http_sequence, **kw)
        self.shell_blocked = shell_blocked
        self.shell_started = []
        self.prompts = []

    def start_app(self, exe):
        self.started.append(str(exe))
        raise sac_error()

    def start_app_shell(self, exe):
        self.shell_started.append(str(exe))
        if self.shell_blocked:
            raise sac_error()

    def prompt_enter(self, message):
        self.prompts.append(message)


class SacUpdaterTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.install = root / "EncodeAutomation"
        self.v10 = self.install / "v10"
        (self.v10 / "convertarr_app").mkdir(parents=True)
        self.script_text = MASTER_1030.read_text(encoding="utf-8-sig")
        (self.install / "Encode-Automation.ps1").write_text(
            self.script_text, encoding="utf-8")
        (self.install / "config.json").write_text(json.dumps(
            {"Settings": {"ModeMigration": "10.12.0"}}), encoding="utf-8")
        (self.install / "encode-automation.log").write_text(
            "[2026-12-09 15:00:00] [INFO] Convertarr version: 10.12.1\n", encoding="utf-8")
        (self.v10 / "Convertarr.exe").write_bytes(b"OLD-EXE")
        (self.v10 / "convertarr_app" / "old.py").write_text("old", encoding="utf-8")
        self.payload = root / "payload"
        (self.payload / "convertarr_app").mkdir(parents=True)
        (self.payload / "Convertarr.exe").write_bytes(b"NEW-EXE")
        (self.payload / "Convertarr-Uninstall.exe").write_bytes(b"UNINSTALL-EXE")
        (self.payload / "convertarr_app" / "new.py").write_text("new", encoding="utf-8")
        (self.payload / "version.txt").write_text("new-version", encoding="utf-8")
        shutil.copy2(V10 / "updater_app" / "patches.json",
                     self.payload / "patches.json")
        data = json.loads((self.payload / "patches.json").read_text(encoding="utf-8"))
        data["payload_state"] = "complete"
        (self.payload / "patches.json").write_text(json.dumps(data), encoding="utf-8")
        self.reg = FakeReg()
        self.logs = []

    def tearDown(self):
        self.tmp.cleanup()

    def log(self, msg):
        self.logs.append(str(msg))

    def test_is_sac_block(self):
        self.assertTrue(upmod.is_sac_block(sac_error()))
        plain = OSError("something else")
        self.assertFalse(upmod.is_sac_block(plain))
        errno_err = OSError(4551, "blocked")
        self.assertTrue(upmod.is_sac_block(errno_err))

    def test_sac_manual_launch_success_no_rollback(self):
        (self.install / "Encode-Automation.ps1.bak-v1010").write_text(
            "older backup", encoding="utf-8")
        ops = SacOps(shell_blocked=True, http_sequence=(None, None, 200))
        code = upmod.run_update(self.install, self.payload, ops,
                                self.reg, self.log)
        self.assertEqual(code, 0)
        # Patched state kept: 10.12.1 encoder + new exe + new app.
        self.assertIn('$ScriptVersion = "10.12.1"',
                      (self.install / "Encode-Automation.ps1").read_text(encoding="utf-8"))
        self.assertEqual((self.v10 / "Convertarr.exe").read_bytes(), b"NEW-EXE")
        self.assertTrue((self.v10 / "convertarr_app" / "new.py").exists())
        # Manual-launch prompt path taken exactly once, with the
        # exact user-facing text.
        self.assertEqual(len(ops.prompts), 1)
        self.assertIn(upmod.SAC_MANUAL_LAUNCH_TEXT, ops.prompts[0])
        self.assertTrue(any(upmod.SAC_MANUAL_LAUNCH_TEXT in line
                            for line in self.logs))
        self.assertTrue(any("manual start verified" in line
                            for line in self.logs))
        # No rollback; backups pruned to exactly one.
        self.assertFalse(any("Rolling back" in line for line in self.logs))
        self.assertTrue(
            (self.install / "Encode-Automation.ps1.bak-v10120").exists())
        self.assertFalse(
            (self.install / "Encode-Automation.ps1.bak-v1010").exists())
        self.assertFalse((self.v10 / ".update-staging").exists())

    def test_sac_shell_launch_success_skips_prompt(self):
        ops = SacOps(shell_blocked=False, http_sequence=(200,))
        code = upmod.run_update(self.install, self.payload, ops,
                                self.reg, self.log)
        self.assertEqual(code, 0)
        self.assertEqual(len(ops.shell_started), 1)
        self.assertEqual(ops.prompts, [])
        self.assertIn('$ScriptVersion = "10.12.1"',
                      (self.install / "Encode-Automation.ps1").read_text(encoding="utf-8"))

    def test_sac_verify_failure_after_manual_rolls_back(self):
        ops = SacOps(shell_blocked=True, http_sequence=(None,))
        code = upmod.run_update(self.install, self.payload, ops,
                                self.reg, self.log)
        self.assertEqual(code, 1)
        # Rolled back to 10.12.0 + old exe, cause named as 4551.
        self.assertEqual((self.install / "Encode-Automation.ps1").read_text(encoding="utf-8"),
                         self.script_text)
        self.assertEqual((self.v10 / "Convertarr.exe").read_bytes(), b"OLD-EXE")
        self.assertTrue((self.v10 / "convertarr_app" / "old.py").exists())
        joined = "\n".join(self.logs)
        self.assertIn("4551", joined)
        self.assertIn("Smart App Control", joined)
        self.assertIn("Rolling back", joined)
        self.assertEqual(len(ops.prompts), 1)

    def test_non_sac_launch_error_still_rolls_back(self):
        class BoomOps(FakeOps):
            def start_app(self, exe):
                self.started.append(str(exe))
                raise OSError("disk gone")

            def start_app_shell(self, exe):
                self.started.append(str(exe))

            def prompt_enter(self, message):
                raise AssertionError("manual path must not run")

        ops = BoomOps()
        code = upmod.run_update(self.install, self.payload, ops,
                                self.reg, self.log)
        self.assertEqual(code, 1)
        self.assertEqual((self.install / "Encode-Automation.ps1").read_text(encoding="utf-8"),
                         self.script_text)
        self.assertTrue(any("disk gone" in line for line in self.logs))

    def test_fresh_install_sac_manual_success(self):
        text = MASTER_1030.read_text(encoding="utf-8-sig")
        data = json.loads((self.payload / "patches.json").read_text(encoding="utf-8"))
        patched = upmod.apply_patches(text, data["patches"])
        (self.payload / "Encode-Automation.ps1").write_text(
            patched, encoding="utf-8")
        make_fake_tools(self.payload)
        fresh = Path(self.tmp.name) / "FreshHome"
        ops = SacOps(shell_blocked=True, http_sequence=(200,))
        code = upmod.run_update(fresh, self.payload, ops, self.reg,
                                self.log, first_install=True)
        self.assertEqual(code, 0)
        self.assertEqual(len(ops.prompts), 1)
        self.assertIn('$ScriptVersion = "10.12.1"',
                      (fresh / "Encode-Automation.ps1").read_text(encoding="utf-8"))


class FallbackSacMirrorTest(unittest.TestCase):
    def test_ps_fallback_mirrors_sac_handling(self):
        text = (V10.parent / "Update-to-v10.12.1.ps1").read_text(
            encoding="utf-8")
        for needle in ("4551", "Smart App Control blocked the "
                       "automatic restart",
                       "Double-click Convertarr.exe (or the Start "
                       "Menu shortcut) to start Convertarr 10.12.1, "
                       "then press Enter here",
                       "Wait-ConvertarrLogin", "127.0.0.1:6969/login",
                       "startup verification failed after the "
                       "manual start"):
            self.assertIn(needle, text)


if __name__ == "__main__":
    unittest.main()
