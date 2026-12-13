"""Opt-in recursive-operation benchmark against the disposable native-TLS Vault.

Enabled through VCLI_BENCH_RECURSIVE=1 in tests/integration/run.sh. No timing
thresholds: compare the same fixture and runner with baseline/candidate CLIs.
Never print credentials or secret payloads. No production Vault is permitted.
"""
from __future__ import annotations

import math
import re
import os
from pathlib import Path
import statistics
import shutil
import sys
import subprocess
import tarfile
import tempfile
import time
from uuid import uuid4

from .test_vault import VAULT, ROOT_TOKEN, VCLI, api

SIZES = tuple(int(x) for x in os.getenv("VCLI_BENCH_SIZES", "10,100").split(","))
REPEATS = int(os.getenv("VCLI_BENCH_REPEATS", "3"))
TIMEOUT = int(os.getenv("VCLI_BENCH_TIMEOUT", "300"))


def validate_fixture() -> None:
    backend = os.getenv("VCLI_BENCH_STORAGE", "inmem")
    token = os.getenv("VAULT_TOKEN", "")
    ca = os.getenv("VAULT_CACERT", "")
    if not (re.fullmatch(r"https://127\.0\.0\.1:[0-9]{2,5}", VAULT)
            and os.getenv("VCLI_TEST_READONLY_TOKEN")
            and os.path.isfile(ca) and token):
        raise SystemExit("Refusing benchmark outside disposable HTTPS Vault")
    if backend == "inmem":
        if token != ROOT_TOKEN:
            raise SystemExit("Unexpected token for the ephemeral dev Vault")
    elif backend in ("raft-1", "raft-3"):
        if token == ROOT_TOKEN:
            raise SystemExit("Raft must use its own freshly initialized token")
        # Verify the actual leader and voters rather than trusting env flags.
        config = api("GET", "sys/storage/raft/configuration", token=token)
        peers = config["data"]["config"]["servers"]
        voters = int(backend[-1])
        if (len(peers) != voters or
                sum(bool(p.get("voter")) for p in peers) != voters or
                sum(bool(p.get("leader")) for p in peers) != 1):
            raise SystemExit("Raft peer/voter topology does not match benchmark profile")
    else:
        raise SystemExit("Unknown VCLI_BENCH_STORAGE")
    if not SIZES or len(set(SIZES)) != len(SIZES) or any(n < 1 or n > 1000 for n in SIZES):
        raise SystemExit("VCLI_BENCH_SIZES must contain distinct numbers from 1 to 1000")
    if REPEATS < 2 or REPEATS > 20:
        raise SystemExit("VCLI_BENCH_REPEATS must be within 2..20")


