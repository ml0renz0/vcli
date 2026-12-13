"""Linux PTY smoke tests for VCLI's legacy interactive key-reader.

Not a replacement for the planned full keyboard regression matrix.
"""
from __future__ import annotations

import os
import sys
import fcntl
import termios
import tty
from pathlib import Path
import pty
import signal
import select
import subprocess
import tempfile
import time
import unittest

VCLI = Path(__file__).resolve().parents[2] / "vcli"


def _vcli_tty_preexec():
    """Attach the child session to its PTY, as a real interactive terminal.

    Darwin requires TIOCSCTTY for the newly created session; merely passing
    the slave as stdio and calling setsid is insufficient. Without this,
    Bash read -s/-N may fail tcsetattr and leak control keys as text.
    """
    if sys.platform == "darwin":
        fcntl.ioctl(0, termios.TIOCSCTTY, 0)



def _vcli_prepare_pty(slave):
    """Deliver control bytes to Bash's own key reader, not Darwin's line editor.

    In canonical mode macOS intercepts Ctrl+D as an EOF rather than sending
    0x04. The CLI's read -N1 must receive that byte, as on Linux. Preserve
    the existing controlling-terminal setup and all behavioral assertions.
    """
    if sys.platform == "darwin":
        tty.setraw(slave, when=termios.TCSANOW)


def read_until(fd, marker: bytes, timeout=8) -> bytes:
    data = bytearray()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        readable, _, _ = select.select([fd], [], [], min(0.2, deadline-time.monotonic()))
        if not readable:
            continue
        try:
            chunk = os.read(fd, 8192)
        except OSError:
            break
        if not chunk:
            break
        data.extend(chunk)
        if marker in data:
            return bytes(data)
    raise AssertionError(f"Expected {marker!r} in PTY output: {bytes(data)[-1500:]!r}")


def wait_pty_exit(fd, child, timeout=8):
    """Consume pending PTY output while waiting for the CLI to exit.

    On Darwin the PTY output buffer can fill after an early output marker,
    blocking vcli's writer before it gets back to read Ctrl+D. This still
    requires a clean exit with status 0; it does not weaken the assertion.
    """
    deadline = time.monotonic() + timeout
    output = bytearray()
    while child.poll() is None and time.monotonic() < deadline:
        remaining = deadline - time.monotonic()
        readable, _, _ = select.select([fd], [], [], min(0.15, remaining))
        if readable:
            try:
                chunk = os.read(fd, 8192)
            except OSError:
                break
            if not chunk:
                break
            output.extend(chunk)
    if child.poll() is None:
        raise AssertionError(
            f"vcli did not exit after Ctrl+D; PTY tail={bytes(output)[-1000:]!r}"
        )
    return child.wait(timeout=1)


