"""Checkout-fidelity guard for the byte-exact patch artifacts.

The updater applies exact-match LF text patches
(updater_app/patches.json) to the encoder masters, and the
PowerShell fallback updater carries the same patches as
here-strings. A CRLF checkout (Git for Windows defaults to
core.autocrlf=true) makes every multi-line patch anchor miss,
which is exactly how CI run #5 failed the PowerShell harness
48/50 while the Python suite passed. .gitattributes pins LF
checkout for those files; this test keeps the pin in place.
"""
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
ATTRIBUTES = REPO_ROOT / ".gitattributes"


def _rules():
    rules = {}
    for line in ATTRIBUTES.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        rules[parts[0]] = parts[1:]
    return rules


class GitAttributesTest(unittest.TestCase):
    def test_attributes_file_exists(self):
        self.assertTrue(ATTRIBUTES.is_file(),
                        ".gitattributes missing at repo root")

    def test_powershell_files_pinned_lf(self):
        # Covers the encoder masters, the PS fallback updater
        # (here-string patch payloads) and the harness itself.
        rules = _rules()
        self.assertIn("*.ps1", rules)
        self.assertIn("eol=lf", rules["*.ps1"])

    def test_patch_payload_pinned_lf(self):
        rules = _rules()
        self.assertIn("v10/updater_app/patches.json", rules)
        self.assertIn("eol=lf", rules["v10/updater_app/patches.json"])


if __name__ == "__main__":
    unittest.main()