def run_cli(binary: Path, command: str, expected_count: int,
            profile_env: dict[str, str] | None = None) -> tuple[float, str]:
    with tempfile.TemporaryDirectory(prefix="vcli-recursive-bench-") as home:
        env = os.environ.copy()
        env.update({
            "HOME": home, "TMPDIR": home, "TERM": "dumb",
            "VAULT_ADDR": VAULT, "VAULT_TOKEN": os.environ["VAULT_TOKEN"],
            "VAULT_CACERT": os.environ["VAULT_CACERT"],
            "VAULT_KV_VERSION": "1",
            "VAULT_KV_MOUNTS": "kv2,team/config",
        })
        env.pop("VAULT_SKIP_VERIFY", None)
        if profile_env is not None:
            env.update(profile_env)
        started = time.perf_counter_ns()
        result = subprocess.run(
            [str(binary), "-n"], input=command + "\n", env=env,
            text=True, capture_output=True, timeout=TIMEOUT,
        )
        ms = (time.perf_counter_ns() - started) / 1_000_000
        if result.returncode:
            trace = ""
            if command.startswith("tree "):
                # Reproduce only failed read-only commands with debug tracing.
                # Never rerun writes after a failure or time an instrumented run.
                trace_file = Path(home) / "vcli-trace"
                diagnostic_env = env.copy()
                diagnostic_env.update({"DEBUG": "yes", "VCLI_DEBUGFILE": str(trace_file)})
                subprocess.run(
                    [str(binary), "-n"], input=command + "\n",
                    env=diagnostic_env, text=True, capture_output=True, timeout=TIMEOUT,
                )
                if trace_file.exists():
                    trace = "; ".join(
                        line for line in trace_file.read_text().splitlines()
                        if "request:" in line or "tree:" in line
                    )[-450:]
            secret = env["VAULT_TOKEN"]
            raise AssertionError(
                f"{binary.name}: {command.split()[0]} exited {result.returncode}; "
                f"stdout={result.stdout.replace(secret, '[REDACTED]')[-250:]!r}; "
                f"stderr={result.stderr.replace(secret, '[REDACTED]')[-250:]!r}; "
                f"trace={trace.replace(secret, '[REDACTED]')}"
            )
        if env["VAULT_TOKEN"] in result.stdout + result.stderr:
            raise AssertionError("Credential leaked by CLI output")
        if command.startswith(("tree ", "ls ")) and (
                command.startswith("ls ") and not result.stdout.strip()
                or command.startswith("tree ") and "secret0000" not in result.stdout):
            diagnostic = result.stderr.replace(env["VAULT_TOKEN"], "[REDACTED]")
            if diagnostic:
                print(f"{binary.name}: {command.split()[0]} diagnostic: "
                      f"{diagnostic[-500:]!r}", flush=True)
        if command.startswith("backup "):
            files = list(Path(home).glob("backup_vault*.tgz"))
            if len(files) != 1:
                raise AssertionError("Backup did not create exactly one archive")
            with tarfile.open(files[0], "r:gz") as archive:
                members = [m for m in archive if m.isfile()]
                if len(members) != expected_count:
                    raise AssertionError(f"Backup count: {len(members)} != {expected_count}")
        return ms, result.stdout


def report(label: str, samples: list[float]) -> None:
    ordered = sorted(samples)
    p95 = ordered[math.ceil(len(ordered) * 0.95) - 1]
    print(
        f"{label}: n={len(samples)} median={statistics.median(samples):.1f}ms "
        f"p95={p95:.1f}ms max={max(samples):.1f}ms",
        flush=True,
    )


def run_set(mount: str, size: int, candidate: Path, baseline: Path | None) -> None:
    # Isolate each cardinality: 100 -> 10 must really measure ten, not 100.
    source = f"{mount}/tree-size-{size}"
    for i in range(size):
        key = f"branch{i % 10:02d}/secret{i:04d}"
        api("POST", f"{source}/{key}", {
            "marker": "matched" if i == 0 else "other", "index": i,
        }, token=os.environ["VAULT_TOKEN"])

    for operation in ("tree", "find", "cptree", "backup"):
        samples = {"candidate": []}
        if baseline is not None:
            samples["baseline"] = []
        for rep in range(REPEATS):
            # Alternate A/B order on the same dataset to limit warm-cache
            # and runner drift; destination paths are unique per attempt.
            binaries = [("candidate", candidate)]
            if baseline is not None:
                binaries.append(("baseline", baseline))
                if rep % 2 == 0:
                    binaries.reverse()

            for label, binary in binaries:
                target = f"{mount}/destination-{size}-{label}-{rep}"
                if operation == "tree":
                    cmd = f"tree {source}/"
                elif operation == "find":
                    cmd = f'find {source} {{"marker":"matched","index":0}}'
                elif operation == "cptree":
                    cmd = f"cptree {source} {target}"
                else:
                    cmd = f"backup {source}"

                elapsed, stdout = run_cli(binary, cmd, size)
                if operation == "tree":
                    # A successful exit is not proof that the whole tree was read.
                    found = re.findall(r"secret[0-9]{4}", stdout)
                    if len(found) != size or len(set(found)) != size:
                        _, listing = run_cli(binary, f"ls {source}/", size)
                        direct = api("LIST", f"{source}/",
                                     token=os.environ["VAULT_TOKEN"])
                        safe = lambda text: text.replace(os.environ["VAULT_TOKEN"], "[REDACTED]")
                        raise AssertionError(
                            f"{label}: tree showed {len(found)} unique leaves, expected {size}; "
                            f"tree={safe(stdout)[:250]!r}, ls={safe(listing)[:250]!r}, "
                            f"api_count={len(direct.get('data', {}).get('keys', []))}"
                        )
                if operation == "find" and "secret0000" not in stdout:
                    raise AssertionError("Find output omitted expected secret")
                if operation == "cptree":
                    for index in (0, size - 1):
                        leaf = f"branch{index % 10:02d}/secret{index:04d}"
                        check = api("GET", f"{target}/{leaf}", token=os.environ["VAULT_TOKEN"])
                        if check["data"]["index"] != index:
                            raise AssertionError("Copied secret was not preserved")
                samples[label].append(elapsed)

        for label, durations in samples.items():
            report(f"size={size} {label}/{operation}", durations)