class InteractiveShellTests(unittest.TestCase):
    def test_interactive_help_and_ctrl_d(self):
        with tempfile.TemporaryDirectory(prefix="vcli-ci-repl-") as home:
            env = os.environ.copy()
            env.update({
                "HOME": home,
                "TERM": "xterm",
                "TMPDIR": home,
                "VAULT_ADDR": os.environ["VAULT_ADDR"],
                "VAULT_CACERT": os.environ["VAULT_CACERT"],
                "VAULT_TOKEN": os.environ.get("VCLI_TEST_READONLY_TOKEN", ""),
            })
            master, slave = pty.openpty()
            _vcli_prepare_pty(slave)
            child = subprocess.Popen([str(VCLI)], stdin=slave, stdout=slave,
                                     stderr=slave, env=env, start_new_session=True,
                                     preexec_fn=_vcli_tty_preexec)
            os.close(slave)
            try:
                read_until(master, b" >", timeout=10)
                for key in b"help\n":
                    os.write(master, bytes([key]))
                    time.sleep(0.015)
                self.expect_help(master)
                # Wait for the REPL to finish rendering help before Ctrl+D.
                time.sleep(0.5)
                os.write(master, b"\x04")  # Ctrl+D
                self.assertEqual(wait_pty_exit(master, child, timeout=8), 0)
            finally:
                if child.poll() is None:
                    child.kill()
                    child.wait(timeout=5)
                os.close(master)


    def session(self, history: str | None = None, files: dict[str, str] | None = None,
                term: str | None = "xterm", extra_env: dict[str, str] | None = None):
        """Return PTY process with its own HOME and real Vault TLS credentials."""
        home = tempfile.TemporaryDirectory(prefix="vcli-repl-matrix-")
        env = os.environ.copy()
        env.update({
            "HOME": home.name, "TMPDIR": home.name,
            "VAULT_ADDR": os.environ["VAULT_ADDR"],
            "VAULT_CACERT": os.environ["VAULT_CACERT"],
            "VAULT_TOKEN": os.environ.get("VCLI_TEST_READONLY_TOKEN", ""),
        })
        if term is None:
            env.pop("TERM", None)
        else:
            env["TERM"] = term
        if extra_env:
            env.update(extra_env)
        if history is not None:
            (Path(home.name) / ".vclistory").write_text(history, encoding="utf-8")
        for name, content in (files or {}).items():
            (Path(home.name) / name).write_text(content, encoding="utf-8")
        master, slave = pty.openpty()
        _vcli_prepare_pty(slave)
        child = subprocess.Popen([str(VCLI)], stdin=slave, stdout=slave,
                                 stderr=slave, env=env, cwd=home.name,
                                 start_new_session=True,
                                     preexec_fn=_vcli_tty_preexec)
        os.close(slave)
        read_until(master, b" >", timeout=12)
        return home, master, child

    def send(self, fd, data, pace=0.012):
        for b in data:
            os.write(fd, bytes([b]))
            if pace:
                time.sleep(pace)

    def end(self, home, fd, child):
        """Reap a dedicated PTY session even if its group signal races.

        Kill the private process group, then signal the direct child as a
        fallback. Closing the master also releases blocked terminal I/O.
        """
        try:
            if child.poll() is None:
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                if child.poll() is None:
                    child.kill()
        finally:
            os.close(fd)
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=5)
            finally:
                home.cleanup()

    def expect_help(self, fd, timeout=8):
        """Require a successful 'help', not the unknown-command error header."""
        out = read_until(fd, b"Available commands:", timeout=timeout)
        self.assertIn(
            b"Available commands:", out.splitlines(),
            f"REPL did not execute help successfully: {out[-900:]!r}",
        )
        return out

    def test_02_tab_completes_unique_command(self):
        home, fd, child = self.session()
        try:
            self.send(fd, b"hel\t\n")
            result = self.expect_help(fd, timeout=8)
            self.assertIn(b"Available commands:", result)
            self.assertIsNone(child.poll())
        finally:
            self.end(home, fd, child)

    def test_03_up_arrow_replays_history_command(self):
        home, fd, child = self.session()
        try:
            self.send(fd, b"help\n")
            self.expect_help(fd, timeout=8)
            time.sleep(0.35)
            self.send(fd, b"\x1b[A\n", pace=0.04)
            again = self.expect_help(fd, timeout=8)
            self.assertIn(b"Available commands:", again)
        finally:
            self.end(home, fd, child)

    def test_04_cursor_home_right_and_insert(self):
        home, fd, child = self.session()
        try:
            # "hlp" + Home + Right + "e" -> "help"
            self.send(fd, b"hlp\x1b[H\x1b[Ce\n", pace=0.045)
            out = self.expect_help(fd, timeout=8)
            self.assertIn(b"Available commands:", out)
        finally:
            self.end(home, fd, child)

    def test_05_ctrl_c_discards_partial_input_and_keeps_session(self):
        home, fd, child = self.session()
        try:
            self.send(fd, b"not-a-valid-command!")
            # The editor inserts a character at a time and emits cursor
            # controls between them; a contiguous echoed command is not valid.
            # The unique final '!' proves the full input has been consumed.
            read_until(fd, b"!", timeout=8)
            # The echo precedes the editor's final bookkeeping. On macOS,
            # signaling only the Bash PID at this point can race a foreground
            # tput subprocess rather than emulate a terminal Ctrl+C.
            # Let the editor finish this key, then signal its PTY process
            # group as a real terminal would (not merely the Bash PID).
            time.sleep(0.15)
            self.assertIsNone(child.poll(), "REPL exited before Ctrl+C")
            os.killpg(child.pid, signal.SIGINT)
            read_until(fd, b" >", timeout=8)
            self.assertIsNone(child.poll(), "Ctrl+C must not terminate the session")
            self.send(fd, b"help\n")
            out = self.expect_help(fd, timeout=8)
            self.assertIn(b"Available commands:", out)
        finally:
            self.end(home, fd, child)

    def test_06_ctrl_r_no_match_does_not_kill_repl(self):
        home, fd, child = self.session()
        try:
            self.send(fd, b"zzzz-no-match\x12\x12", pace=0.03)
            time.sleep(0.25)
            self.assertIsNone(child.poll(), "Empty reverse-search must not terminate REPL")
            self.send(fd, b"\x15help\n")
            out = self.expect_help(fd, timeout=8)
            self.assertIn(b"Available commands:", out)
        finally:
            self.end(home, fd, child)

    def test_07_down_restores_unsent_draft_without_persisting_it(self):
        home, fd, child = self.session(history="help\n")
        try:
            self.send(fd, b"his\x1b[A\x1b[Btory\n", pace=0.04)
            out = read_until(fd, b"#1: help", timeout=8)
            self.assertIn(b"#1: help", out)
            self.assertIsNone(child.poll())
            self.send(fd, b"\x04")
            self.assertEqual(wait_pty_exit(fd, child, timeout=8), 0)
            self.assertNotIn("his\n", (Path(home.name) / ".vclistory").read_text())
        finally:
            self.end(home, fd, child)

    def test_08_literal_tilde_is_inserted_not_forward_delete(self):
        home, fd, child = self.session()
        try:
            # "help" + Left + "~" + Backspace -> "help", not "he"
            self.send(fd, b"help\x1b[D~\x7f\n", pace=0.04)
            out = self.expect_help(fd, timeout=8)
            self.assertIn(b"Available commands:", out)
        finally:
            self.end(home, fd, child)

    def test_09_csi_delete_removes_character_at_cursor(self):
        home, fd, child = self.session()
        try:
            # "helxp" + Home + Right*3 + Delete -> "help"
            self.send(fd, b"helxp\x1b[H\x1b[C\x1b[C\x1b[C\x1b[3~\n",
                      pace=0.04)
            out = self.expect_help(fd, timeout=8)
            self.assertIn(b"Available commands:", out)
        finally:
            self.end(home, fd, child)

    def test_10_command_name_colliding_with_file_does_not_load_it_as_history(self):
        home, fd, child = self.session(files={"help": "untrusted-line\n"})
        try:
            self.send(fd, b"help\n")
            self.expect_help(fd, timeout=8)
            self.send(fd, b"history\n")
            output = read_until(fd, b"#1: help", timeout=8)
            self.assertIn(b"#1: help", output)
            self.assertNotIn(b"untrusted-line", output)
        finally:
            self.end(home, fd, child)

    def test_11_repeated_help_deduplicates_persistent_history(self):
        home, fd, child = self.session()
        try:
            for _ in range(2):
                self.send(fd, b"help\n")
                self.expect_help(fd, timeout=8)
                # The help header precedes several screens of text. Do not
                # send Ctrl+D until the REPL has printed its next prompt.
                read_until(fd, b" >", timeout=8)
            # The prompt is printed just before Bash enters its one-byte read.
            # On a canonical PTY, an early Ctrl+D can be consumed as EOF.
            time.sleep(0.35)
            self.send(fd, b"\x04")
            self.assertEqual(wait_pty_exit(fd, child, timeout=8), 0)
            saved = (Path(home.name) / ".vclistory").read_text(encoding="utf-8")
            self.assertEqual(saved.splitlines().count("help"), 1, saved)
        finally:
            self.end(home, fd, child)

    def test_12_ctrl_r_matches_literal_brackets_and_cycles_through_history(self):
        home, fd, child = self.session(history="help [one]\nhelp [two]\n")
        try:
            self.send(fd, b"help [\x12", pace=0.04)
            first = read_until(fd, b"help [two]", timeout=8)
            self.assertIn(b"help [two]", first)
            self.send(fd, b"\x12")
            second = read_until(fd, b"help [one]", timeout=8)
            self.assertIn(b"help [one]", second)
            self.assertIsNone(child.poll())
        finally:
            self.end(home, fd, child)

    def test_13_history_symlink_does_not_overwrite_target(self):
        with tempfile.TemporaryDirectory(prefix="vcli-history-target-") as outside:
            protected = Path(outside) / "important.txt"
            protected.write_text("do-not-touch\n", encoding="utf-8")
            home, fd, child = self.session()
            try:
                history = Path(home.name) / ".vclistory"
                history.symlink_to(protected)
                self.send(fd, b"help\n", pace=0.03)
                self.expect_help(fd, timeout=8)
                # Help renders multiple lines; give the REPL time to read Ctrl+D.
                time.sleep(0.5)
                self.send(fd, b"\x04")
                self.assertEqual(wait_pty_exit(fd, child, timeout=8), 0)
                self.assertEqual(protected.read_text(), "do-not-touch\n")
                self.assertTrue(history.is_symlink())
            finally:
                self.end(home, fd, child)

    def test_14_history_rewrite_is_atomic_and_private(self):
        home, fd, child = self.session(history="help\n")
        try:
            self.send(fd, b"history\n", pace=0.03)
            read_until(fd, b"#1: help", timeout=8)
            self.send(fd, b"\x04")
            self.assertEqual(wait_pty_exit(fd, child, timeout=8), 0)
            history_file = Path(home.name) / ".vclistory"
            self.assertEqual(history_file.stat().st_mode & 0o777, 0o600)
            self.assertEqual(history_file.read_text().splitlines(), ["help", "history"])
            self.assertFalse(list(Path(home.name).glob(".vclistory.*")))
        finally:
            self.end(home, fd, child)

    def test_15_single_write_paste_is_not_truncated(self):
        home, fd, child = self.session()
        try:
            self.send(fd, b"help\n", pace=0)
            out = self.expect_help(fd, timeout=8)
            self.assertIn(b"Available commands:", out)
            self.assertIsNone(child.poll())
            self.send(fd, b"history\n", pace=0)
            out = read_until(fd, b"#1: help", timeout=8)
            self.assertIn(b"#1: help", out)
        finally:
            self.end(home, fd, child)

    def test_16_escape_before_normal_key_preserves_typed_character(self):
        home, fd, child = self.session()
        try:
            self.send(fd, b"\x1bhelp\n", pace=0)
            out = self.expect_help(fd, timeout=8)
            self.assertIn(b"Available commands:", out)
            self.assertIsNone(child.poll())
        finally:
            self.end(home, fd, child)

    def test_17_incomplete_csi_times_out_without_breaking_next_command(self):
        home, fd, child = self.session()
        try:
            self.send(fd, b"\x1b[", pace=0)
            time.sleep(0.35)
            self.assertIsNone(child.poll())
            self.send(fd, b"help\n", pace=0)
            out = self.expect_help(fd, timeout=8)
            self.assertIn(b"Available commands:", out)
        finally:
            self.end(home, fd, child)

    def test_18_modified_cursor_sequence_does_not_pollute_input(self):
        home, fd, child = self.session()
        try:
            # Ctrl+Left commonly emits CSI 1;5D. It must not type ";5D".
            self.send(fd, b"help\x1b[1;5D\n", pace=0.03)
            out = self.expect_help(fd, timeout=8)
            self.assertIn(b"Available commands:", out)
            self.assertIsNone(child.poll())
        finally:
            self.end(home, fd, child)

    def test_19_bracketed_paste_markers_do_not_pollute_command(self):
        home, fd, child = self.session()
        try:
            # A single-line bracketed paste sends CSI 200~ and CSI 201~.
            self.send(fd, b"\x1b[200~help\x1b[201~\n", pace=0.03)
            out = self.expect_help(fd, timeout=8)
            self.assertIn(b"Available commands:", out)
            self.assertIsNone(child.poll())
        finally:
            self.end(home, fd, child)

    def test_20_page_up_csi_is_not_interpreted_as_literal_tilde(self):
        home, fd, child = self.session()
        try:
            self.send(fd, b"help\x1b[5~\n", pace=0.03)
            out = self.expect_help(fd, timeout=8)
            self.assertIn(b"Available commands:", out)
            self.assertIsNone(child.poll())
        finally:
            self.end(home, fd, child)

    def test_21_unknown_command_is_not_confused_with_successful_help(self):
        home, fd, child = self.session()
        try:
            self.send(fd, b"definitely-no-such-command\n", pace=0.02)
            out = read_until(fd, b"Available commands:", timeout=8)
            self.assertNotIn(b"Available commands:", out.splitlines(),
                             "Unknown command must not satisfy help contract")
            self.assertIn(b"vcli command. Available commands:", out)
        finally:
            self.end(home, fd, child)

    def test_22_ctrl_d_on_nonempty_buffer_does_not_exit(self):
        home, fd, child = self.session()
        try:
            self.send(fd, b"help\x04\n", pace=0.03)
            self.expect_help(fd, timeout=8)
            self.assertIsNone(child.poll())
        finally:
            self.end(home, fd, child)

    def test_23_ctrl_d_deletes_character_under_cursor(self):
        home, fd, child = self.session()
        try:
            # "helxp" + Home + Right*3 + Ctrl+D -> "help".
            self.send(fd, b"helxp\x1b[H\x1b[C\x1b[C\x1b[C\x04\n", pace=0.04)
            self.expect_help(fd, timeout=8)
            self.assertIsNone(child.poll())
        finally:
            self.end(home, fd, child)


    def test_24_ss3_home_right_insert(self):
        home, fd, child = self.session()
        try:
            # Application cursor mode: "hlp" + SS3 Home + Right + "e" -> "help".
            self.send(fd, b"hlp\x1bOH\x1bOCe\n", pace=0.035)
            self.expect_help(fd)
            self.assertIsNone(child.poll())
        finally:
            self.end(home, fd, child)

    def test_25_ss3_home_end_append(self):
        home, fd, child = self.session()
        try:
            # Moving Home and then End must leave insertion at the end.
            self.send(fd, b"hel\x1bOH\x1bOFp\n", pace=0.035)
            self.expect_help(fd)
            self.assertIsNone(child.poll())
        finally:
            self.end(home, fd, child)

    def test_26_ss3_left_edits_in_middle(self):
        home, fd, child = self.session()
        try:
            # "hep" + SS3 Left + "l" inserts before p -> "help".
            self.send(fd, b"hep\x1bODl\n", pace=0.035)
            self.expect_help(fd)
            self.assertIsNone(child.poll())
        finally:
            self.end(home, fd, child)

    def test_27_ss3_function_key_does_not_pollute_command(self):
        home, fd, child = self.session()
        try:
            # Application-mode F1 is ESC O P, not literal "OP".
            self.send(fd, b"help\x1bOP\n", pace=0.035)
            self.expect_help(fd)
            self.assertIsNone(child.poll())
        finally:
            self.end(home, fd, child)

    def test_28_ss3_history_navigation_restores_draft(self):
        home, fd, child = self.session(history="help\n")
        try:
            self.send(fd, b"his\x1bOA\x1bOBtory\n", pace=0.04)
            out = read_until(fd, b"#1: help", timeout=8)
            self.assertIn(b"#1: help", out)
            self.assertIsNone(child.poll())
        finally:
            self.end(home, fd, child)

    def test_29_partial_ss3_times_out_without_sticking(self):
        home, fd, child = self.session()
        try:
            self.send(fd, b"\x1bO", pace=0)
            time.sleep(0.35)
            self.assertIsNone(child.poll())
            self.send(fd, b"help\n", pace=0)
            self.expect_help(fd)
        finally:
            self.end(home, fd, child)


    def test_30_ctrl_u_discards_history_navigation_state(self):
        home, fd, child = self.session(history="help\nhistory\n")
        try:
            # Two Up keys -> older entry; Ctrl+U must reset history_index.
            # Otherwise Down restores "history" and prefixes "help" to it.
            self.send(fd, b"\x1b[A\x1b[A\x15\x1b[Bhelp\n", pace=0.04)
            self.expect_help(fd)
            self.assertIsNone(child.poll())
        finally:
            self.end(home, fd, child)

    def test_31_ctrl_u_restarts_reverse_history_search(self):
        home, fd, child = self.session(history="help [one]\nhelp [two]\n")
        try:
            self.send(fd, b"help [\x12", pace=0.035)
            read_until(fd, b"help [two]", timeout=8)
            self.send(fd, b"\x15help [\x12", pace=0.035)
            # A fresh search selects the newest entry again, not the next hit.
            out = read_until(fd, b"help [two]", timeout=8)
            self.assertIn(b"help [two]", out)
            self.assertIsNone(child.poll())
        finally:
            self.end(home, fd, child)

    def test_32_ctrl_c_restarts_reverse_history_search(self):
        home, fd, child = self.session(history="help [one]\nhelp [two]\n")
        try:
            self.send(fd, b"help [\x12", pace=0.035)
            read_until(fd, b"help [two]", timeout=8)
            os.kill(child.pid, signal.SIGINT)
            time.sleep(0.25)
            self.assertIsNone(child.poll())
            self.send(fd, b"help [\x12", pace=0.035)
            out = read_until(fd, b"help [two]", timeout=8)
            self.assertIn(b"help [two]", out)
        finally:
            self.end(home, fd, child)


    def test_33_multiline_bracketed_paste_does_not_execute_any_command(self):
        home, fd, child = self.session()
        try:
            # The paste contains a would-be Enter after "help". Neither command
            # may execute automatically while the terminal is still pasting.
            self.send(fd, b"\x1b[200~help\nhistory\x1b[201~", pace=0.02)
            out = read_until(fd, b"bracketed paste discarded", timeout=8)
            self.assertNotIn(b"Available commands:", out)
            self.assertIsNone(child.poll())
            self.send(fd, b"help\n", pace=0.035)
            self.expect_help(fd)
        finally:
            self.end(home, fd, child)

    def test_34_ctrl_d_inside_bracketed_paste_cannot_exit_session(self):
        home, fd, child = self.session()
        try:
            self.send(fd, b"\x1b[200~\x04\x1b[201~", pace=0.035)
            out = read_until(fd, b"bracketed paste discarded", timeout=8)
            self.assertIn(b"bracketed paste discarded", out)
            self.assertIsNone(child.poll())
            self.send(fd, b"help\n", pace=0.035)
            self.expect_help(fd)
        finally:
            self.end(home, fd, child)


    def test_35_sigint_during_bracketed_paste_does_not_expose_commands(self):
        home, fd, child = self.session()
        try:
            self.send(fd, b"\x1b[200~help", pace=0.025)
            os.kill(child.pid, signal.SIGINT)
            time.sleep(0.2)
            self.assertIsNone(child.poll())
            # These bytes are still part of the paste: neither the newline
            # nor the remaining "history" may execute before CSI 201~.
            self.send(fd, b"help\nhistory\x1b[201~", pace=0.025)
            out = read_until(fd, b"bracketed paste discarded", timeout=8)
            self.assertNotIn(b"Available commands:", out)
            self.assertIsNone(child.poll())
            self.send(fd, b"help\n", pace=0.03)
            self.expect_help(fd)
        finally:
            self.end(home, fd, child)


    def _exercise_degraded_terminal(self, term):
        with tempfile.TemporaryDirectory(prefix="vcli-terminfo-hook-") as hook_dir:
            sentinel = Path(hook_dir) / "tput-called"
            shim = Path(hook_dir) / "tput"
            shim.write_text(
                "#!/bin/sh\nprintf called >> \"$VCLI_TPUT_SENTINEL\"\nexit 89\n",
                encoding="utf-8",
            )
            shim.chmod(0o755)
            env = {
                "PATH": hook_dir + os.pathsep + os.environ["PATH"],
                "VCLI_TPUT_SENTINEL": str(sentinel),
            }
            home, fd, child = self.session(term=term, extra_env=env)
            try:
                self.send(fd, b"help\n", pace=0.03)
                self.expect_help(fd)
                self.assertFalse(sentinel.exists(),
                                 "Basic input must not depend on tput")
                self.assertIsNone(child.poll())
            finally:
                self.end(home, fd, child)

    def test_36_dumb_term_basic_input_does_not_call_tput(self):
        self._exercise_degraded_terminal("dumb")

    def test_37_missing_term_basic_input_does_not_call_tput(self):
        self._exercise_degraded_terminal(None)

    def test_38_unknown_terminfo_entry_still_accepts_basic_input(self):
        home, fd, child = self.session(term="vcli-nonexistent-terminal")
        try:
            self.send(fd, b"help\n", pace=0.03)
            out = self.expect_help(fd)
            self.assertNotIn(b"tput:", out)
            self.assertIsNone(child.poll())
        finally:
            self.end(home, fd, child)

    def test_39_ctrl_word_navigation_then_ctrl_w_deletes_only_last_word(self):
        home, fd, child = self.session()
        try:
            # Ctrl+Left, Ctrl+Right, Ctrl+W must restore a valid help command.
            self.send(fd, b"help garbage\x1b[1;5D\x1b[1;5C\x17\n", pace=0.03)
            self.expect_help(fd, timeout=8)
            self.assertIsNone(child.poll())
        finally:
            self.end(home, fd, child)

    def test_40_alt_backspace_removes_word_without_exiting(self):
        home, fd, child = self.session()
        try:
            self.send(fd, b"help garbage\x1b\x7f\n", pace=0.03)
            self.expect_help(fd, timeout=8)
            self.assertIsNone(child.poll())
        finally:
            self.end(home, fd, child)


    def test_41_tab_path_completion_uses_one_separator(self):
        """ACC-03: type TAB on a PTY against Vault LIST, then execute it."""
        from uuid import uuid4
        from .test_vault import api
        prefix = "vcli-tab-" + uuid4().hex[:12]
        api("POST", "kv1/" + prefix + "/cubbyhole/leaf", {"fixture": True})
        home, fd, child = self.session()
        try:
            self.send(fd, ("ls kv1/" + prefix + "/cub").encode() + b"\t",
                      pace=0.025)
            completed = ("ls kv1/" + prefix + "/cubbyhole/").encode()
            out = read_until(fd, completed, timeout=10)
            self.assertIn(completed, out, "TAB did not complete the Vault directory")
            self.assertNotIn(b"ls  ", out, "TAB inserted an extra separator")
            self.send(fd, b"\n", pace=0.03)
            result = read_until(fd, b"leaf", timeout=10)
            self.assertIn(b"leaf", result, "Completed LIST did not execute")
            self.assertIsNone(child.poll())
        finally:
            self.end(home, fd, child)

    def test_42_help_completes_command_name_on_pty(self):
        """ACC-04: the completed help topic must actually render its help."""
        home, fd, child = self.session()
        try:
            self.send(fd, b"help tr\t\n", pace=0.035)
            out = read_until(fd, b"prints vault's secrets tree", timeout=10)
            self.assertIn(b"tree path/to/secret", out)
            self.assertNotIn(b"unkown 'tr'", out)
            self.assertIsNone(child.poll())
        finally:
            self.end(home, fd, child)

    def test_43_history_bang_dollar_expands_preceding_vault_command(self):
        """ACC-05: real PTY + Vault LIST, and exact expanded history line."""
        from uuid import uuid4
        from .test_vault import api
        prefix = "vcli-lastarg-" + uuid4().hex[:12]
        api("POST", "kv1/" + prefix + "/branch/leaf", {"fixture": True})
        home, fd, child = self.session()
        try:
            path = "kv1/" + prefix + "/branch"
            self.send(fd, ("ls " + path + "\n").encode(), pace=0.025)
            self.assertIn(b"leaf", read_until(fd, b"leaf", timeout=10))
            time.sleep(0.15)
            self.send(fd, b"tree !$\n", pace=0.035)
            tree = read_until(fd, b"leaf", timeout=10)
            self.assertIn(b"leaf", tree)
            time.sleep(0.15)
            self.send(fd, b"history\n", pace=0.035)
            recorded = read_until(fd, ("#2: tree " + path).encode(), timeout=10)
            self.assertIn(("#2: tree " + path).encode(), recorded)
            self.assertNotIn(b"#2: tree !$", recorded)
            self.assertIsNone(child.poll())
        finally:
            self.end(home, fd, child)

    def test_44_verbose_exposes_method_status_only_after_toggle(self):
        """ACC-07: observe real TLS requests, never tokens or secret values."""
        from uuid import uuid4
        from .test_vault import api
        prefix = "vcli-verbose-" + uuid4().hex[:12]
        api("POST", "kv1/" + prefix + "/leaf", {"canary": "private-canary"})
        home, fd, child = self.session()
        try:
            self.send(fd, b"verbose\n", pace=0.03)
            read_until(fd, b"verbose mode ON", timeout=8)
            self.send(fd, ("ls kv1/" + prefix + "\n").encode(), pace=0.025)
            result = read_until(fd, b"vcli: HTTP LIST -> 200", timeout=10)
            self.assertNotIn(b"private-canary", result)
            self.assertNotIn(os.environ["VCLI_TEST_READONLY_TOKEN"].encode(), result)
            self.send(fd, b"verbose\n", pace=0.03)
            read_until(fd, b"verbose mode OFF", timeout=8)
            self.assertIsNone(child.poll())
        finally:
            self.end(home, fd, child)

    def test_45_explicit_api_path_read_and_list_in_real_pty(self):
        """The option works through the actual interactive Bash parser."""
        from uuid import uuid4
        from .test_vault import api
        prefix = "vcli-api-pty-" + uuid4().hex[:12]
        marker = "pty-raw-api-marker"
        api("POST", f"kv2/data/data/{prefix}/item", {"data": {"marker": marker}})
        home, fd, child = self.session(extra_env={
            "VAULT_KV_VERSION": "2", "VAULT_KV_MOUNTS": "kv2,team/config"
        })
        try:
            self.send(fd, (f"cat --api-path kv2/data/data/{prefix}/item\n").encode(),
                      pace=0.025)
            result = read_until(fd, marker.encode(), timeout=12)
            self.assertIn(marker.encode(), result)
            time.sleep(0.2)
            self.send(fd, (f"ls --api-path kv2/metadata/data/{prefix}\n").encode(),
                      pace=0.025)
            listing = read_until(fd, b"item", timeout=12)
            self.assertIn(b"item", listing)
            self.assertIsNone(child.poll())
        finally:
            self.end(home, fd, child)

    def test_46_version_history_read_uses_interactive_parser(self):
        """Read an older version over PTY with the same logical KV2 path."""
        from uuid import uuid4
        from .test_vault import api
        prefix = "vcli-version-pty-" + uuid4().hex[:12]
        path = f"kv2/data/{prefix}/item"
        api("POST", f"kv2/data/data/{prefix}/item", {"data": {"fixture": "old-pty-snapshot"}})
        api("POST", f"kv2/data/data/{prefix}/item", {"data": {"fixture": "new-pty-snapshot"}})
        home, fd, child = self.session(extra_env={
            "VAULT_KV_VERSION": "2", "VAULT_KV_MOUNTS": "kv2,team/config"
        })
        try:
            self.send(fd, (f"cat --version 1 {path}\n").encode(), pace=0.025)
            result = read_until(fd, b"old-pty-snapshot", timeout=12)
            self.assertIn(b"old-pty-snapshot", result)
            self.assertNotIn(b"new-pty-snapshot", result)
            self.assertIsNone(child.poll())
        finally:
            self.end(home, fd, child)

    def test_47_destroy_four_argument_command_in_real_pty(self):
        """Interactive IFS= must not collapse --versions N --yes PATH into one token."""
        from uuid import uuid4
        from .test_vault import api, ROOT_TOKEN
        name = "vcli-destroy-pty-" + uuid4().hex[:12]
        path = f"kv2/data/{name}/item"
        for generation in (1, 2):
            api("POST", f"kv2/data/data/{name}/item",
                {"data": {"generation": generation}})
        before = api("GET", f"kv2/metadata/data/{name}/item")["data"]
        self.assertEqual(before["current_version"], 2)
        home, fd, child = self.session(extra_env={
            "VAULT_TOKEN": ROOT_TOKEN,
            "VAULT_KV_VERSION": "2",
            "VAULT_KV_MOUNTS": "kv2,team/config",
        })
        try:
            self.send(fd, (f"destroy --versions 1 --yes {path}\n").encode(),
                      pace=0.015)
            rendered = read_until(fd, b"Permanently destroyed KV v2 version(s) 1",
                                  timeout=15)
            self.assertIn(path.encode(), rendered)
            self.assertNotIn(b"Usage: destroy", rendered)
            after = api("GET", f"kv2/metadata/data/{name}/item")["data"]
            self.assertEqual(after["current_version"], 2)
            self.assertTrue(after["versions"]["1"]["destroyed"])
            self.assertFalse(after["versions"]["2"]["destroyed"])
            self.assertEqual(api("GET", f"kv2/data/data/{name}/item?version=2")
                             ["data"]["data"], {"generation": 2})
            self.assertIsNone(child.poll())
        finally:
            self.end(home, fd, child)


    def test_48_acc09_certificate_scan_notice_with_real_vault_and_timing(self):
        """ACC-09: real TLS requests, real X509, PTY and a deliberately slow LIST.

        A PATH wrapper delays only one request, then execs the actual curl.
        It neither fabricates Vault responses nor changes the Bash CLI.
        """
        import shutil
        from uuid import uuid4
        from .test_vault import api, ROOT_TOKEN
        prefix = "vcli-acc09-" + uuid4().hex[:12]
        with tempfile.TemporaryDirectory(prefix="vcli-acc09-fixtures-") as root:
            base = Path(root)
            subprocess.run(
                ["openssl", "req", "-x509", "-newkey", "rsa:2048",
                 "-nodes", "-days", "2", "-sha256",
                 "-subj", "/CN=acc09.example.test",
                 "-keyout", str(base / "test.key"),
                 "-out", str(base / "test.crt")],
                check=True, capture_output=True, timeout=25,
            )
            payload = {"scan_crt": (base / "test.crt").read_text(),
                       "scan_key": (base / "test.key").read_text()}
            for leaf in ("fast", "slow"):
                api("POST", f"kv1/{prefix}-{leaf}/service", payload)
                self.assertEqual(api("LIST", f"kv1/{prefix}-{leaf}/")["data"]["keys"],
                                 ["service"])
            original_curl = shutil.which("curl")
            self.assertIsNotNone(original_curl)
            wrapper = base / "curl"
            wrapper.write_text(
                '#!/bin/sh\n'
                'for arg in "$@"; do\n'
                '  case "$arg" in\n'
                '    *"/v1/kv1/$VCLI_ACC09_SLOW_ROOT/")\n'
                '      sleep 6\n'
                '      break;;\n'
                '  esac\n'
                'done\n'
                'exec "$VCLI_ACC09_REAL_CURL" "$@"\n', encoding="utf-8",
            )
            wrapper.chmod(0o755)
            home, fd, child = self.session(extra_env={
                "VAULT_TOKEN": ROOT_TOKEN,
                "PATH": str(base) + os.pathsep + os.environ["PATH"],
                "VCLI_ACC09_REAL_CURL": original_curl,
                "VCLI_ACC09_SLOW_ROOT": prefix + "-slow",
            })
            try:
                fast_command = f"getallcertexpiration kv1/{prefix}-fast\n"
                started = time.monotonic()
                self.send(fd, fast_command.encode(), pace=0.003)
                fast = read_until(fd, b" >", timeout=12)
                fast_seconds = time.monotonic() - started
                self.assertIn(b"[CRITICAL]", fast)
                self.assertNotIn(b"large trees may take time", fast)
                self.assertLess(fast_seconds, 4.5, f"Fast scan delayed: {fast_seconds:.2f}s")
                slow_command = f"getallcertexpiration kv1/{prefix}-slow\n"
                self.send(fd, slow_command.encode(), pace=0.003)
                started = time.monotonic()
                notified = read_until(fd, b"large trees may take time...", timeout=9)
                seconds = time.monotonic() - started
                self.assertGreaterEqual(seconds, 4.3, f"Early notification: {seconds:.2f}s")
                self.assertLess(seconds, 7.5, f"Late notification: {seconds:.2f}s")
                self.assertIn(f"/kv1/{prefix}-slow".encode(), notified)
                self.assertNotIn(b"[CRITICAL]", notified)
                finished = read_until(fd, b" >", timeout=8)
                self.assertIn(b"[CRITICAL]", finished, finished[-1000:])
                self.assertNotIn(b"large trees may take time", finished,
                                 "Notification must appear only once per slow scan")
                self.assertIsNone(child.poll())
                # The fast scan's cancelled timer must not emit a delayed warning.
                self.assertEqual((fast + notified + finished).count(b"large trees may take time"), 1)
            finally:
                self.end(home, fd, child)

    def test_49_acc09_interrupt_cancels_delayed_notice(self):
        """ACC-09: Ctrl+C during a slow real-Vault LIST leaves no late output."""
        import shutil
        from uuid import uuid4
        from .test_vault import api, ROOT_TOKEN
        # Keep the line short: macOS PTY editing processes every character.
        prefix = "acc09-" + uuid4().hex[:8]
        api("POST", f"kv1/{prefix}/service", {"noncertificate": "sentinel"})
        with tempfile.TemporaryDirectory(prefix="vcli-acc09-slow-") as root:
            base = Path(root)
            original_curl = shutil.which("curl")
            self.assertIsNotNone(original_curl)
            marker = base / "list-started"
            wrapper = base / "curl"
            wrapper.write_text(
                '#!/bin/sh\n'
                'for arg in "$@"; do\n'
                '  case "$arg" in\n'
                '    *"/v1/kv1/$VCLI_ACC09_SLOW_ROOT/")\n'
                '      : > "$VCLI_ACC09_LIST_MARKER"\n'
                '      sleep 12\n'
                '      break;;\n'
                '  esac\n'
                'done\n'
                'exec "$VCLI_ACC09_REAL_CURL" "$@"\n', encoding="utf-8",
            )
            wrapper.chmod(0o755)
            # The keyboard editor itself has separate PTY coverage. Load
            # this long scan command as genuine REPL history and use Up+Enter,
            # which is portable and avoids macOS dropping bursty input.
            home, fd, child = self.session(
                history=f"getallcertexpiration kv1/{prefix}\n",
                extra_env={
                    "VAULT_TOKEN": ROOT_TOKEN,
                    "PATH": str(base) + os.pathsep + os.environ["PATH"],
                    "VCLI_ACC09_REAL_CURL": original_curl,
                    "VCLI_ACC09_SLOW_ROOT": prefix,
                    "VCLI_ACC09_LIST_MARKER": str(marker),
                },
            )
            try:
                # Finish Up-arrow redraw before pressing Enter: on native
                # Darwin the redraw still uses subprocess-backed terminfo.
                # A terminal emits an arrow as a complete escape sequence.
                os.write(fd, b"\x1b[A")
                recalled = f"getallcertexpiration kv1/{prefix}".encode()
                # Match the final erase-to-end sequence, not merely the text
                # printed before the last terminfo subprocess has finished.
                read_until(fd, recalled + b"\x1b[K", timeout=10)
                os.write(fd, b"\n")
                # Synchronise with the real curl LIST entry before Ctrl+C.
                # The deadline is a test startup guard, NOT the 5s notice timer.
                deadline = time.monotonic() + 18
                while not marker.exists() and time.monotonic() < deadline:
                    if child.poll() is not None:
                        break
                    time.sleep(0.05)
                if not marker.exists():
                    pending = bytearray()
                    # Never hide a broken interactive command behind a wait.
                    while True:
                        ready, _, _ = select.select([fd], [], [], 0)
                        if not ready:
                            break
                        try:
                            pending.extend(os.read(fd, 8192))
                        except OSError:
                            break
                    self.fail(
                        "The slow LIST was not reached; "
                        f"vcli status={child.poll()}; PTY tail={bytes(pending)[-1200:]!r}"
                    )
                # Signal the PTY's foreground process group as in the editor tests.
                os.killpg(child.pid, signal.SIGINT)
                interrupted = read_until(fd, b" >", timeout=10)
                self.assertNotIn(b"large trees may take time", interrupted)
                self.assertIsNone(child.poll(), "Ctrl+C must keep the shell usable")
                self.send(fd, b"help\n", pace=0.01)
                help_output = self.expect_help(fd, timeout=8)
                self.assertNotIn(b"large trees may take time", help_output)
                # Past the original 5-second threshold, there must be no orphaned notice.
                timeout = time.monotonic() + 5.4
                late = bytearray()
                while time.monotonic() < timeout:
                    readable, _, _ = select.select([fd], [], [], 0.2)
                    if readable:
                        try:
                            late.extend(os.read(fd, 8192))
                        except OSError:
                            break
                self.assertNotIn(b"large trees may take time", late)
                self.assertIsNone(child.poll())
            finally:
                self.end(home, fd, child)


    def test_50_buffered_csi_and_ss3_history_sequences(self):
        """Real terminals deliver escape sequences in a single write."""
        home, fd, child = self.session(history="help\n")
        try:
            for sequence in (b"\x1b[A", b"\x1bOA", b"\x1b[A"):
                os.write(fd, sequence)
                read_until(fd, b"help\x1b[K", timeout=8)
                os.write(fd, b"\n")
                self.expect_help(fd)
                time.sleep(0.35)
                self.assertIsNone(child.poll())
        finally:
            self.end(home, fd, child)


    def test_51_acc06_expiry_colors_and_filters(self):
        """Check each result line on a PTY and through captured batch pipes."""
        import re
        import ssl
        from datetime import datetime, timedelta, timezone
        from uuid import uuid4
        from .test_vault import api, ROOT_TOKEN

        root = "kv1/acc06-" + uuid4().hex[:12]
        path = root + "/service"
        colors = {"ok": 2, "warning": 3, "critical": 1, "expired": 1}
        cases = {"": set(colors), "-oo": set(colors) - {"ok"},
                 "-ow": set(colors) - {"warning"}, "-oc": {"ok", "warning"}}
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)

            def openssl(*args):
                return subprocess.run(["openssl", *args], cwd=tmp, check=True,
                                      capture_output=True, timeout=20).stdout

            # Explicit validity dates work even on OpenSSL builds rejecting negative days.
            (base / "index").touch()
            (base / "serial").write_text("01\n")
            (base / "ca.cnf").write_text(
                "[ca]\ndefault_ca = test\n[test]\ndatabase = index\n"
                "serial = serial\nnew_certs_dir = .\ndefault_md = sha256\n"
                "policy = names\n[names]\ncommonName = supplied\n")
            openssl("genrsa", "-out", "test.key", "2048")
            now = datetime.now(timezone.utc)

            def stamp(days):
                return (now + timedelta(days=days)).strftime("%Y%m%d%H%M%SZ")

            payload = {}
            for stem, days in zip(colors, (60, 22, 7, -2)):
                openssl("req", "-new", "-key", "test.key", "-out", "test.csr",
                        "-subj", f"/CN={stem}.example.test")
                crt = openssl("ca", "-batch", "-selfsign", "-config", "ca.cnf",
                              "-keyfile", "test.key", "-in", "test.csr", "-notext",
                              "-startdate", stamp(-5), "-enddate", stamp(days))
                payload[stem + "_crt"] = crt.decode()
                payload[stem + "_key"] = (base / "test.key").read_text()
            api("POST", path, payload)
            self.assertEqual(api("LIST", root + "/")["data"]["keys"], ["service"])
            stored = api("GET", path)["data"]
            self.assertTrue(stored == payload, "Unexpected certificate fixture")
            for stem, days in zip(colors, (60, 22, 7, -2)):
                (base / "check.pem").write_text(stored[stem + "_crt"])
                expiry = openssl("x509", "-in", "check.pem", "-noout", "-enddate").decode().strip().split("=", 1)[1]
                self.assertAlmostEqual(ssl.cert_time_to_seconds(expiry),
                                       now.timestamp() + days * 86400, delta=2)

            def check(output, expected, colored):
                self.assertFalse(ROOT_TOKEN.encode() in output or b"PRIVATE KEY" in output)
                if not colored:
                    self.assertNotIn(b"\x1b", output)
                lines = [line for line in output.splitlines() if b"days to renew" in line]
                self.assertEqual(len(lines), len(expected))
                for stem in expected:
                    prefix = f"{stem} (/{path}): ".encode()
                    suffix = f" days to renew certificate [{stem.upper()}]".encode()
                    if colored:
                        prefix = f"\x1b[3{colors[stem]}m".encode() + (
                            b"\x1b[1m" if colors[stem] != 3 else b"") + prefix
                        suffix += reset
                    self.assertTrue(any(re.fullmatch(re.escape(prefix) + rb"-?\d+"
                                                    + re.escape(suffix), line)
                                        for line in lines), f"Incorrect {stem} result")

            reset = subprocess.check_output(["tput", "-T", "xterm", "sgr0"])
            env = {"VAULT_TOKEN": ROOT_TOKEN, "VAULT_KV_VERSION": "1"}
            for term in ("xterm", "dumb"):
                home, fd, child = self.session(term=term, extra_env=env)
                try:
                    for flag, expected in cases.items():
                        with self.subTest(term=term, flag=flag):
                            command = f"getallcertexpiration {root} {flag}".rstrip()
                            self.send(fd, (command + "\n").encode(), pace=0.003)
                            check(read_until(fd, b" >", timeout=15), expected, term == "xterm")
                finally:
                    self.end(home, fd, child)
            for flag, expected in cases.items():
                with self.subTest(batch=flag):
                    out = subprocess.run([str(VCLI), "-n"], capture_output=True,
                                         input=f"getallcertexpiration {flag + ' ' if flag else ''}{root}\n".encode(),
                                         env={**os.environ, **env, "TERM": "xterm",
                                              "HOME": tmp, "TMPDIR": tmp}, timeout=15)
                    self.assertEqual(out.returncode, 0)
                    check(out.stdout, expected, False)
            self.assertTrue(api("GET", path)["data"] == stored, "Scan changed Vault data")

    def test_52_acc05_last_argument_across_pki_kerberos_and_failed_get(self):
        """Use a mixed Vault subtree and inspect the history actually saved at exit."""
        import base64
        from urllib.error import HTTPError
        from urllib.parse import quote
        from uuid import uuid4
        from .test_pki_kerberos import PkiKerberosContracts
        from .test_vault import api, ROOT_TOKEN

        root = "kv1/acc05-" + uuid4().hex[:12]
        # Quotes and dollar signs are literal Vault key characters in the REPL.
        folder = root + '/"quoted-$HOME"'
        encoded = quote(folder, safe="/")
        principal = "HTTP/service.example.test@EXAMPLE.TEST"
        with tempfile.TemporaryDirectory() as tmp:
            key = Path(tmp) / "service.key"
            crt = subprocess.run(
                ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                 "-days", "2", "-subj", "/CN=acc05.example.test", "-keyout", str(key)],
                check=True, capture_output=True, timeout=25).stdout.decode()
            cert = {"web_crt": crt, "web_key": key.read_text()}
        krb = {"http_principal": principal,
               "http_keytab": base64.b64encode(PkiKerberosContracts._make_keytab()).decode()}
        api("POST", root + "/cert", cert)
        api("POST", encoded + "/ticket", krb)
        with self.assertRaises(HTTPError) as missing:
            api("GET", encoded)
        self.assertEqual(missing.exception.code, 404)
        self.assertEqual(api("LIST", encoded + "/")["data"]["keys"], ["ticket"])

        home, fd, child = self.session(term="dumb", extra_env={
            "VAULT_TOKEN": ROOT_TOKEN, "VAULT_KV_VERSION": "1"})
        try:
            def command(line):
                self.send(fd, (line + "\n").encode(), pace=0.005)
                output = read_until(fd, b" >", timeout=15)
                for secret in (ROOT_TOKEN, "PRIVATE KEY", krb["http_keytab"]):
                    self.assertFalse(secret.encode() in output, "Unexpected secret in REPL")
                return output

            self.assertIn(b"requires a previous command", command("ls !$"))
            scan = f"getallcertexpiration -oo {root}/"
            result = command(scan)
            self.assertIn(f"web (/{root}/cert)".encode(), result)
            self.assertIn(b"[CRITICAL]", result)
            tickets = command("getallkrblist !$")
            self.assertEqual(tickets.splitlines().count(
                f"{principal} | /{folder}/ticket".encode()), 1)
            self.assertIn(b"[404]", command("cat " + folder))
            listing = command("ls !$")
            self.assertIn(b"ticket", listing.splitlines())
            self.assertNotIn(b"cert", listing.splitlines())
            self.send(fd, b"exit\n")
            self.assertEqual(wait_pty_exit(fd, child), 0)
            history = (Path(home.name) / ".vclistory").read_text().splitlines()
            self.assertEqual(history, [scan, f"getallkrblist {root}/",
                                       "cat " + folder, "ls " + folder, "exit"])
        finally:
            self.end(home, fd, child)
        self.assertTrue(api("GET", root + "/cert")["data"] == cert)
        self.assertTrue(api("GET", encoded + "/ticket")["data"] == krb)

    def test_53_acc03_tab_paths_options_and_cursor(self):
        import json
        import re
        from uuid import uuid4
        from .test_vault import api, ROOT_TOKEN
        prefix = "acc03-" + uuid4().hex[:10]
        for folder in ("alpha", "alpine", "unique/sub/inner"):
            api("POST", f"kv2/data/{prefix}/{folder}/leaf", {"data": {"fixture": True}})
        metadata = f"kv2/metadata/{prefix}"
        self.assertCountEqual(api("LIST", metadata + "/")["data"]["keys"],
                              ["alpha/", "alpine/", "unique/"])
        home, fd, child = self.session(term="dumb", extra_env={
            "VAULT_TOKEN": ROOT_TOKEN, "VAULT_KV_VERSION": "2", "VAULT_KV_MOUNTS": "kv2"})
        try:
            self.send(fd, f"ls --ap\t{metadata}/al\t".encode(), pace=0.01)
            partial = f"ls --api-path {metadata}/alp"
            menu = read_until(fd, partial.encode(), timeout=12)
            self.assertIn(b"alpha/", menu.splitlines())
            self.assertIn(b"alpine/", menu.splitlines())
            self.assertNotIn(b"leaf", menu)
            self.send(fd, b"ha/\n")
            self.assertIn(b"leaf", read_until(fd, b" >").splitlines())

            self.send(fd, f"cat --ap\tkv2/data/{prefix}/alpha/le\t\n".encode())
            # jq may emit SGR sequences even on a dumb PTY.
            output = re.sub(rb"\x1b\[[0-9;]*m", b"", read_until(fd, b" >"))
            response = json.loads(output[output.index(b"{"):output.rindex(b"}") + 1])
            self.assertIs(response["data"]["data"]["fixture"], True)

            # Complete before 'inner', then insert another directory at the cursor.
            self.send(fd, f"ls kv2/{prefix}/uniinner".encode())
            self.send(fd, b"\x1b[D" * 5 + b"\t")
            read_until(fd, f"ls kv2/{prefix}/unique/inner".encode())
            self.send(fd, b"sub/\n")
            self.assertIn(b"leaf", read_until(fd, b" >").splitlines())
            self.send(fd, b"exit\n")
            self.assertEqual(wait_pty_exit(fd, child), 0)
            self.assertEqual((Path(home.name) / ".vclistory").read_text().splitlines(),
                             [partial + "ha/", f"cat --api-path kv2/data/{prefix}/alpha/leaf",
                              f"ls kv2/{prefix}/unique/sub/inner", "exit"])
        finally:
            self.end(home, fd, child)
        self.assertEqual(api("LIST", metadata + "/unique/sub/inner/")["data"]["keys"],
                         ["leaf"])

    def test_54_acc04_help_ambiguity_and_literal_prefix(self):
        home, fd, child = self.session(term="dumb")
        try:
            self.send(fd, b"help getallcert\t")
            menu = read_until(fd, b" > help getallcert")
            self.assertIn(b"getallcertlist", menu.splitlines())
            self.assertIn(b"getallcertexpiration", menu.splitlines())
            self.assertNotIn(b"shows expiration", menu)
            self.send(fd, b"e\t\n")
            self.assertIn(b"shows expiration date", read_until(fd, b" >"))
            self.send(fd, b"help tr.\t\x7f\t\n")
            self.assertIn(b"prints vault's secrets tree", read_until(fd, b" >"))
            self.send(fd, b"exit\n")
            self.assertEqual(wait_pty_exit(fd, child), 0)
            self.assertEqual((Path(home.name) / ".vclistory").read_text().splitlines(),
                             ["help getallcertexpiration", "help tree", "exit"])
        finally:
            self.end(home, fd, child)

    def _check_list_pair(self, fd, path, status, keys=(), node=None):
        """Check the prompt separately from the echoed input and command output."""
        commands = []
        for verb in ("tree", "ls"):
            command = verb + " " + path
            self.send(fd, (command + "\n").encode(), pace=0.005)
            lines = read_until(fd, b" >", timeout=12).decode().splitlines()
            self.assertEqual(lines[0].strip(), command)
            self.assertTrue(lines[-1].startswith(f"[{status}] "), lines)
            body = lines[1:-1]
            if status != 200:
                self.assertNotIn((node or "") + "/", body)
                self.assertFalse(any(line.lstrip().startswith("`" + " ") for line in body))
            elif verb == "tree":
                self.assertEqual(body[0], (node or "") + "/")
                self.assertCountEqual(body[1:], ["`" + " " + key for key in keys])
            else:
                self.assertCountEqual(body, keys)
            commands.append(command)
        return commands

    def test_55_acc01_root_and_restricted_listing(self):
        from urllib.error import HTTPError
        from uuid import uuid4
        from .test_vault import api, ROOT_TOKEN, invoke
        mounts = api("GET", "sys/mounts")["data"]
        self.assertIn("cubbyhole/", mounts)
        home, fd, child = self.session(term="dumb", extra_env={"VAULT_TOKEN": ROOT_TOKEN})
        try:
            self._check_list_pair(fd, "/", 200, mounts)
        finally:
            self.end(home, fd, child)

        token = os.environ["VCLI_TEST_READONLY_TOKEN"]
        with self.assertRaises(HTTPError) as denied:
            api("GET", "sys/mounts", token=token)
        self.assertEqual(denied.exception.code, 403)
        for verb in ("tree", "ls"):
            result, _ = invoke(verb + " /", token=token)
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn("/", result.stdout.splitlines())
        name = "acc01-" + uuid4().hex[:12]
        api("POST", f"kv1/{name}/leaf", {"present": True})
        self.addCleanup(api, "DELETE", f"kv1/{name}/leaf")
        keys = api("LIST", f"kv1/{name}/", token=token)["data"]["keys"]
        self.assertEqual(keys, ["leaf"])
        home, fd, child = self.session(term="dumb", extra_env={"VAULT_TOKEN": token})
        try:
            history = self._check_list_pair(fd, "/", 403)
            history += self._check_list_pair(fd, "kv1/" + name, 200, keys, name)
            self.send(fd, b"exit\n")
            self.assertEqual(wait_pty_exit(fd, child), 0)
            self.assertEqual((Path(home.name) / ".vclistory").read_text().splitlines(),
                             history + ["exit"])
        finally:
            self.end(home, fd, child)

    def test_56_acc02_empty_then_populated_list(self):
        from urllib.error import HTTPError
        from uuid import uuid4
        from .test_vault import api, ROOT_TOKEN
        for version in (1, 2, None):
            with self.subTest(version=version):
                token = ROOT_TOKEN
                if version:
                    name = "acc02-" + uuid4().hex[:12]
                    api("POST", "sys/mounts/" + name,
                        {"type": "kv", "options": {"version": str(version)}})
                    self.addCleanup(api, "DELETE", "sys/mounts/" + name)
                else:
                    name = "cubbyhole"
                    token = api("POST", "auth/token/create",
                                {"policies": ["default"], "ttl": "5m"})["auth"]["client_token"]
                    self.addCleanup(api, "POST", "auth/token/revoke-self", {}, token)
                endpoint = name + ("/metadata/" if version == 2 else "/")
                with self.assertRaises(HTTPError) as empty:
                    api("LIST", endpoint, token=token)
                self.assertEqual(empty.exception.code, 404)
                home, fd, child = self.session(term="dumb", extra_env={
                    "VAULT_TOKEN": token, "VAULT_KV_VERSION": str(version or 1),
                    "VAULT_KV_MOUNTS": name if version == 2 else "kv2"})
                try:
                    history = self._check_list_pair(fd, name, 404, node=name)
                    data = {"present": True}
                    target = name + ("/data/leaf" if version == 2 else "/leaf")
                    api("POST", target, {"data": data} if version == 2 else data, token)
                    keys = api("LIST", endpoint, token=token)["data"]["keys"]
                    self.assertEqual(keys, ["leaf"])
                    history += self._check_list_pair(fd, name + "/", 200, keys, name)
                    self.send(fd, b"exit\n")
                    self.assertEqual(wait_pty_exit(fd, child), 0)
                    self.assertEqual((Path(home.name) / ".vclistory").read_text().splitlines(),
                                     history + ["exit"])
                finally:
                    self.end(home, fd, child)

    def test_57_acc11_word_edit_in_middle(self):
        for delete in (b"\x17", b"\x1b\x7f", b"\x1b[127;5u", b"\x1b[27;5;127~"):
            with self.subTest(delete=delete):
                home, fd, child = self.session()
                try:
                    # Move to the start, then forward twice to just before 'ree'.
                    self.send(fd, b"help junk ree" + b"\x1bb" * 3 + b"\x1bf" * 2
                              + delete + b"t\n")
                    self.assertIn(b"prints vault's secrets tree", read_until(fd, b" >"))
                    self.send(fd, b"exit\n")
                    self.assertEqual(wait_pty_exit(fd, child), 0)
                    self.assertEqual((Path(home.name) / ".vclistory").read_text().splitlines(),
                                     ["help tree", "exit"])
                finally:
                    self.end(home, fd, child)

    def test_58_acc07_verbose_cat_and_http_errors(self):
        from uuid import uuid4
        from urllib.error import HTTPError
        from .test_vault import api, ROOT_TOKEN, invoke
        path = "kv1/acc07-" + uuid4().hex[:12]
        marker = "value-" + uuid4().hex
        api("POST", path, {"canary": marker})
        self.addCleanup(api, "DELETE", path)
        self.assertTrue(api("GET", path)["data"]["canary"] == marker)
        with self.assertRaises(HTTPError) as missing:
            api("GET", path + "-absent")
        self.assertEqual(missing.exception.code, 404)
        home, fd, child = self.session(term="dumb", extra_env={
            "VAULT_TOKEN": ROOT_TOKEN, "VERBOSE": "no", "DEBUG": "no"})
        try:
            def command(line):
                self.send(fd, (line + "\n").encode(), pace=0.005)
                output = read_until(fd, b" >").decode()
                self.assertFalse(ROOT_TOKEN in output or "X-Vault-Token" in output)
                return output

            self.assertIn("verbose mode ON", command("verbose"))
            self.assertNotIn("vcli: HTTP", command("help tree"))
            for suffix, code in (("", 200), ("-absent", 404)):
                out = command("cat " + path + suffix)
                traces = [line for line in out.splitlines() if "vcli: HTTP" in line]
                self.assertEqual(len(traces), 1)
                self.assertRegex(traces[0], rf"^vcli: HTTP GET -> {code} \([0-9]+s\)$")
                self.assertEqual(out.count(marker), int(code == 200))
                self.assertTrue(out.splitlines()[-1].startswith(f"[{code}] "))
            self.assertIn("verbose mode OFF", command("verbose"))
            quiet = command("cat " + path)
            self.assertNotIn("vcli: HTTP", quiet)
            self.assertEqual(quiet.count(marker), 1)
        finally:
            self.end(home, fd, child)
        result, history = invoke("verbose\ncat " + path)
        self.assertEqual(result.returncode, 0)
        self.assertTrue(marker in result.stdout and marker not in history)
        self.assertTrue(ROOT_TOKEN not in result.stderr)
        self.assertRegex(result.stderr, r"^vcli: HTTP GET -> 200 \([0-9]+s\)\n$")

    def test_59_acc08_scoped_inventory_and_private_cubbyhole(self):
        from urllib.error import HTTPError
        from uuid import uuid4
        from .test_vault import api
        name = "acc08-" + uuid4().hex[:12]
        restricted = os.environ["VCLI_TEST_READONLY_TOKEN"]
        home, fd, child = self.session(term="dumb", extra_env={"VAULT_TOKEN": restricted})
        try:
            self.send(fd, b"mount\n")
            denied = read_until(fd, b" >")
            self.assertTrue(denied.splitlines()[-1].startswith(b"[403] "))
            self.assertNotIn(b"mounted paths", denied)
        finally:
            self.end(home, fd, child)
        policy = "sys/policies/acl/" + name
        api("POST", policy, {"policy": 'path "sys/mounts" { capabilities = ["read"] }'})
        self.addCleanup(api, "DELETE", policy)
        token = api("POST", "auth/token/create",
                    {"policies": [name, "default"], "ttl": "5m"})["auth"]["client_token"]
        self.addCleanup(api, "POST", "auth/token/revoke-self", {}, token)
        self.assertIn("kv1/", api("GET", "sys/mounts", token=token)["data"])
        for endpoint, expected in (("kv1/", 403), ("kv2/metadata/", 403), ("cubbyhole/", 404)):
            with self.assertRaises(HTTPError) as exc:
                api("LIST", endpoint, token=token)
            self.assertEqual(exc.exception.code, expected)
        home, fd, child = self.session(term="dumb", extra_env={"VAULT_TOKEN": token})
        try:
            for label in ("empty", "contains entries"):
                if label == "contains entries":
                    api("POST", "cubbyhole/" + name, {"private": "hidden-value"}, token)
                    self.assertEqual(api("LIST", "cubbyhole/", token=token)["data"]["keys"], [name])
                self.send(fd, b"mount\n")
                output = read_until(fd, b" >", timeout=15).decode()
                self.assertFalse(any(value in output for value in (token, name, "hidden-value")))
                self.assertTrue(output.splitlines()[-1].startswith("[200] "))
                for mount in ("kv1", "kv2"):
                    self.assertRegex(output, rf"(?m)^{mount}/ +kv +not authorized to list\r?$")
                self.assertRegex(output, rf"(?m)^cubbyhole/ +cubbyhole +{label}\r?$")
            self.send(fd, b"\x04")
            self.assertEqual(wait_pty_exit(fd, child), 0)
        finally:
            self.end(home, fd, child)

    def test_60_acc07_acc08_interrupted_response(self):
        """Inject curl exit 18 after HTTP headers and a partial secret body."""
        from .test_vault import invoke
        with tempfile.TemporaryDirectory() as tmp:
            curl = Path(tmp) / "curl"
            curl.write_text("""#!/bin/bash
while (( $# )); do
    case $1 in
        --output) shift; file=$1 ;;
        *) url=$1 ;;
    esac
    shift
done
cat >/dev/null
case $url in
    */sys/health) echo '{}' > "$file" ;;
    */sys/mounts) echo '{"data":{"kv1/":{"type":"kv"}}}' > "$file" ;;
    *) printf '{"data":{"key":"partial-private-value' > "$file"
       printf 200
       exit 18 ;;
esac
printf 200
""")
            curl.chmod(0o700)
            env = {"PATH": tmp + os.pathsep + os.environ["PATH"], "VERBOSE": "no"}
            result, _ = invoke("verbose\ncat kv1/item", env_extra=env)
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn("partial-private-value", result.stdout + result.stderr)
            self.assertRegex(result.stderr, r"^vcli: HTTP GET -> 000 \([0-9]+s\)\n$")
            inventory, _ = invoke("mount", env_extra=env)
            self.assertEqual(inventory.returncode, 0)
            self.assertRegex(inventory.stdout, r"(?m)^kv1/ +kv +listing unavailable \(HTTP 000\)$")
            self.assertNotIn("partial-private-value", inventory.stdout + inventory.stderr)

    def test_61_exit_restores_original_terminal(self):
        # Keep the slave open to inspect native terminal settings after exit.
        with tempfile.TemporaryDirectory() as home:
            master, slave = pty.openpty()
            self.addCleanup(os.close, master)
            self.addCleanup(os.close, slave)
            _vcli_prepare_pty(slave)
            initial = termios.tcgetattr(slave)
            initial[6][termios.VEOF] = b"\x04"
            termios.tcsetattr(slave, termios.TCSANOW, initial)
            before = termios.tcgetattr(slave)
            env = dict(os.environ, HOME=home, TMPDIR=home, TERM="dumb",
                       VAULT_TOKEN=os.environ["VCLI_TEST_READONLY_TOKEN"])
            # Darwin revokes the slave when its session leader exits. Keep a
            # parent shell alive, like a real terminal, until after tcgetattr.
            leader = ('"$1"; rc=$?; printf "editor-result=%s finished\\n" "$rc"; '
                      'while [[ ! -e resume ]]; do sleep 0.05; done; exit "$rc"')
            child = subprocess.Popen(["bash", "-c", leader, "session", str(VCLI)],
                                     stdin=slave, stdout=slave, stderr=slave,
                                     env=env, cwd=home, start_new_session=True,
                                     preexec_fn=_vcli_tty_preexec)
            try:
                read_until(master, b" >", timeout=12)
                if sys.platform == "darwin":
                    self.assertNotEqual(termios.tcgetattr(slave), before)
                self.send(master, b"exit\n")
                result = read_until(master, b" finished")
                self.assertIn(b"editor-result=0 finished", result)
                self.assertEqual(termios.tcgetattr(slave), before)
                (Path(home) / "resume").touch()
                self.assertEqual(wait_pty_exit(master, child), 0)
            finally:
                if child.poll() is None:
                    try:
                        os.killpg(child.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                child.wait(timeout=5)

if __name__ == "__main__":
    unittest.main()
