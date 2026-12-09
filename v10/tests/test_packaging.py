"""Packaging-kit tests: spec, version resource, icon, frozen path resolution.

The .exe itself builds only on Windows (PyInstaller cannot cross-compile);
these tests prove everything provable in the sandbox.
"""
import py_compile
import sys
import tempfile
import unittest
from pathlib import Path

V10 = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(V10))

from convertarr_app import resources


class PackagingTest(unittest.TestCase):
    def test_spec_compiles_and_declares_convertarr(self):
        spec = V10 / "convertarr.spec"
        py_compile.compile(str(spec), doraise=True)
        text = spec.read_text(encoding="utf-8")
        self.assertIn('name="Convertarr"', text)
        self.assertIn("console=False", text)          # windowed, no console
        self.assertIn("icon.ico", text)
        self.assertIn("version.txt", text)
        self.assertIn("pystray._win32", text)          # tray backend hidden import
        self.assertIn("convertarr_entry.py", text)
        # onefile: EXE receives binaries+datas directly (no COLLECT)
        self.assertNotIn("COLLECT(", text)
        self.assertIn("a.binaries", text)
        self.assertIn("a.datas", text)
        # static assets + font license bundled
        self.assertIn('"static"', text)
        self.assertIn('"licenses"', text)

    def test_entry_compiles(self):
        py_compile.compile(str(V10 / "convertarr_entry.py"), doraise=True)

    def test_version_resource(self):
        text = (V10 / "version.txt").read_text(encoding="utf-8")
        for needle in ("VSVersionInfo", "ProductName', 'Convertarr",
                       "FileDescription', 'Convertarr",
                       "CompanyName', 'Convertarr",
                       "OriginalFilename', 'Convertarr.exe",
                       "filevers=(10, 4, 0, 0)", "prodvers=(10, 4, 0, 0)"):
            self.assertIn(needle, text)
        try:
            from PyInstaller.utils.win32.versioninfo import load_version_info_from_text_file
            info = load_version_info_from_text_file(str(V10 / "version.txt"))
            strings = {}

            def collect(node):
                # PyInstaller's tree mixes StringStruct nodes with
                # VarStruct values (e.g. Translation [1033, 1200]
                # arrives as bare ints); collect only real
                # name->string entries and walk everything else.
                name = getattr(node, "name", None)
                val = getattr(node, "val", None)
                if isinstance(name, str) and isinstance(val, str):
                    strings[name] = val
                for child in getattr(node, "kids", None) or []:
                    collect(child)

            collect(info)
        except ImportError:
            # PyInstaller's parser needs win32api (Windows-only). Its text
            # format is Python evaluated with these constructors in scope,
            # so validate the same grammar with stubs.
            strings = {}

            class _Node:
                def __init__(self, *a, **kw):
                    self.args, self.kw = a, kw

            def _string_struct(name, val):
                strings[name] = val
                return _Node(name, val)

            ns = {
                "VSVersionInfo": _Node, "FixedFileInfo": _Node,
                "StringFileInfo": _Node, "StringTable": _Node,
                "StringStruct": _string_struct,
                "VarFileInfo": _Node, "VarStruct": _Node,
            }
            exec(compile(text, "version.txt", "eval"), ns)  # noqa: S102 - our own file
        self.assertEqual(strings.get("ProductName"), "Convertarr")
        self.assertEqual(strings.get("CompanyName"), "Convertarr")
        self.assertEqual(strings.get("FileVersion"), "10.12.1.0")
        self.assertEqual(strings.get("ProductVersion"), "10.12.1.0")
        self.assertEqual(strings.get("OriginalFilename"), "Convertarr.exe")

    def test_icon_is_multi_size_ico(self):
        data = (V10 / "icon.ico").read_bytes()
        self.assertEqual(data[:4], b"\x00\x00\x01\x00")  # ICO magic
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow not installed in this environment")
        with Image.open(V10 / "icon.ico") as im:
            self.assertEqual(im.format, "ICO")
            sizes = set(im.info.get("sizes") or [])
        self.assertIn((256, 256), sizes)
        self.assertIn((16, 16), sizes)

    def test_static_dir_from_source(self):
        d = resources.static_dir()
        self.assertTrue((d / "app.css").exists())
        self.assertTrue((d / "fonts" / "OpenDyslexic-Regular.otf").exists())

    def test_static_dir_with_simulated_meipass(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_static = Path(tmp) / "convertarr_app" / "static"
            fake_static.mkdir(parents=True)
            (fake_static / "app.css").write_text("/* frozen */", encoding="utf-8")
            old = getattr(sys, "_MEIPASS", None)
            sys._MEIPASS = tmp
            try:
                self.assertEqual(resources.static_dir(), fake_static)
                self.assertEqual(resources.resource_path("static", "app.css"),
                                 fake_static / "app.css")
            finally:
                if old is None:
                    del sys._MEIPASS
                else:
                    sys._MEIPASS = old

    def test_default_install_dir_frozen(self):
        with tempfile.TemporaryDirectory() as tmp:
            install = Path(tmp) / "EncodeAutomation"
            exe = install / "v10" / "Convertarr.exe"
            exe.parent.mkdir(parents=True)
            exe.write_bytes(b"MZ")
            old_frozen = getattr(sys, "frozen", None)
            old_exe = sys.executable
            sys.frozen = True
            sys.executable = str(exe)
            try:
                self.assertEqual(resources.default_install_dir(), install.resolve())
                # exe directly in the install dir wins
                (install / "config.json").write_text("{}", encoding="utf-8")
                sys.executable = str(install / "Convertarr.exe")
                self.assertEqual(resources.default_install_dir(), install.resolve())
            finally:
                sys.executable = old_exe
                if old_frozen is None:
                    del sys.frozen
                else:
                    sys.frozen = old_frozen

    def test_default_install_dir_from_source(self):
        # convertarr_app -> v10 -> install dir
        self.assertEqual(resources.default_install_dir(), V10.parent)


if __name__ == "__main__":
    unittest.main(verbosity=2)
