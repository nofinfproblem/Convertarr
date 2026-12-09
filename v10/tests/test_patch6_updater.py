"""Patch 6 updater tests (Convertarr 10.12.1): locate-from-anywhere.

The update EXE must find the install without assuming cwd or its
own folder (people run Convertarr-Setup-10.12.1.exe from
Downloads): registry InstallLocation first (validated), known
paths second, first-install default last. Also covered: the
placeholder-payload refusal, the fresh-install path, the
diff-to-patches generator (proven against the real
10.2.0 -> 10.3.0 masters), and the PS fallback's locate logic.

Run: TZ=America/Phoenix python3 -m unittest discover -s tests
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

V10 = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(V10 / "updater_app"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import make_patches  # noqa: E402
import registry as regmod  # noqa: E402
import updater as upmod  # noqa: E402
from test_updater import FakeOps, FakeReg, make_fake_tools  # noqa: E402

MASTER_1010 = V10.parent / "Encode-Automation-v10.1.0.ps1"
MASTER_1030 = V10.parent / "Encode-Automation-v10.3.0.ps1"
MASTER_1040 = V10.parent / "Encode-Automation-v10.12.0.ps1"
FALLBACK = V10.parent / "Update-to-v10.12.1.ps1"
PWSH = Path.home() / "workspace" / "tools" / "powershell" / "pwsh"


def make_install(root: Path, with_script=True, with_exe=True) -> Path:
    install = root / "EncodeAutomation"
    (install / "v10").mkdir(parents=True)
    if with_script:
        (install / "Encode-Automation.ps1").write_text(
            '$ScriptVersion = "10.12.0"\n', encoding="utf-8")
    if with_exe:
        (install / "v10" / "Convertarr.exe").write_bytes(b"EXE")
    return install


class LocateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.logs = []

    def tearDown(self):
        self.tmp.cleanup()

    def log(self, msg):
        self.logs.append(str(msg))

    def locate(self, reader, known=(), default=None):
        return upmod.locate_install(
            registry_reader=reader,
            known_paths=known,
            default_dir=default or (self.root / "DefaultHome"),
            log=self.log)

    def test_registry_hit_wins_over_known_path(self):
        registered = make_install(self.root / "registered")
        known = make_install(self.root / "known")
        result = self.locate(lambda: str(registered), known=(known,))
        self.assertEqual(result.install_dir, registered)
        self.assertEqual(result.source, "registry")
        self.assertFalse(result.is_first_install)

    def test_registry_miss_falls_to_known_path(self):
        known = make_install(self.root / "known")
        result = self.locate(lambda: None, known=(known,))
        self.assertEqual(result.install_dir, known)
        self.assertEqual(result.source, "known-path")

    def test_registry_stale_entry_falls_through(self):
        stale = self.root / "gone"  # registry points at a deleted install
        known = make_install(self.root / "known")
        result = self.locate(lambda: str(stale), known=(known,))
        self.assertEqual(result.install_dir, known)
        self.assertEqual(result.source, "known-path")
        self.assertTrue(any("falling through" in line for line in self.logs))

    def test_registry_unrelated_folder_falls_through(self):
        unrelated = self.root / "unrelated"
        unrelated.mkdir()
        (unrelated / "notes.txt").write_text("not an install", encoding="utf-8")
        result = self.locate(lambda: str(unrelated))
        self.assertEqual(result.source, "default-first-install")

    def test_registry_v10_dir_normalizes_to_encoder_dir(self):
        install = make_install(self.root / "reg")
        result = self.locate(lambda: str(install / "v10"))
        self.assertEqual(result.install_dir, install)
        self.assertEqual(result.source, "registry")

    def test_registry_exe_only_install_validates(self):
        install = make_install(self.root / "exeonly", with_script=False)
        result = self.locate(lambda: str(install))
        self.assertEqual(result.install_dir, install)

    def test_registry_reader_failure_falls_through(self):
        def boom():
            raise OSError("registry unavailable")
        known = make_install(self.root / "known")
        result = self.locate(boom, known=(known,))
        self.assertEqual(result.install_dir, known)

    def test_nothing_found_defaults_to_first_install(self):
        result = self.locate(lambda: None)
        self.assertEqual(result.install_dir, self.root / "DefaultHome")
        self.assertEqual(result.source, "default-first-install")
        self.assertTrue(result.is_first_install)
        self.assertTrue(any("first install" in line for line in self.logs))

    def test_cwd_is_irrelevant(self):
        # Simulate the exe sitting in Downloads, with a decoy
        # encoder script beside it: locate must never pick cwd.
        downloads = self.root / "Downloads"
        downloads.mkdir()
        (downloads / "Encode-Automation.ps1").write_text(
            '$ScriptVersion = "10.12.0"\n', encoding="utf-8")
        (downloads / "Convertarr.exe").write_bytes(b"decoy")
        old_cwd = os.getcwd()
        os.chdir(downloads)
        try:
            result = self.locate(lambda: None)
        finally:
            os.chdir(old_cwd)
        self.assertEqual(result.source, "default-first-install")
        self.assertNotEqual(result.install_dir, downloads)

    def test_explicit_install_dir_wins_and_marks_first_install(self):
        target = self.root / "elsewhere"
        result = upmod.resolve_install(
            ["--install-dir", str(target)], registry_reader=lambda: None,
            log=self.log)
        self.assertEqual(result.install_dir, target)
        self.assertEqual(result.source, "explicit")
        self.assertTrue(result.is_first_install)

    def test_explicit_install_dir_existing_install(self):
        install = make_install(self.root / "explicit")
        result = upmod.resolve_install(
            ["--install-dir", str(install / "v10")],
            registry_reader=lambda: None, log=self.log)
        self.assertEqual(result.install_dir, install)
        self.assertFalse(result.is_first_install)

    def test_read_install_location_roundtrip(self):
        reg = FakeReg()
        self.assertIsNone(regmod.read_install_location(reg))
        install = self.root / "EncodeAutomation"
        regmod.write_registration(reg, install, "10.12.0",
                                  install / "v10" / "Convertarr-Uninstall.exe",
                                  install / "v10" / "Convertarr.exe")
        self.assertEqual(regmod.read_install_location(reg), str(install))

    def test_read_install_location_graceful_off_windows(self):
        # No registry module on this platform: must read as None,
        # never raise.
        if sys.platform.startswith("win"):
            self.skipTest("Windows has a real registry")
        self.assertIsNone(regmod.read_install_location())


class PayloadAndFreshInstallTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.install = root / "EncodeAutomation"
        self.v10 = self.install / "v10"
        self.payload = root / "payload"
        (self.payload / "convertarr_app").mkdir(parents=True)
        (self.payload / "Convertarr.exe").write_bytes(b"NEW-EXE")
        (self.payload / "Convertarr-Uninstall.exe").write_bytes(b"UNINSTALL-EXE")
        (self.payload / "convertarr_app" / "new.py").write_text("new", encoding="utf-8")
        (self.payload / "version.txt").write_text("new-version", encoding="utf-8")
        shutil.copy2(V10 / "updater_app" / "patches.json",
                     self.payload / "patches.json")
        # Shipped payload is complete (regenerated from the 10.12.0
        # master); force the placeholder state so refusal tests stay
        # meaningful. complete_payload() flips it back.
        data = json.loads((self.payload / "patches.json").read_text(encoding="utf-8"))
        data["payload_state"] = "placeholder-pending-encoder-master"
        (self.payload / "patches.json").write_text(json.dumps(data), encoding="utf-8")
        self.reg = FakeReg()
        self.logs = []

    def tearDown(self):
        self.tmp.cleanup()

    def log(self, msg):
        self.logs.append(str(msg))

    def complete_payload(self, with_encoder=False):
        data = json.loads((self.payload / "patches.json").read_text(encoding="utf-8"))
        data["payload_state"] = "complete"
        (self.payload / "patches.json").write_text(json.dumps(data), encoding="utf-8")
        make_fake_tools(self.payload)
        if with_encoder:
            text = MASTER_1040.read_text(encoding="utf-8-sig")
            patched = upmod.apply_patches(text, data["patches"])
            (self.payload / "Encode-Automation.ps1").write_text(
                patched, encoding="utf-8")

    def make_existing_install(self):
        (self.v10 / "convertarr_app").mkdir(parents=True)
        shutil.copy2(MASTER_1040, self.install / "Encode-Automation.ps1")
        (self.install / "config.json").write_text(json.dumps(
            {"Settings": {"ModeMigration": "10.12.0"}}), encoding="utf-8")
        (self.v10 / "Convertarr.exe").write_bytes(b"OLD-EXE")

    def test_placeholder_payload_refuses_and_changes_nothing(self):
        self.make_existing_install()
        before = (self.install / "Encode-Automation.ps1").read_bytes()
        ops = FakeOps()
        code = upmod.run_update(self.install, self.payload, ops,
                                self.reg, self.log)
        self.assertEqual(code, 2)
        self.assertEqual((self.install / "Encode-Automation.ps1").read_bytes(),
                         before)
        self.assertEqual((self.v10 / "Convertarr.exe").read_bytes(), b"OLD-EXE")
        self.assertEqual(ops.calls, [], "refusal happens before stopping anything")
        self.assertTrue(any("payload is incomplete" in line
                            for line in self.logs))

    def test_fresh_install_places_everything(self):
        self.complete_payload(with_encoder=True)
        ops = FakeOps()
        code = upmod.run_update(self.install, self.payload, ops,
                                self.reg, self.log, first_install=True)
        self.assertEqual(code, 0)
        script = (self.install / "Encode-Automation.ps1").read_text(encoding="utf-8")
        self.assertIn('$ScriptVersion = "10.12.1"', script)
        self.assertEqual((self.v10 / "Convertarr.exe").read_bytes(), b"NEW-EXE")
        self.assertTrue((self.v10 / "convertarr_app" / "new.py").exists())
        self.assertFalse((self.v10 / ".update-staging").exists())
        # Bundled tools placed + marker written (10.12.1).
        for name in upmod.TOOL_FILES:
            self.assertTrue((self.install / "tools" / name).exists(), name)
        self.assertTrue(
            (self.install / "tools" / "licenses" / "THIRD-PARTY-NOTICES.txt").exists())
        marker = json.loads(
            (self.install / "tools" / ".convertarr-tools.json").read_text(encoding="utf-8"))
        self.assertEqual(set(marker["tools"]), set(upmod.TOOL_FILES))
        reg = regmod.read_registration(self.reg)
        self.assertEqual(reg["DisplayVersion"], "10.12.1")
        self.assertEqual(reg["InstallLocation"], str(self.install))
        self.assertEqual(len(ops.started), 1)

    def test_fresh_install_without_payload_encoder_refuses(self):
        self.complete_payload(with_encoder=False)
        ops = FakeOps()
        code = upmod.run_update(self.install, self.payload, ops,
                                self.reg, self.log, first_install=True)
        self.assertEqual(code, 2)
        self.assertFalse(self.install.exists(),
                         "nothing created when the payload cannot install")

    def test_version_constants(self):
        self.assertEqual(upmod.TO_VERSION, "10.12.1")
        self.assertEqual(upmod.FROM_VERSION, "10.12.0")
        self.assertEqual(upmod.ENCODER_BACKUP_NAME,
                         "Encode-Automation.ps1.bak-v10120")
        data = json.loads((V10 / "updater_app" / "patches.json").read_text(encoding="utf-8"))
        self.assertEqual(data["from_version"], "10.12.0")
        self.assertEqual(data["to_version"], "10.12.1")
        master = MASTER_1040.read_text(encoding="utf-8-sig")
        out = upmod.apply_patches(master, data["patches"])
        self.assertIn('$ScriptVersion = "10.12.1"', out)
        current = (V10.parent / "Encode-Automation-v10.12.1.ps1").read_text(
            encoding="utf-8-sig")
        self.assertEqual(out, current, "patches reproduce the 10.12.1 master byte-exact")


class GeneratorTest(unittest.TestCase):
    def test_generator_reproduces_1020_from_1010(self):
        old = MASTER_1010.read_text(encoding="utf-8-sig")
        new = MASTER_1030.read_text(encoding="utf-8-sig")
        payload = make_patches.build_payload(old, new)
        self.assertEqual(payload["from_version"], "10.1.0")
        self.assertEqual(payload["to_version"], "10.3.0")
        self.assertEqual(payload["payload_state"], "complete")
        self.assertEqual(make_patches.apply_patches(old, payload["patches"]),
                         new)

    def test_pure_deletion_ending_in_blank_line_reproduces(self):
        # Regression: a deleted block whose region ends with a
        # blank line must reproduce exactly — stripping the
        # old block to one trailing newline left a stray blank
        # line behind (found regenerating the 10.12.0 payload
        # after a dead-code removal).
        old = ('$ScriptVersion = "1.0.0"\n'
               "function Keep-Me {\n}\n\n"
               "function Remove-Me {\n    return 1\n}\n\n"
               "function Keep-Me-Too {\n}\n")
        new = ('$ScriptVersion = "1.0.1"\n'
               "function Keep-Me {\n}\n\n"
               "function Keep-Me-Too {\n}\n")
        payload = make_patches.build_payload(old, new)
        self.assertEqual(make_patches.apply_patches(old, payload["patches"]),
                         new)

    def test_ps_block_render_and_rewrite(self):
        old = MASTER_1010.read_text(encoding="utf-8-sig")
        new = MASTER_1030.read_text(encoding="utf-8-sig")
        payload = make_patches.build_payload(old, new)
        block = make_patches.render_ps_block(payload)
        self.assertIn('$PayloadState = "complete"', block)
        # Names carry $ and quotes in the wild; single-quoted
        # rendering must keep the block parseable.
        self.assertIn("Name = 'P2 $ScriptVersion", block)
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "fallback.ps1"
            target.write_text(
                make_patches.PS_BEGIN + "\n" + make_patches.PS_END + "\n", encoding="utf-8")
            make_patches.rewrite_ps_fallback(target, payload)
            text = target.read_text(encoding="utf-8")
            self.assertIn("P2 $ScriptVersion", text)
            if PWSH.exists():
                proc = subprocess.run(
                    [str(PWSH), "-NoProfile", "-Command",
                     "$e=$null; [void][System.Management.Automation.Language.Parser]"
                     f"::ParseFile('{target}', [ref]$null, [ref]$e); "
                     "if ($e -and $e.Count -gt 0) { exit 1 }"],
                    capture_output=True, text=True, timeout=60)
                self.assertEqual(proc.returncode, 0,
                                 proc.stdout + proc.stderr)


class FallbackScriptTest(unittest.TestCase):
    def test_fallback_locate_logic_and_guards(self):
        text = FALLBACK.read_text(encoding="utf-8")
        for needle in ("Get-ItemProperty", "InstallLocation",
                       "Uninstall\\Convertarr", "C:\\EncodeAutomation",
                       "Find-ConvertarrInstall", "Test-ConvertarrInstall",
                       ".bak-v10120", "PayloadState",
                       "make_patches.py", "Already 10.12.1",
                       "Convertarr-Setup-10.12.1.exe"):
            self.assertIn(needle, text)
        self.assertIn(make_patches.PS_BEGIN, text)
        self.assertIn(make_patches.PS_END, text)

    def test_fallback_parses(self):
        if not PWSH.exists():
            self.skipTest("pwsh not available")
        proc = subprocess.run(
            [str(PWSH), "-NoProfile", "-Command",
             "$e=$null; [void][System.Management.Automation.Language.Parser]"
             f"::ParseFile('{FALLBACK}', [ref]$null, [ref]$e); "
             "if ($e -and $e.Count -gt 0) { exit 1 }"],
            capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_fallback_runs_from_downloads_and_refuses_placeholder(self):
        if not PWSH.exists():
            self.skipTest("pwsh not available")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            install = make_install(root / "home")
            shutil.copy2(MASTER_1040, install / "Encode-Automation.ps1")
            downloads = root / "Downloads"
            downloads.mkdir()
            script = downloads / "Update-to-v10.12.1.ps1"
            shutil.copy2(FALLBACK, script)
            # Shipped payload is complete; force placeholder in the copy
            # so the refusal path stays covered.
            text = script.read_text(encoding="utf-8")
            text = text.replace('$PayloadState = "complete"',
                                '$PayloadState = "placeholder"')
            script.write_text(text, encoding="utf-8")
            proc = subprocess.run(
                [str(PWSH), "-NoProfile", "-File", str(script),
                 "-InstallDir", str(install), "-SkipMutexCheck"],
                capture_output=True, text=True, timeout=120,
                cwd=str(downloads))
            # Placeholder payload: refusal, no change.
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertIn("payload is incomplete", proc.stdout)
            self.assertIn('$ScriptVersion = "10.12.0"',
                          (install / "Encode-Automation.ps1").read_text(encoding="utf-8"))

    def test_fallback_complete_payload_applies_from_downloads(self):
        if not PWSH.exists():
            self.skipTest("pwsh not available")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            install = make_install(root / "home")
            shutil.copy2(MASTER_1040, install / "Encode-Automation.ps1")
            downloads = root / "Downloads"
            downloads.mkdir()
            script = downloads / "Update-to-v10.12.1.ps1"
            shutil.copy2(FALLBACK, script)
            proc = subprocess.run(
                [str(PWSH), "-NoProfile", "-File", str(script),
                 "-InstallDir", str(install), "-SkipMutexCheck"],
                capture_output=True, text=True, timeout=180,
                cwd=str(downloads))
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn('$ScriptVersion = "10.12.1"',
                          (install / "Encode-Automation.ps1").read_text(encoding="utf-8"))
            self.assertTrue(
                (install / "Encode-Automation.ps1.bak-v10120").exists())


class BuildScriptTest(unittest.TestCase):
    def test_build_script_1030(self):
        text = (V10 / "Build-SetupExe.ps1").read_text(encoding="utf-8")
        for needle in ("Convertarr-Setup-10.12.1", "payload_state",
                       "Encode-Automation-v10.12.0.ps1", "make_patches.py",
                       "first install", "Get-BundledTools.ps1",
                       "tools-manifest.json", "HandBrakeCLI.exe",
                       "ffmpeg.exe", "ffprobe.exe"):
            self.assertIn(needle, text)
        self.assertNotIn("Convertarr-Update-10.12.0.exe", text)
        self.assertNotIn("--name Convertarr-Update", text)


if __name__ == "__main__":
    unittest.main()
