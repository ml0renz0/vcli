"""Montage (mount) reports occupancy without leaking any secret payloads."""
from pathlib import Path
import re
import subprocess
import time
import unittest

SOURCE = Path(__file__).resolve().parents[2] / "vcli"

class MountStatusContracts(unittest.TestCase):
    def test_mount_listing_reports_empty_populated_and_non_kv(self):
        text = SOURCE.read_text(encoding="utf-8")
        match = re.search(r"^function _mount\(\)\{.*?^\}", text, re.M | re.S)
        self.assertIsNotNone(match)
        shell = match.group(0) + r"""
TMP="${TMPDIR:-/tmp}"
current_pwd=""
http_code=200
_curl(){
  if [[ $1 == /sys/mounts ]]; then
    printf '{"data":{"kv1/":{"type":"kv","options":{"version":"1"}},"kv2/":{"type":"kv","options":{"version":"2"}},"cubbyhole/":{"type":"cubbyhole"},"sys/":{"type":"system"},"empty/":{"type":"kv"},"broken/":{"type":"kv"}}}\n'
    return 0
  fi
  # The raw endpoint flag ensures KV1 also works if the client map is stale.
  [[ $1 == -_api_path_- ]] || return 97
  shift
  if [[ $1 == /kv1/ && $3 == LIST ]]; then http_code=200; echo '{"data":{"keys":["private-entry"]}}'; return 0; fi
  if [[ $1 == /kv2/metadata/ && $3 == LIST ]]; then http_code=200; echo '{"data":{"keys":["private-entry"]}}'; return 0; fi
  if [[ $1 == /empty/ ]]; then http_code=200; echo '{"data":{"keys":[]}}'; return 0; fi
  if [[ $1 == /broken/ ]]; then http_code=200; echo '{"data":{}}'; return 0; fi
  if [[ $1 == /cubbyhole/ && $3 == LIST ]]; then http_code=404; return 1; fi
  return 19
}
_mount
"""
        out = subprocess.run(["bash", "-c", shell], capture_output=True, text=True, timeout=8)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("cubbyhole/", out.stdout)
        self.assertRegex(out.stdout, r"(?m)^empty/ +kv +empty$")
        self.assertRegex(out.stdout, r"(?m)^broken/ +kv +listing unavailable \(invalid LIST\)$")
        self.assertIn("kv1/", out.stdout)
        self.assertRegex(out.stdout, r"(?m)^kv2/\s+kv\s+contains entries$")
        self.assertIn("contains entries", out.stdout)
        self.assertIn("not a KV secret mount", out.stdout)
        self.assertNotIn("private-entry", out.stdout + out.stderr)

    def test_fast_pki_scan_releases_batch_pipes_on_success_and_failure(self):
        src = SOURCE.read_text(encoding="utf-8")
        fn = re.search(r"^function _getallcertexpiration\(\)\{.*?^\}", src, re.M | re.S)
        self.assertIsNotNone(fn)
        # Exercise the actual timer and captured stdout/stderr. Stub only
        # Vault traversal; the integration suite covers live TLS and X.509.
        shell = fn.group(0) + r"""
_vcli_absolute_path(){ printf '/kv1/test\n'; }
_vcli_leaves(){
    # Give the timer a chance to enter sleep before cancelling it.
    sleep 0.1
    [[ $1 == /kv1/test && $MODE == success ]] || return 1
}
MODE=$1
_getallcertexpiration kv1/test
"""
        for mode, expected in (("success", 0), ("failure", 1)):
            with self.subTest(mode=mode):
                started = time.monotonic()
                out = subprocess.run(["bash", "-c", shell, "test", mode],
                                     capture_output=True, text=True, timeout=10)
                elapsed = time.monotonic() - started
                self.assertEqual(out.returncode, expected, out.stderr)
                self.assertNotIn("large trees may take time", out.stderr)
                self.assertLess(elapsed, 4.0, "Cancelled timer kept batch pipes open")
                if expected:
                    self.assertIn("certificate scan stopped", out.stderr)

if __name__ == "__main__": unittest.main()
