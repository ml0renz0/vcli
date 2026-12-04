"""Fast, Vault-free tests for the opt-in recursive benchmark methodology."""
from __future__ import annotations

from collections import Counter
import os
import tempfile
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from tests.integration import bench_recursive as bench


class RecursiveBenchmarkDesignTests(TestCase):
    def test_cardinalities_are_isolated_and_pair_order_is_alternated(self):
        writes = []
        calls = []
        reported = []

        def fake_api(method, path, data=None, token=None):
            if method == "POST":
                writes.append(path)
                return {}
            if method == "GET":
                # run_set verifies the first and last destination copy.
                index = int(path.rsplit("secret", 1)[1])
                return {"data": {"index": index}}
            raise AssertionError((method, path))

        def fake_run(binary, command, expected_count):
            calls.append((binary.name, command, expected_count))
            if command.startswith("tree "):
                return 1.0, "\n".join(
                    f"secret{i:04d}" for i in range(expected_count)
                )
            if command.startswith("find "):
                return 1.0, "secret0000\n"
            return 1.0, "ok\n"

        with patch.dict(os.environ, {"VAULT_TOKEN": "isolated-test-token"}), \
             patch.object(bench, "api", side_effect=fake_api), \
             patch.object(bench, "run_cli", side_effect=fake_run), \
             patch.object(bench, "report",
                          side_effect=lambda label, samples: reported.append(label)), \
             patch.object(bench, "REPEATS", 2):
            # Deliberately descending order to expose size contamination.
            bench.run_set("fixture", 100, Path("/tmp/base"), Path("/tmp/ref"))
            bench.run_set("fixture", 10, Path("/tmp/base"), Path("/tmp/ref"))

        source_writes = [p for p in writes if "/tree-size-" in p]
        self.assertEqual(len(source_writes), 110)
        sizes = Counter(p.split("/")[1] for p in source_writes)
        self.assertEqual(sizes, {"tree-size-100": 100, "tree-size-10": 10})
        tree_calls = [c for c in calls if c[1].startswith("tree ")]
        self.assertEqual(
            [(name, command, n) for name, command, n in tree_calls],
            [
                ("ref", "tree fixture/tree-size-100/", 100),
                ("base", "tree fixture/tree-size-100/", 100),
                ("base", "tree fixture/tree-size-100/", 100),
                ("ref", "tree fixture/tree-size-100/", 100),
                ("ref", "tree fixture/tree-size-10/", 10),
                ("base", "tree fixture/tree-size-10/", 10),
                ("base", "tree fixture/tree-size-10/", 10),
                ("ref", "tree fixture/tree-size-10/", 10),
            ],
        )
        self.assertEqual(len(reported), 16)

    def test_cli_subprocess_uses_the_active_fixture_token(self):
        """Raft's initialized root token must reach the real CLI, not dev token."""
        observed = {}
        token = "fixture-dynamic-raft-token"

        def fake_subprocess(argv, **kwargs):
            observed["token"] = kwargs["env"]["VAULT_TOKEN"]
            return type("Completed", (), {
                "returncode": 0, "stdout": "secret0000", "stderr": ""
            })()

        with tempfile.TemporaryDirectory() as tmp:
            ca = Path(tmp) / "ca.pem"
            ca.write_text("fixture-only")
            with patch.dict(os.environ, {
                "VAULT_TOKEN": token, "VAULT_CACERT": str(ca),
            }), patch.object(bench.subprocess, "run",
                             side_effect=fake_subprocess):
                bench.run_cli(Path("/tmp/vcli"), "tree kv1/fixture/", 1)
        self.assertEqual(observed["token"], token)

    def test_raft_profiles_require_verified_voters_and_single_leader(self):
        with tempfile.TemporaryDirectory() as tmp:
            ca = Path(tmp) / "ca.pem"
            ca.write_text("fixture-only")
            for voters in (1, 3):
                with self.subTest(voters=voters):
                    topology = {
                        "data": {"config": {"servers": [
                            {"voter": True, "leader": i == 0}
                            for i in range(voters)
                        ]}}
                    }
                    env = {
                        "VAULT_ADDR": "https://127.0.0.1:18000",
                        "VAULT_CACERT": str(ca),
                        "VAULT_TOKEN": "test-dynamic-raft-token",
                        "VCLI_TEST_READONLY_TOKEN": "test-readonly",
                        "VCLI_BENCH_STORAGE": f"raft-{voters}",
                    }
                    with patch.dict(os.environ, env), \
                         patch.object(bench, "VAULT", env["VAULT_ADDR"]), \
                         patch.object(bench, "api", return_value=topology):
                        bench.validate_fixture()
                        topology["data"]["config"]["servers"][-1]["voter"] = False
                        with self.assertRaisesRegex(SystemExit, "topology"):
                            bench.validate_fixture()

    def test_rejects_raft_profile_without_actual_raft_api(self):
        with tempfile.TemporaryDirectory() as tmp:
            ca = Path(tmp) / "ca.pem"
            ca.write_text("fixture-only")
            env = {
                "VAULT_CACERT": str(ca),
                "VAULT_TOKEN": "test-dynamic-raft-token",
                "VCLI_TEST_READONLY_TOKEN": "test-readonly",
                "VCLI_BENCH_STORAGE": "raft-3",
            }
            with patch.dict(os.environ, env), \
                 patch.object(bench, "VAULT", "https://127.0.0.1:18000"), \
                 patch.object(bench, "api", side_effect=RuntimeError("not raft")):
                with self.assertRaisesRegex(RuntimeError, "not raft"):
                    bench.validate_fixture()

    def test_rejects_incomplete_tree_output(self):
        def fake_api(method, path, data=None, token=None):
            return {}

        with patch.dict(os.environ, {"VAULT_TOKEN": "isolated-test-token"}), \
             patch.object(bench, "api", side_effect=fake_api), \
             patch.object(bench, "run_cli", return_value=(1.0, "secret0000")), \
             patch.object(bench, "REPEATS", 2):
            with self.assertRaisesRegex(AssertionError, "expected 3"):
                bench.run_set("fixture", 3, Path("/tmp/base"), None)



    def test_pki_oracle_rejects_missing_duplicate_and_wrong_status(self):
        rows = ("scan (/fixture/branch00/secret0000): 89 days to renew certificate [OK]\n"
                "scan (/fixture/branch01/secret0001): 89 days to renew certificate [OK]\n")
        bench.verify_pki_output(rows, "fixture", 2)
        for bad in (rows.splitlines()[0], rows.replace("secret0001", "secret0000"),
                    rows.replace("[OK]", "[CRITICAL]")):
            with self.assertRaises(AssertionError):
                bench.verify_pki_output(bad, "fixture", 2)

    def test_profile_records_only_fixed_labels_and_durations(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "profile.log"
            log.write_text("GET 1000000\nGET 2000000\nLIST 4000000\nopenssl 5000000\n")
            totals = bench.read_profile(log)
            self.assertEqual(totals["GET"], (2, 3.0))
            self.assertEqual(totals["LIST"], (1, 4.0))
            self.assertEqual(totals["openssl"], (1, 5.0))
            self.assertEqual(totals["health"], (0, 0.0))
            log.write_text("GET -1\n")
            with self.assertRaises(AssertionError):
                bench.read_profile(log)
            log.write_text("secret-path 100\n")
            with self.assertRaises(AssertionError):
                bench.read_profile(log)


if __name__ == "__main__":
    import unittest
    unittest.main()
