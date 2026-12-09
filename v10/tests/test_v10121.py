"""Convertarr 10.12.1 tests: the one-exe bundled release.

Covers: bundled-tools placement rule (place missing / refresh
Convertarr-placed / leave user tools alone), fresh-install tools
gate, already-current tool repair, rollback restoring tools,
app-side tool resolution (bundled folder first, then PATH),
First-Run bundled-tools copy, pinned-tools manifest integrity,
and the 10.12.0 -> 10.12.1 patch chain.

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
FILES = V10.parent
sys.path.insert(0, str(V10 / "updater_app"))
sys.path.insert(0, str(V10))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import updater as upmod  # noqa: E402
from convertarr_app import templates  # noqa: E402
from convertarr_app.config_store import ConfigStore  # noqa: E402
from test_updater import FakeOps, FakeReg, make_fake_tools  # noqa: E402

MASTER_1120 = FILES / "Encode-Automation-v10.12.0.ps1"
MASTER_1121 = FILES / "Encode-Automation-v10.12.1.ps1"
PWSH = Path.home() / "workspace" / "tools" / "powershell" / "pwsh"


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class BundledToolsPlacementTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.install = root / "EncodeAutomation"
        self.v10 = self.install / "v10"
        self.staging = self.v10 / ".update-staging"
        self.payload = root / "payload"
        self.payload.mkdir(parents=True)
        self.logs = []

    def tearDown(self):
        self.tmp.cleanup()

    def log(self, msg):
        self.logs.append(str(msg))

    def test_places_missing_tools_and_writes_marker(self):
        manifest = make_fake_tools(self.payload)
        record = upmod.place_tools(self.install, self.payload,
                                   self.staging, self.log)
        self.assertEqual(sorted(record["placed"]), sorted(upmod.TOOL_FILES))
        for name in upmod.TOOL_FILES:
            dest = self.install / "tools" / name
            self.assertEqual(sha(dest.read_bytes()), manifest[name]["sha256"])
        self.assertTrue(
            (self.install / "tools" / "licenses" / "THIRD-PARTY-NOTICES.txt").exists())
        marker = json.loads(
            (self.install / "tools" / ".convertarr-tools.json").read_text(encoding="utf-8"))
        self.assertEqual(marker["placed_by"], "Convertarr 10.12.1")
        self.assertEqual(set(marker["tools"]), set(upmod.TOOL_FILES))

    def test_refreshes_convertarr_placed_tool_on_version_change(self):
        make_fake_tools(self.payload, versions={"HandBrakeCLI.exe": "1.0"})
        upmod.place_tools(self.install, self.payload, self.staging, self.log)
        # Next release bundles HandBrake 2.0; ffmpeg/ffprobe unchanged.
        make_fake_tools(self.payload,
                        versions={"HandBrakeCLI.exe": "2.0"},
                        contents={"HandBrakeCLI.exe": b"HB-2.0"})
        record = upmod.place_tools(self.install, self.payload,
                                   self.staging, self.log)
        self.assertEqual(record["refreshed"], ["HandBrakeCLI.exe"])
        self.assertEqual((self.install / "tools" / "HandBrakeCLI.exe").read_bytes(),
                         b"HB-2.0")
        marker = json.loads(
            (self.install / "tools" / ".convertarr-tools.json").read_text(encoding="utf-8"))
        self.assertEqual(marker["tools"]["HandBrakeCLI.exe"]["version"], "2.0")

    def test_leaves_user_supplied_tool_alone(self):
        tools = self.install / "tools"
        tools.mkdir(parents=True)
        (tools / "HandBrakeCLI.exe").write_bytes(b"USER-HB")
        make_fake_tools(self.payload)
        record = upmod.place_tools(self.install, self.payload,
                                   self.staging, self.log)
        self.assertEqual(record["left_alone"], ["HandBrakeCLI.exe"])
        self.assertEqual((tools / "HandBrakeCLI.exe").read_bytes(), b"USER-HB")
        marker = json.loads(
            (tools / ".convertarr-tools.json").read_text(encoding="utf-8"))
        self.assertNotIn("HandBrakeCLI.exe", marker["tools"],
                         "user tools never get a Convertarr marker entry")
        self.assertTrue(any("leaving your HandBrakeCLI.exe" in line
                            for line in self.logs))

    def test_modified_convertarr_tool_is_left_alone(self):
        make_fake_tools(self.payload)
        upmod.place_tools(self.install, self.payload, self.staging, self.log)
        dest = self.install / "tools" / "ffmpeg.exe"
        dest.write_bytes(b"USER-MODIFIED")
        make_fake_tools(self.payload, versions={"ffmpeg.exe": "9.9"},
                        contents={"ffmpeg.exe": b"FF-9.9"})
        record = upmod.place_tools(self.install, self.payload,
                                   self.staging, self.log)
        self.assertIn("ffmpeg.exe", record["left_alone"])
        self.assertEqual(dest.read_bytes(), b"USER-MODIFIED")

    def test_refresh_false_places_only_missing(self):
        make_fake_tools(self.payload, versions={"HandBrakeCLI.exe": "1.0"})
        upmod.place_tools(self.install, self.payload, self.staging, self.log)
        (self.install / "tools" / "ffprobe.exe").unlink()
        make_fake_tools(self.payload, versions={"HandBrakeCLI.exe": "2.0"},
                        contents={"HandBrakeCLI.exe": b"HB-2.0"})
        record = upmod.place_tools(self.install, self.payload,
                                   self.staging, self.log, refresh=False)
        self.assertEqual(record["placed"], ["ffprobe.exe"])
        self.assertEqual(record["refreshed"], [])
        self.assertNotEqual(
            (self.install / "tools" / "HandBrakeCLI.exe").read_bytes(), b"HB-2.0")

    def test_hash_mismatch_after_copy_raises(self):
        manifest = make_fake_tools(self.payload)
        # Corrupt the manifest hash: the placed copy must fail verify.
        mpath = self.payload / "tools" / "tools-manifest.json"
        data = json.loads(mpath.read_text(encoding="utf-8"))
        data["tools"]["ffmpeg.exe"]["sha256"] = "0" * 64
        mpath.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaises(upmod.PatchError):
            upmod.place_tools(self.install, self.payload, self.staging, self.log)

    def test_missing_manifest_warns_and_skips(self):
        record = upmod.place_tools(self.install, self.payload,
                                   self.staging, self.log)
        self.assertEqual(record["placed"], [])
        self.assertTrue(any("no bundled tools" in line for line in self.logs))
        self.assertFalse(upmod.payload_tools_complete(self.payload))

    def test_rollback_restores_tools(self):
        make_fake_tools(self.payload, versions={"HandBrakeCLI.exe": "1.0"})
        upmod.place_tools(self.install, self.payload, self.staging, self.log)
        first_hb = (self.install / "tools" / "HandBrakeCLI.exe").read_bytes()
        make_fake_tools(self.payload, versions={"HandBrakeCLI.exe": "2.0"},
                        contents={"HandBrakeCLI.exe": b"HB-2.0"})
        staging2 = self.v10 / ".update-staging-2"
        upmod.place_tools(self.install, self.payload, staging2, self.log)
        self.assertEqual((self.install / "tools" / "HandBrakeCLI.exe").read_bytes(),
                         b"HB-2.0")
        upmod.restore_tools(self.install, staging2, self.log)
        self.assertEqual((self.install / "tools" / "HandBrakeCLI.exe").read_bytes(),
                         first_hb)
        marker = json.loads(
            (self.install / "tools" / ".convertarr-tools.json").read_text(encoding="utf-8"))
        self.assertEqual(marker["tools"]["HandBrakeCLI.exe"]["version"], "1.0")


class FreshInstallToolsGateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.install = root / "EncodeAutomation"
        self.payload = root / "payload"
        (self.payload / "convertarr_app").mkdir(parents=True)
        (self.payload / "Convertarr.exe").write_bytes(b"NEW-EXE")
        (self.payload / "Convertarr-Uninstall.exe").write_bytes(b"UNINSTALL-EXE")
        (self.payload / "convertarr_app" / "new.py").write_text("new", encoding="utf-8")
        (self.payload / "version.txt").write_text("new-version", encoding="utf-8")
        shutil.copy2(V10 / "updater_app" / "patches.json",
                     self.payload / "patches.json")
        data = json.loads((self.payload / "patches.json").read_text(encoding="utf-8"))
        patched = upmod.apply_patches(
            MASTER_1120.read_text(encoding="utf-8-sig"), data["patches"])
        (self.payload / "Encode-Automation.ps1").write_text(patched, encoding="utf-8")
        self.reg = FakeReg()
        self.logs = []

    def tearDown(self):
        self.tmp.cleanup()

    def log(self, msg):
        self.logs.append(str(msg))

    def test_fresh_install_without_tools_refuses(self):
        ops = FakeOps()
        code = upmod.run_update(self.install, self.payload, ops,
                                self.reg, self.log, first_install=True)
        self.assertEqual(code, 2)
        self.assertFalse(self.install.exists(),
                         "nothing installed when the tools payload is incomplete")
        self.assertTrue(any("one exe delivers all" in line for line in self.logs))

    def test_fresh_install_places_tools(self):
        make_fake_tools(self.payload)
        ops = FakeOps()
        code = upmod.run_update(self.install, self.payload, ops,
                                self.reg, self.log, first_install=True)
        self.assertEqual(code, 0)
        for name in upmod.TOOL_FILES:
            self.assertTrue((self.install / "tools" / name).exists(), name)
        self.assertIn('$ScriptVersion = "10.12.1"',
                      (self.install / "Encode-Automation.ps1").read_text(encoding="utf-8"))


class AppToolResolutionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.install = Path(self.tmp.name) / "EncodeAutomation"
        self.install.mkdir(parents=True)
        self.config = ConfigStore(self.install)

    def tearDown(self):
        self.tmp.cleanup()

    def test_bare_name_resolves_to_bundled_tools(self):
        tools = self.install / "tools"
        tools.mkdir()
        (tools / "ffprobe.exe").write_bytes(b"x")
        self.assertEqual(self.config.resolve_tool("FFprobe"),
                         str(tools / "ffprobe.exe"))

    def test_bare_name_falls_back_to_path_name(self):
        self.assertEqual(self.config.resolve_tool("FFmpeg"), "ffmpeg")

    def test_explicit_path_used_as_is(self):
        self.config.save({"FFprobe": r"D:\Tools\ffprobe.exe"})
        self.assertEqual(self.config.resolve_tool("FFprobe"),
                         r"D:\Tools\ffprobe.exe")

    def test_tools_status_reports_bundled_and_missing(self):
        tools = self.install / "tools"
        tools.mkdir()
        (tools / "HandBrakeCLI.exe").write_bytes(b"x")
        status = self.config.tools_status()
        self.assertTrue(status["HandBrakeCLI"]["bundled"])
        self.assertTrue(status["HandBrakeCLI"]["found"])
        self.assertFalse(status["FFmpeg"]["bundled"])

    def test_setup_page_bundled_tools_copy(self):
        status = {"encoder": {"running": True},
                  "counts": {"placements": 0, "processed": 0}}
        ok = {n: {"found": True, "bundled": True, "resolved": "x"}
              for n in ("HandBrakeCLI", "FFprobe", "FFmpeg")}
        html = templates.setup_page(status, {}, {}, "csrf", tools_status=ok)
        self.assertIn("Bundled tools: HandBrakeCLI, ffmpeg and", html)
        self.assertIn("nothing to download before your first encode", html)
        bad = dict(ok)
        bad["FFmpeg"] = {"found": False, "bundled": False, "resolved": "ffmpeg"}
        html = templates.setup_page(status, {}, {}, "csrf", tools_status=bad)
        self.assertIn("Tools missing: FFmpeg", html)
        self.assertIn("Re-run the", html)


class PinnedToolsTest(unittest.TestCase):
    def test_pinned_manifest_shape(self):
        data = json.loads(
            (V10 / "updater_app" / "tools-pinned.json").read_text(encoding="utf-8"))
        names = {t["name"] for t in data["tools"]}
        self.assertEqual(names, {"HandBrakeCLI", "ffmpeg"})
        for tool in data["tools"]:
            self.assertRegex(tool["sha256"], r"^[0-9a-f]{64}$")
            self.assertTrue(tool["url"].startswith("https://"))
            self.assertTrue(tool["version"])
            keys = {f.get("manifest_key") for f in tool["files"]}
            self.assertTrue(keys & set(upmod.TOOL_FILES))
            outs = [f["out"] for f in tool["files"]]
            self.assertTrue(any(o.startswith("licenses/") for o in outs),
                            "every bundled tool ships its license text")

    def test_get_bundled_tools_script_contract(self):
        text = (V10 / "Get-BundledTools.ps1").read_text(encoding="utf-8")
        for needle in ("tools-pinned.json", "Get-FileHash", "SHA256",
                       "SHA-256 MISMATCH", "Expand-Archive",
                       "tools-manifest.json", "THIRD-PARTY-NOTICES"):
            self.assertIn(needle, text)
        if PWSH.exists():
            proc = subprocess.run(
                [str(PWSH), "-NoProfile", "-Command",
                 "$e=$null; [void][System.Management.Automation.Language.Parser]"
                 f"::ParseFile('{(V10 / 'Get-BundledTools.ps1')}', [ref]$null, [ref]$e); "
                 "if ($e -and $e.Count -gt 0) { exit 1 }"],
                capture_output=True, text=True, timeout=60)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_checksum_verify_logic_with_local_zip(self):
        # Prove the verify pattern Get-BundledTools.ps1 relies on:
        # Get-FileHash SHA-256 over a local file matches hashlib,
        # and a corrupted byte flips it (mismatch -> build fails).
        if not PWSH.exists():
            self.skipTest("pwsh not available")
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "tool.zip"
            f.write_bytes(b"fake-zip-bytes")
            proc = subprocess.run(
                [str(PWSH), "-NoProfile", "-Command",
                 f"(Get-FileHash -LiteralPath '{f}' -Algorithm SHA256).Hash.ToLowerInvariant()"],
                capture_output=True, text=True, timeout=60)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(proc.stdout.strip(), sha(b"fake-zip-bytes"))
            f.write_bytes(b"fake-zip-bytes!")
            proc = subprocess.run(
                [str(PWSH), "-NoProfile", "-Command",
                 f"(Get-FileHash -LiteralPath '{f}' -Algorithm SHA256).Hash.ToLowerInvariant()"],
                capture_output=True, text=True, timeout=60)
            self.assertNotEqual(proc.stdout.strip(), sha(b"fake-zip-bytes"))


class VersionChainTest(unittest.TestCase):
    def test_versions(self):
        self.assertEqual(templates.VERSION, "10.12.1")
        self.assertEqual(upmod.TO_VERSION, "10.12.1")
        self.assertEqual(upmod.FROM_VERSION, "10.12.0")
        self.assertEqual(upmod.ENCODER_BACKUP_NAME,
                         "Encode-Automation.ps1.bak-v10120")
        self.assertIn("10.12.1", upmod.SAC_MANUAL_LAUNCH_TEXT)

    def test_master_tool_resolution_present(self):
        master = MASTER_1121.read_text(encoding="utf-8-sig")
        self.assertIn('$ScriptVersion = "10.12.1"', master)
        self.assertIn("function Resolve-ToolPath", master)
        self.assertIn("$HandBrakeCLI = Resolve-ToolPath $HandBrakeCLI", master)
        self.assertIn('"10.11.0", "10.12.0", "10.12.1"))', master)
        self.assertIn('ModeMigration = "10.12.1"', master)
        self.assertIn("re-run the Convertarr Setup exe to restore them", master)

    def test_patches_reproduce_1121_byte_exact(self):
        data = json.loads(
            (V10 / "updater_app" / "patches.json").read_text(encoding="utf-8"))
        self.assertEqual(data["from_version"], "10.12.0")
        self.assertEqual(data["to_version"], "10.12.1")
        self.assertEqual(data["payload_state"], "complete")
        out = upmod.apply_patches(
            MASTER_1120.read_text(encoding="utf-8-sig"), data["patches"])
        self.assertEqual(out, MASTER_1121.read_text(encoding="utf-8-sig"))

    def test_fallback_targets_1121(self):
        text = (FILES / "Update-to-v10.12.1.ps1").read_text(encoding="utf-8-sig")
        self.assertIn('$ScriptVersion = "10.12.1"', text)
        self.assertIn("Already 10.12.1", text)
        self.assertIn("target is not 10.12.0", text)
        self.assertIn(".bak-v10120", text)
        self.assertIn("Convertarr-Setup-10.12.1.exe", text)

    def test_workflow_bundles_tools(self):
        text = (FILES / ".github" / "workflows" / "build-windows.yml").read_text(
            encoding="utf-8")
        self.assertIn("Get-BundledTools.ps1", text)
        self.assertIn("Build-SetupExe.ps1", text)
        self.assertIn("Convertarr-Setup-*.exe", text)
        self.assertIn("test-v10121.ps1", text)
        self.assertIn("::error::", text, "annotations step stays")


if __name__ == "__main__":
    unittest.main()