# The wrapper records only fixed operation names and integer durations.
# It forwards stdin/stdout/stderr unchanged and never logs argv or payloads.
PROFILE_WRAPPER = r'''import os
from pathlib import Path
import subprocess
import sys
import time

tool = Path(sys.argv[0]).name
args = sys.argv[1:]
if tool == "curl":
    method = args[args.index("--request") + 1] if "--request" in args else "GET"
    if method == "GET" and args[-1].endswith("/v1/sys/health"):
        label = "health"
    elif method in ("LIST", "GET"):
        label = method
    else:
        label = "other"
else:
    label = "openssl"
start = time.perf_counter_ns()
result = subprocess.run([os.environ["VCLI_PROFILE_" + tool.upper()], *args])
elapsed = time.perf_counter_ns() - start
with open(os.environ["VCLI_PROFILE_LOG"], "a", encoding="ascii") as log:
    log.write(f"{label} {elapsed}\n")
sys.exit(result.returncode if result.returncode >= 0 else 128 - result.returncode)
'''


def profile_environment(directory: Path) -> tuple[dict[str, str], Path]:
    log = directory / "profile.log"
    env = {"PATH": str(directory) + os.pathsep + os.environ["PATH"],
           "VCLI_PROFILE_LOG": str(log)}
    for name in ("curl", "openssl"):
        real = shutil.which(name)
        if not real:
            raise SystemExit(f"Missing profiler dependency: {name}")
        env["VCLI_PROFILE_" + name.upper()] = str(Path(real).resolve())
        wrapper = directory / name
        wrapper.write_text("#!" + sys.executable + "\n" + PROFILE_WRAPPER)
        wrapper.chmod(0o700)
    return env, log


def read_profile(log: Path) -> dict[str, tuple[int, float]]:
    totals = {name: (0, 0) for name in ("health", "LIST", "GET", "openssl", "other")}
    for line in log.read_text(encoding="ascii").splitlines():
        label, duration = line.split()
        ns = int(duration)
        if label not in totals or ns < 0:
            raise AssertionError("Invalid profiler record")
        count, total = totals[label]
        totals[label] = (count + 1, total + ns)
    return {label: (count, ns / 1_000_000) for label, (count, ns) in totals.items()}


def verify_pki_output(stdout: str, source: str, size: int) -> None:
    expected = {f"{source}/branch{i % 10:02d}/secret{i:04d}"
                for i in range(size)}
    rows = re.findall(r"^scan \(([^)]+)\): \d+ days to renew certificate \[OK\]$",
                      stdout, re.MULTILINE)
    if len(rows) != size or {path.lstrip("/") for path in rows} != expected:
        raise AssertionError("PKI scan did not return exactly the expected OK certificates")


