"""DPAPI secret-protection tests.

CI runs the bulk of the suite with CONVERTARR_TEST_DPAPI_STUB=1
because GitHub's Windows runners do not reliably provide a
loaded per-user DPAPI profile. This module keeps real coverage:
the stub round-trip is asserted explicitly, and the real
PowerShell/DPAPI round-trip is exercised whenever the
environment can actually do DPAPI (it skips, with the reason,
only when DPAPI genuinely fails here).

Run: TZ=America/Phoenix python3 -m unittest discover -s tests
"""
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from convertarr_app.config_store import (  # noqa: E402
    STUB_ENV_VAR, STUB_PREFIX, _powershell_dpapi,
    protect_secret, unprotect_secret,
)


class DpapiStubTest(unittest.TestCase):
    def test_stub_roundtrip_when_env_set(self):
        with mock.patch.dict(os.environ, {STUB_ENV_VAR: "1"}):
            cipher = protect_secret("test-key-123")
            self.assertTrue(cipher.startswith(STUB_PREFIX))
            self.assertNotIn("test-key-123", cipher)
            self.assertEqual(unprotect_secret(cipher), "test-key-123")

    def test_empty_secret_stays_empty(self):
        self.assertEqual(protect_secret(""), "")
        self.assertEqual(unprotect_secret(""), "")

    def test_stub_ciphertext_decodes_without_env(self):
        # A stub value written under the CI seam must still decode
        # after the env var is gone (unprotect keys off the prefix).
        with mock.patch.dict(os.environ, {STUB_ENV_VAR: "1"}):
            cipher = protect_secret("abc")
        env = {k: v for k, v in os.environ.items() if k != STUB_ENV_VAR}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(unprotect_secret(cipher), "abc")


class RealDpapiTest(unittest.TestCase):
    def test_real_roundtrip_or_clean_skip(self):
        if sys.platform != "win32":
            # Non-Windows seam is the stub by design; assert the
            # round-trip there instead of skipping outright.
            cipher = protect_secret("round-trip")
            self.assertEqual(unprotect_secret(cipher), "round-trip")
            return
        env = {k: v for k, v in os.environ.items() if k != STUB_ENV_VAR}
        with mock.patch.dict(os.environ, env, clear=True):
            try:
                cipher = _powershell_dpapi("round-trip-42", protect=True)
            except RuntimeError as exc:
                self.skipTest(f"DPAPI unavailable in this environment: {exc}")
            # SecureString/ProtectedData output is a hex DPAPI blob.
            self.assertRegex(cipher, r"^[0-9a-fA-F]+$")
            self.assertEqual(len(cipher) % 2, 0)
            self.assertNotIn("round-trip-42", cipher)
            plain = _powershell_dpapi(cipher, protect=False)
            self.assertEqual(plain, "round-trip-42")
            # And through the public API with the stub seam off.
            self.assertEqual(unprotect_secret(protect_secret("via-api")), "via-api")


if __name__ == "__main__":
    unittest.main()
