"""Patch 6 installer tests: Convertarr-Setup-10.12.1 core, Windows
Programs-and-Features registration, and the uninstaller — all with
stubbed process/HTTP/registry operations.

Run: TZ=America/Phoenix python3 -m unittest discover -s tests
"""
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

V10 = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(V10 / "updater_app"))

import registry as regmod  # noqa: E402
import uninstall as unmod  # noqa: E402
import updater as upmod  # noqa: E402

MASTER_1030 = V10.parent / "Encode-Automation-v10.12.0.ps1"
PWSH = Path.home() / "workspace" / "tools" / "powershell" / "pwsh"


def make_fake_tools(payload: Path, versions=None, contents=None):
    """Stage a complete fake bundled-tools payload (10.12.1):
    the three tool exes with real SHA-256s in tools-manifest.json
    plus a license file, mirroring Get-BundledTools.ps1 output."""
    versions = versions or {}
    contents = contents or {}
    tools_dir = payload / "tools"
    (tools_dir / "licenses").mkdir(parents=True, exist_ok=True)
    manifest = {}
    for name in upmod.TOOL_FILES:
        data = contents.get(name, f"FAKE-{name}".encode())
        (tools_dir / name).write_bytes(data)
        manifest[name] = {
            "version": versions.get(name, "1.0-fake"),
            "sha256": hashlib.sha256(data).hexdigest(),
        }
    (tools_dir / "licenses" / "THIRD-PARTY-NOTICES.txt").write_text(
        "fake notices", encoding="utf-8")
    (tools_dir / "tools-manifest.json").write_text(
        json.dumps({"tools": manifest}), encoding="utf-8")
    return manifest


class FakeOps(upmod.Ops):
    """Scripted process/HTTP layer recording every call in order."""

    def __init__(self, parse_rc=0, http_sequence=(200,), tasklist_out="INFO: No tasks"):
        self.calls = []
        self.parse_rc = parse_rc
        self.http_sequence = list(http_sequence)
        self.tasklist_out = tasklist_out
        self.started = []

    def run(self, argv, timeout=60):
        self.calls.append(list(argv))
        joined = " ".join(argv)
        if "ParseFile" in joined:
            return self.parse_rc, "parse error" if self.parse_rc else ""
        if argv[0] == "tasklist":
            return 0, self.tasklist_out
        return 0, ""

    def http_status(self, url, timeout=5):
        self.calls.append(["HTTP", url])
        if len(self.http_sequence) > 1:
            return self.http_sequence.pop(0)
        return self.http_sequence[0] if self.http_sequence else None

    def start_app(self, exe):
        self.started.append(str(exe))

    def sleep(self, seconds):
        pass


class FakeReg:
    """Dict-backed winreg stand-in."""

    HKEY_CURRENT_USER = "HKCU"
    REG_SZ = 1
    REG_DWORD = 4

    def __init__(self):
        self.store = {}

    def CreateKey(self, root, path):
        self.store.setdefault(path, {})
        return path

    def OpenKey(self, root, path):
        if path not in self.store:
            raise OSError("key not found")
        return path

    def SetValueEx(self, key, name, reserved, type_, value):
        self.store[key][name] = (value, type_)

    def EnumValue(self, key, index):
        items = list(self.store[key].items())
        if index >= len(items):
            raise OSError("no more values")
        name, (value, type_) = items[index]
        return name, value, type_

    def DeleteKey(self, root, path):
        if path not in self.store:
            raise OSError("key not found")
        del self.store[path]

    def CloseKey(self, key):
        pass


class UpdaterTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.install = root / "EncodeAutomation"
        self.v10 = self.install / "v10"
        (self.v10 / "convertarr_app").mkdir(parents=True)
        (self.v10 / "convertarr_app" / "static").mkdir(parents=True)
        (self.install / "tools").mkdir(parents=True)
        self.script_text = MASTER_1030.read_text(encoding="utf-8-sig")
        (self.install / "Encode-Automation.ps1").write_text(self.script_text, encoding="utf-8")
        (self.install / "config.json").write_text(json.dumps(
            {"Settings": {"ModeMigration": "10.12.0"}}), encoding="utf-8")
        (self.install / "state.json").write_text("{}", encoding="utf-8")
        (self.install / "encode-automation.log").write_text(
            "[2026-12-09 15:00:00] [INFO] Convertarr version: 10.12.1\n", encoding="utf-8")
        (self.install / "tools" / "HandBrakeCLI.exe").write_bytes(b"hb")
        (self.v10 / "Convertarr.exe").write_bytes(b"OLD-EXE")
        (self.v10 / "convertarr_app" / "old.py").write_text("old", encoding="utf-8")
        (self.v10 / "convertarr_app" / "static" / "app.css").write_text("old-css", encoding="utf-8")
        (self.v10 / "version.txt").write_text("old-version", encoding="utf-8")
        (self.v10 / "app-actions.log").write_text("actions", encoding="utf-8")
        # Payload
        self.payload = root / "payload"
        (self.payload / "convertarr_app").mkdir(parents=True)
        (self.payload / "convertarr_app" / "static").mkdir(parents=True)
        (self.payload / "Convertarr.exe").write_bytes(b"NEW-EXE")
        (self.payload / "Convertarr-Uninstall.exe").write_bytes(b"UNINSTALL-EXE")
        (self.payload / "convertarr_app" / "new.py").write_text("new", encoding="utf-8")
        (self.payload / "convertarr_app" / "static" / "app.css").write_text("new-css", encoding="utf-8")
        (self.payload / "version.txt").write_text("new-version", encoding="utf-8")
        shutil.copy2(V10 / "updater_app" / "patches.json", self.payload / "patches.json")
        # Simulate the regenerated payload (make_patches.py sets
        # payload_state=complete once the 10.10.0 encoder master
        # lands); the shipped placeholder state is covered by
        # test_patch6_updater.py.
        _payload = json.loads((self.payload / "patches.json").read_text(encoding="utf-8"))
        _payload["payload_state"] = "complete"
        (self.payload / "patches.json").write_text(json.dumps(_payload), encoding="utf-8")
        self.reg = FakeReg()
        self.logs = []

    def tearDown(self):
        self.tmp.cleanup()

    def log(self, msg):
        self.logs.append(str(msg))

    # -- detection + patching -------------------------------------------------
    def test_detect_version(self):
        self.assertEqual(upmod.detect_encoder_version(self.script_text),
                         "10.12.0")
        info = upmod.detect_installed(self.install)
        self.assertEqual(info["encoder_version"], "10.12.0")
        self.assertEqual(info["mode_stamp"], "10.12.0")
        self.assertTrue(info["exe_exists"])

    def test_apply_patches(self):
        patches = json.loads((self.payload / "patches.json").read_text(encoding="utf-8"))["patches"]
        out = upmod.apply_patches(self.script_text, patches)
        self.assertIn('$ScriptVersion = "10.12.1"', out)
        with self.assertRaises(upmod.PatchError):
            upmod.apply_patches("nothing here", patches)
        dup = [{"name": "x", "old": "a", "new": "b"}]
        with self.assertRaises(upmod.PatchError):
            upmod.apply_patches("a a", dup)

    def test_stop_order(self):
        ops = FakeOps()
        self.assertTrue(upmod.stop_all(ops, self.log))
        kinds = []
        for argv in ops.calls:
            joined = " ".join(argv)
            if "Convertarr.exe" in joined and argv[0] == "taskkill":
                kinds.append("app")
            elif "Encode-Automation.ps1" in joined:
                kinds.append("encoder")
            elif "HandBrakeCLI.exe" in joined:
                kinds.append("handbrake")
        self.assertEqual(kinds, ["app", "encoder", "handbrake"])

    # -- full update ------------------------------------------------------------
    def test_update_happy_path(self):
        (self.install / "Encode-Automation.ps1.bak-v1010").write_text("older backup", encoding="utf-8")
        ops = FakeOps(http_sequence=(None, 200))
        code = upmod.run_update(self.install, self.payload, ops, self.reg, self.log)
        self.assertEqual(code, 0)
        script = (self.install / "Encode-Automation.ps1").read_text(encoding="utf-8")
        self.assertIn('$ScriptVersion = "10.12.1"', script)
        backup = self.install / "Encode-Automation.ps1.bak-v10120"
        self.assertTrue(backup.exists())
        self.assertIn('$ScriptVersion = "10.12.0"', backup.read_text(encoding="utf-8"))
        self.assertFalse((self.install / "Encode-Automation.ps1.bak-v1010").exists(),
                         "cleanup keeps exactly one rollback backup")
        self.assertEqual((self.v10 / "Convertarr.exe").read_bytes(), b"NEW-EXE")
        self.assertEqual((self.v10 / "Convertarr-Uninstall.exe").read_bytes(), b"UNINSTALL-EXE")
        self.assertTrue((self.v10 / "convertarr_app" / "new.py").exists())
        self.assertFalse((self.v10 / "convertarr_app" / "old.py").exists())
        self.assertEqual((self.v10 / "convertarr_app" / "static" / "app.css").read_text(encoding="utf-8"), "new-css")
        self.assertFalse((self.v10 / ".update-staging").exists(), "no temp residue")
        self.assertEqual(len(ops.started), 1)
        reg = regmod.read_registration(self.reg)
        self.assertEqual(reg["DisplayName"], "Convertarr")
        self.assertEqual(reg["DisplayVersion"], "10.12.1")
        self.assertEqual(reg["Publisher"], "Convertarr")
        self.assertEqual(reg["InstallLocation"], str(self.install))
        self.assertIn("Convertarr-Uninstall.exe", reg["UninstallString"])
        self.assertTrue(reg["UninstallString"].startswith('"'))
        self.assertEqual(reg["NoModify"], 1)
        self.assertEqual(reg["NoRepair"], 1)

    def test_parse_failure_rolls_back(self):
        ops = FakeOps(parse_rc=1)
        code = upmod.run_update(self.install, self.payload, ops, self.reg, self.log)
        self.assertEqual(code, 1)
        self.assertEqual((self.install / "Encode-Automation.ps1").read_text(encoding="utf-8"),
                         self.script_text)
        self.assertEqual((self.v10 / "Convertarr.exe").read_bytes(), b"OLD-EXE")
        self.assertTrue((self.v10 / "convertarr_app" / "old.py").exists())
        self.assertFalse((self.v10 / ".update-staging").exists())

    def test_verify_failure_rolls_back(self):
        ops = FakeOps(http_sequence=(None,))
        code = upmod.run_update(self.install, self.payload, ops, self.reg, self.log)
        self.assertEqual(code, 1)
        self.assertEqual((self.install / "Encode-Automation.ps1").read_text(encoding="utf-8"),
                         self.script_text)
        self.assertEqual((self.v10 / "Convertarr.exe").read_bytes(), b"OLD-EXE")

    def test_already_current_refreshes_registration(self):
        patches = json.loads((self.payload / "patches.json").read_text(encoding="utf-8"))["patches"]
        (self.install / "Encode-Automation.ps1").write_text(
            upmod.apply_patches(self.script_text, patches), encoding="utf-8")
        ops = FakeOps()
        code = upmod.run_update(self.install, self.payload, ops, self.reg, self.log)
        self.assertEqual(code, 0)
        self.assertEqual(ops.calls, [], "no stop/patch when already current")
        self.assertEqual(regmod.read_registration(self.reg)["DisplayVersion"], "10.12.1")

    def test_wrong_version_aborts_clean(self):
        (self.install / "Encode-Automation.ps1").write_text(
            '$ScriptVersion = "10.1.0"\n', encoding="utf-8")
        ops = FakeOps()
        code = upmod.run_update(self.install, self.payload, ops, self.reg, self.log)
        self.assertEqual(code, 2)
        self.assertFalse((self.install / "Encode-Automation.ps1.bak-v10120").exists())
        self.assertEqual((self.v10 / "Convertarr.exe").read_bytes(), b"OLD-EXE")

    # -- registry ---------------------------------------------------------------
    def test_registry_roundtrip(self):
        regmod.write_registration(self.reg, self.install, "10.12.0",
                                  self.v10 / "Convertarr-Uninstall.exe",
                                  self.v10 / "Convertarr.exe", 12345)
        values = regmod.read_registration(self.reg)
        self.assertEqual(values["EstimatedSize"], 12345)
        self.assertIn("Convertarr.exe,0", values["DisplayIcon"])
        self.assertTrue(regmod.remove_registration(self.reg))
        self.assertIsNone(regmod.read_registration(self.reg))
        self.assertFalse(regmod.remove_registration(self.reg))

    # -- uninstall ----------------------------------------------------------------
    def test_uninstall_plan_keep_vs_remove(self):
        keep_plan = unmod.plan_uninstall(self.install, keep_data=True)
        remove_plan = unmod.plan_uninstall(self.install, keep_data=False)
        keep_actions = {str(s.get("path")): s["action"] for s in keep_plan if s.get("path")}
        remove_actions = {str(s.get("path")): s["action"] for s in remove_plan if s.get("path")}
        cfg = str(self.install / "config.json")
        script = str(self.install / "Encode-Automation.ps1")
        self.assertEqual(keep_actions[cfg], "keep")
        self.assertEqual(keep_actions[script], "keep")
        self.assertEqual(remove_actions[cfg], "remove_file")
        self.assertEqual(remove_actions[script], "remove_file")
        exe = str(self.v10 / "Convertarr.exe")
        self.assertEqual(keep_actions[exe], "remove_file")
        # Media safety: every file/dir target lives inside the install dir.
        for plan in (keep_plan, remove_plan):
            for step in plan:
                if step.get("path") and not step.get("outside_install_ok"):
                    self.assertTrue(unmod._under(step["path"], self.install),
                                    f"target outside install dir: {step['path']}")

    def test_uninstall_execute_keep_data(self):
        regmod.write_registration(self.reg, self.install, "10.12.0",
                                  self.v10 / "Convertarr-Uninstall.exe",
                                  self.v10 / "Convertarr.exe")
        ops = FakeOps()
        code = unmod.run_uninstall(self.install, keep_data=True, ops=ops,
                                   reg=self.reg, log=self.log,
                                   start_menu_dir=Path(self.tmp.name) / "StartMenu")
        self.assertEqual(code, 0)
        self.assertFalse((self.v10 / "Convertarr.exe").exists())
        self.assertFalse((self.v10 / "convertarr_app").exists())
        self.assertFalse((self.install / "tools").exists())
        self.assertTrue((self.install / "config.json").exists())
        self.assertTrue((self.install / "state.json").exists())
        self.assertTrue((self.install / "Encode-Automation.ps1").exists())
        self.assertTrue((self.v10 / "app-actions.log").exists())
        self.assertIsNone(regmod.read_registration(self.reg))
        self.assertTrue(any(argv[0] == "schtasks" for argv in ops.calls))
        self.assertTrue(any("Convertarr v10" in " ".join(argv) for argv in ops.calls))

    def test_uninstall_execute_remove_data(self):
        ops = FakeOps()
        code = unmod.run_uninstall(self.install, keep_data=False, ops=ops,
                                   reg=self.reg, log=self.log,
                                   start_menu_dir=Path(self.tmp.name) / "StartMenu")
        self.assertEqual(code, 0)
        self.assertFalse((self.install / "config.json").exists())
        self.assertFalse((self.install / "Encode-Automation.ps1").exists())
        self.assertFalse((self.v10 / "app-actions.log").exists())

    # -- build script ---------------------------------------------------------------
    def test_build_script(self):
        text = (V10 / "Build-SetupExe.ps1").read_text(encoding="utf-8")
        for needle in ("Convertarr-Setup-10.12.1", "Convertarr-Uninstall",
                       "payload", "patches.json", "PyInstaller",
                       "Smart App Control", "Get-BundledTools",
                       "tools-manifest.json", "HandBrakeCLI.exe"):
            self.assertIn(needle, text)
        # The pre-rename script name forwards to the real build.
        fwd = (V10 / "Build-UpdateExe.ps1").read_text(encoding="utf-8")
        self.assertIn("Build-SetupExe.ps1", fwd)
        if PWSH.exists():
            for script in ("Build-SetupExe.ps1", "Build-UpdateExe.ps1",
                           "Get-BundledTools.ps1"):
                proc = subprocess.run(
                    [str(PWSH), "-NoProfile", "-Command",
                     "$e=$null; [void][System.Management.Automation.Language.Parser]"
                     f"::ParseFile('{(V10 / script)}', [ref]$null, [ref]$e); "
                     "if ($e -and $e.Count -gt 0) { exit 1 }"],
                    capture_output=True, text=True, timeout=60)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main()