def run_pki_set(mount: str, size: int, candidate: Path, baseline: Path | None) -> None:
    source = f"{mount}/pki-size-{size}"
    with tempfile.TemporaryDirectory(prefix="vcli-pki-fixture-") as directory:
        root = Path(directory)
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
             "-days", "90", "-subj", "/CN=benchmark.invalid",
             "-keyout", str(root / "key"), "-out", str(root / "cert")],
            check=True, capture_output=True, timeout=30,
        )
        payload = {"scan_crt": (root / "cert").read_text(),
                   "scan_key": (root / "key").read_text()}
        for i in range(size):
            path = f"{source}/branch{i % 10:02d}/secret{i:04d}"
            api("POST", path, payload, token=os.environ["VAULT_TOKEN"])
            # Verify the fixture independently of the CLI being benchmarked.
            if api("GET", path, token=os.environ["VAULT_TOKEN"])["data"] != payload:
                raise AssertionError("PKI fixture readback mismatch")
        command = f"getallcertexpiration {source}"
        samples = {"candidate": []}
        if baseline is not None:
            samples["baseline"] = []
        for rep in range(REPEATS):
            binaries = [("candidate", candidate)]
            if baseline is not None:
                binaries.append(("baseline", baseline))
                if rep % 2 == 0:
                    binaries.reverse()
            for label, binary in binaries:
                elapsed, stdout = run_cli(binary, command, size)
                verify_pki_output(stdout, source, size)
                samples[label].append(elapsed)
        for label, durations in samples.items():
            report(f"size={size} {label}/getallcertexpiration", durations)
        # One separate instrumented run per binary: do not mix these timings
        # with the uninstrumented A/B latency distribution.
        for label, binary in [("candidate", candidate), ("baseline", baseline)]:
            if binary is None:
                continue
            with tempfile.TemporaryDirectory(prefix="vcli-pki-profile-") as temp:
                env, log = profile_environment(Path(temp))
                elapsed, stdout = run_cli(binary, command, size, profile_env=env)
                verify_pki_output(stdout, source, size)
                totals = read_profile(log)
                if (totals["LIST"][0] < 1 or totals["GET"][0] < size
                        or totals["openssl"][0] < size or totals["other"][0]):
                    raise AssertionError("Incomplete or unexpected PKI profile")
                print(f"size={size} {label}/profile wall={elapsed:.1f}ms", flush=True)
                for operation, (count, ms) in totals.items():
                    print(f"  {operation}: count={count} child_wall={ms:.1f}ms", flush=True)


def main() -> None:
    validate_fixture()
    mode = os.getenv("VCLI_BENCH_MODE", "recursive")
    if mode not in ("recursive", "pki"):
        raise SystemExit("VCLI_BENCH_MODE must be recursive or pki")
    candidate = Path(os.getenv("VCLI_BENCH_CANDIDATE", str(VCLI))).resolve()
    baseline_arg = os.getenv("VCLI_BENCH_BASELINE")
    baseline = Path(baseline_arg).resolve() if baseline_arg else None
    if not candidate.is_file() or (baseline is not None and not baseline.is_file()):
        raise SystemExit("Benchmark CLI executable not found")
    backend = os.getenv("VCLI_BENCH_STORAGE", "inmem")
    if backend.startswith("raft-"):
        # The Raft runner owns a known KV1 mount. Avoid conflating dynamic
        # mount discovery with recursion/storage measurements.
        mount = f"kv1/benchmark-{uuid4().hex[:12]}"
        created_mount = False
    else:
        mount = f"vcli-benchmark-{uuid4().hex[:12]}"
        created_mount = True
        api("POST", f"sys/mounts/{mount}", {
            "type": "kv", "options": {"version": "1"},
            "description": "throwaway recursive benchmark",
        }, token=os.environ["VAULT_TOKEN"])
    try:
        for size in SIZES:
            print(f"Recursive benchmark ({size} secrets, {REPEATS} samples)", flush=True)
            if mode == "pki":
                run_pki_set(mount, size, candidate, baseline)
            else:
                run_set(mount, size, candidate, baseline)
    finally:
        if created_mount:
            api("DELETE", f"sys/mounts/{mount}", token=os.environ["VAULT_TOKEN"])
        # Raft is fully ephemeral and the runner deletes the cluster and disk.


if __name__ == "__main__":
    main()
