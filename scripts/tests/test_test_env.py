#!/usr/bin/env python3
"""`scripts/test-env.py` 单测：进程身份、所有权守卫与 stop/restart 生命周期。

覆盖范围（不启动真进程、不发真信号、不碰仓库内 `.test-env/`）:
  - `_capture_identity` / `_probe_identity`：Linux `/proc` start-time、僵尸、
    `ps` 便携回退、来源钉死、探针失败（`ProbeUnavailable`）与确认退出的区分
  - `_ownership_guard`：短临界区、跨 drain 等待释放
  - `start`：活实例拒绝、僵尸 + 既有 lock 的整组清理、孤立 lock
  - `stop`：5s SIGKILL 兜底、及时退出、PID 复用、状态被并发操作替换
  - `restart`：无 deadline / 永不 SIGKILL、被并发 restart 取代则放弃、
    PID 复用不跟随、restart + stop + start 只留一个实例

两种跑法都要通:
  python3 scripts/tests/test_test_env.py -v
  python3 -m unittest discover -s scripts/tests -t scripts -p 'test_test_env.py' -v
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import signal
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SCRIPTS_DIR))


def _load_test_env():
    """Import `test-env.py` (the filename is not a valid module name)."""
    path = SCRIPTS_DIR / "test-env.py"
    spec = importlib.util.spec_from_file_location("test_env", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["test_env"] = module
    spec.loader.exec_module(module)
    return module


test_env = _load_test_env()


class FakeClock:
    """Deterministic stand-in for `time.monotonic` / `time.sleep`.

    Every wait loop advances this clock by exactly the poll interval, so a
    simulated process can "drain" past the 5s stop grace without the test
    sleeping for real.
    """

    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, secs: float) -> None:
        self.now += secs


class FakePopen:
    """Stand-in for `subprocess.Popen`: just the pid the launcher records."""

    def __init__(self, pid: int) -> None:
        self.pid = pid


class TestEnvLifecycleTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.root = root
        self.state_dir = root / "state"
        self.state_dir.mkdir()
        self.pid_file = self.state_dir / "pid"
        self.lock_file = self.state_dir / "lock"
        self.build_info = self.state_dir / "build-info.json"
        self.stderr_log = self.state_dir / "stderr.log"
        self.guard_file = self.state_dir / "guard"
        self.proc_root = root / "proc"
        self.proc_root.mkdir()
        self.binary = root / "sag"
        self.binary.write_text("#!/bin/sh\n")
        self.config = root / "gateway.test.toml"
        self.config.write_text("")
        self.logs: list[str] = []

        def log(_tag: str, msg: str) -> None:
            self.logs.append(msg)

        self._patches = [
            mock.patch.object(test_env, "TEST_ENV_DIR", self.state_dir),
            mock.patch.object(test_env, "LOGS_DIR", self.state_dir / "logs"),
            mock.patch.object(test_env, "PID_FILE", self.pid_file),
            mock.patch.object(test_env, "LOCK_FILE", self.lock_file),
            mock.patch.object(test_env, "BUILD_INFO", self.build_info),
            mock.patch.object(test_env, "STDERR_LOG", self.stderr_log),
            mock.patch.object(test_env, "GUARD_FILE", self.guard_file),
            mock.patch.object(test_env, "PROC_ROOT", self.proc_root),
            mock.patch.object(test_env, "log", log),
        ]
        for patcher in self._patches:
            patcher.start()

    def tearDown(self) -> None:
        for patcher in reversed(self._patches):
            patcher.stop()
        self._tmp.cleanup()

    # ── harness helpers ───────────────────────────────────────────────────

    @staticmethod
    def _stack(*patchers) -> contextlib.ExitStack:
        """Enter several mock.patch context managers at once."""
        stack = contextlib.ExitStack()
        for patcher in patchers:
            stack.enter_context(patcher)
        return stack

    def _args(self) -> argparse.Namespace:
        return argparse.Namespace(binary=str(self.binary), config=str(self.config))

    def _clock_patches(self, clock: FakeClock):
        return [
            mock.patch.object(test_env.time, "monotonic", clock.monotonic),
            mock.patch.object(test_env.time, "sleep", clock.sleep),
        ]

    def _write_stat(self, pid: int, state: str = "S", starttime: int = 1000) -> None:
        """Fake a `/proc/<pid>/stat` line with a chosen state and start time.

        The tail after `(sag)` is fields 3…22: the state plus 19 more, so the
        start time sits exactly where the real kernel puts it (field 22).
        """
        fields = [state, "1", str(pid), str(pid)] + ["0"] * 15 + [str(starttime)]
        assert len(fields) == 20, "state..starttime is 20 fields"
        proc_pid = self.proc_root / str(pid)
        proc_pid.mkdir(exist_ok=True)
        (proc_pid / "stat").write_text(f"{pid} (sag) {' '.join(fields)}\n")

    def _popen(self, pid: int, calls: list, clock: FakeClock | None = None):
        """Intercept the spawn and record it as a live process.

        The fake also writes the new process's `/proc` entry, so follow-up
        identity checks see a running instance (and never fall through to the
        real `ps`, which shares the patched `subprocess.Popen`).
        """

        def popen(*_args, **_kwargs):
            calls.append(clock.now if clock is not None else None)
            self._write_stat(pid, "S")
            return FakePopen(pid)

        return mock.patch.object(test_env.subprocess, "Popen", popen)

    def _no_ps(self):
        """`_token_from_ps` -> None (a dead pid when /proc has no entry)."""
        return mock.patch.object(test_env, "_token_from_ps", lambda _pid: None)

    def _publish(self, pid: int, token: Optional[str] = None) -> str:
        """Publish an instance the way the launcher does (pid + lock token).

        The lock marker's token is the launcher *generation*; tests pass it
        explicitly wherever an assertion depends on it, so nothing depends on
        inode or timestamp allocation.
        """
        token = token or f"gen-{pid}"
        self.pid_file.write_text(str(pid))
        self.lock_file.write_text(token)
        return token

    def _record_pid(self, pid: int) -> None:
        """Legacy / partial state: a pid pointer without a publication token."""
        self.pid_file.write_text(str(pid))

    # ── process identity (three-state, source-pinned) ─────────────────────

    @staticmethod
    def _ps(returncode: int, stdout: str = "", stderr: str = ""):
        """A `subprocess.run` result as `ps` would return it."""
        return types.SimpleNamespace(
            returncode=returncode, stdout=stdout, stderr=stderr
        )

    def _no_procfs(self):
        """Point PROC_ROOT at a missing tree: the `ps` source is selected."""
        return mock.patch.object(test_env, "PROC_ROOT", self.root / "no-procfs")

    def test_capture_identity_identifies_a_live_process(self) -> None:
        self._write_stat(4321, "S", starttime=4242)
        self.assertEqual(
            test_env._capture_identity(4321),
            test_env.ProcessIdentity(4321, "proc-starttime:4242", "proc"),
        )

    def test_capture_identity_treats_a_zombie_as_exited(self) -> None:
        # `kill(pid, 0)` succeeds for a zombie — this is exactly the trap.
        self._write_stat(4321, "Z", starttime=4242)
        self.assertIsNone(test_env._capture_identity(4321))
        self.assertFalse(test_env.pid_running(4321))

    def test_capture_identity_rejects_a_truncated_stat_line(self) -> None:
        proc_pid = self.proc_root / "4321"
        proc_pid.mkdir()
        (proc_pid / "stat").write_text("4321 (sag) S 1 2\n")
        with self.assertRaises(test_env.ProbeUnavailable):
            test_env._capture_identity(4321)

    def test_capture_identity_uses_ps_without_procfs(self) -> None:
        completed = types.SimpleNamespace(
            returncode=0, stdout="S Mon Dec 14 02:22:05 2026\n", stderr=""
        )
        with self._stack(
            self._no_procfs(),
            mock.patch.object(test_env.subprocess, "run", return_value=completed),
        ):
            self.assertEqual(
                test_env._capture_identity(4321),
                test_env.ProcessIdentity(
                    4321, "ps-starttime:Mon Dec 14 02:22:05 2026", "ps"
                ),
            )

    def test_capture_identity_treats_ps_zombie_as_exited(self) -> None:
        completed = types.SimpleNamespace(
            returncode=0, stdout="Z Mon Dec 14 02:22:05 2026\n", stderr=""
        )
        with self._stack(
            self._no_procfs(),
            mock.patch.object(test_env.subprocess, "run", return_value=completed),
        ):
            self.assertIsNone(test_env._capture_identity(4321))

    def test_capture_identity_none_when_ps_reports_no_such_process(self) -> None:
        # POSIX: `ps -p <pid>` prints nothing and exits nonzero; macOS leaves
        # stderr empty for an in-range absent pid. Absence still needs the
        # kernel's ESRCH.
        with self._stack(
            self._no_procfs(),
            mock.patch.object(test_env.subprocess, "run", return_value=self._ps(1)),
            mock.patch.object(
                test_env.os, "kill", side_effect=ProcessLookupError
            ),
        ):
            self.assertIsNone(test_env._capture_identity(4321))

    def test_capture_identity_ps_execution_failure_is_unavailable(self) -> None:
        # No `ps` (or it cannot be exec'd — e.g. fork/EAGAIN): that is
        # "unknown", never "the process exited".
        with self._stack(
            self._no_procfs(),
            mock.patch.object(
                test_env.subprocess, "run", side_effect=FileNotFoundError("ps")
            ),
        ):
            with self.assertRaises(test_env.ProbeUnavailable):
                test_env._capture_identity(4321)

    def test_capture_identity_ps_error_output_is_unavailable(self) -> None:
        completed = types.SimpleNamespace(
            returncode=1, stdout="", stderr="ps: process id too large: 999999"
        )
        with self._stack(
            self._no_procfs(),
            mock.patch.object(test_env.subprocess, "run", return_value=completed),
        ):
            with self.assertRaises(test_env.ProbeUnavailable):
                test_env._capture_identity(4321)

    def test_ps_empty_status_0_or_1_with_esrch_confirms_absence(self) -> None:
        for status in (0, 1):
            with self.subTest(status=status):
                kill = mock.Mock(side_effect=ProcessLookupError)
                with self._stack(
                    self._no_procfs(),
                    mock.patch.object(
                        test_env.subprocess, "run", return_value=self._ps(status)
                    ),
                    mock.patch.object(test_env.os, "kill", kill),
                ):
                    self.assertIsNone(test_env._capture_identity(4321))
                # `kill(pid, 0)` is corroboration only: positive pid, signal 0.
                kill.assert_called_once_with(4321, 0)

    def test_ps_empty_but_pid_still_exists_is_unavailable(self) -> None:
        # `ps` cannot see it, the kernel can: unknown, never "gone".
        with self._stack(
            self._no_procfs(),
            mock.patch.object(test_env.subprocess, "run", return_value=self._ps(0)),
            mock.patch.object(test_env.os, "kill", return_value=None),
        ):
            with self.assertRaises(test_env.ProbeUnavailable):
                test_env._capture_identity(4321)

    def test_ps_empty_with_eperm_is_unavailable(self) -> None:
        with self._stack(
            self._no_procfs(),
            mock.patch.object(test_env.subprocess, "run", return_value=self._ps(1)),
            mock.patch.object(
                test_env.os,
                "kill",
                side_effect=PermissionError(1, "Operation not permitted"),
            ),
        ):
            with self.assertRaises(test_env.ProbeUnavailable):
                test_env._capture_identity(4321)

    def test_ps_killed_by_signal_is_unavailable(self) -> None:
        # A `ps` child killed by SIGKILL (system pressure) returns -9 with no
        # rows: that is "no verdict", never "the process exited".
        with self._stack(
            self._no_procfs(),
            mock.patch.object(test_env.subprocess, "run", return_value=self._ps(-9)),
            mock.patch.object(
                test_env.os,
                "kill",
                side_effect=AssertionError("no corroboration for a killed ps"),
            ),
        ):
            with self.assertRaises(test_env.ProbeUnavailable):
                test_env._capture_identity(4321)

    def test_ps_unexpected_status_without_rows_is_unavailable(self) -> None:
        for status in (2, 3, 255):
            with self.subTest(status=status):
                with self._stack(
                    self._no_procfs(),
                    mock.patch.object(
                        test_env.subprocess, "run", return_value=self._ps(status)
                    ),
                    mock.patch.object(
                        test_env.os,
                        "kill",
                        side_effect=AssertionError("no corroboration for errors"),
                    ),
                ):
                    with self.assertRaises(test_env.ProbeUnavailable):
                        test_env._capture_identity(4321)

    def test_ps_empty_with_a_diagnostic_is_unavailable(self) -> None:
        with self._stack(
            self._no_procfs(),
            mock.patch.object(
                test_env.subprocess,
                "run",
                return_value=self._ps(1, stderr="ps: process id too large: 999999"),
            ),
            mock.patch.object(
                test_env.os,
                "kill",
                side_effect=AssertionError("no corroboration when ps diagnoses"),
            ),
        ):
            with self.assertRaises(test_env.ProbeUnavailable):
                test_env._capture_identity(4321)

    def test_ps_non_positive_pid_is_unavailable_without_a_probe(self) -> None:
        # `kill(0, 0)` addresses the process group: never corroborate with it.
        with self._stack(
            self._no_procfs(),
            mock.patch.object(
                test_env.subprocess,
                "run",
                side_effect=AssertionError("ps must not be needed"),
            ),
            mock.patch.object(
                test_env.os,
                "kill",
                side_effect=AssertionError("kill(0, 0) must never run"),
            ),
        ):
            for pid in (0, -1):
                with self.assertRaises(test_env.ProbeUnavailable):
                    test_env._capture_identity(pid)

    def test_capture_identity_transient_proc_error_does_not_switch_source(self) -> None:
        # The procfs source fails transiently; the ps fallback must NOT be
        # consulted (a ps token would compare unequal and look like an exit).
        proc_pid = self.proc_root / "4321"
        proc_pid.mkdir()
        (proc_pid / "stat").mkdir()  # read_text -> IsADirectoryError
        with self._stack(
            mock.patch.object(
                test_env,
                "_token_from_ps",
                side_effect=AssertionError("must not switch identity source"),
            ),
        ):
            with self.assertRaises(test_env.ProbeUnavailable):
                test_env._capture_identity(4321)

    def test_pinned_source_never_consults_the_other_source(self) -> None:
        # A `proc` observation keeps being answered by `proc`; the `ps`
        # fallback is never consulted mid-observation (a `ps` token would
        # compare unequal and read as a spurious exit).
        self._write_stat(4321, "S", starttime=1000)
        identity = test_env._capture_identity(4321)
        self.assertEqual(identity.source, "proc")
        with self._stack(
            mock.patch.object(
                test_env,
                "_token_from_ps",
                side_effect=AssertionError("identity source must stay pinned"),
            ),
        ):
            self.assertEqual(test_env._probe_identity(identity), "proc-starttime:1000")

    # ── wait scoped to the observed incarnation ───────────────────────────

    def test_wait_for_exit_detects_pid_reuse_immediately(self) -> None:
        self._write_stat(4321, "S", starttime=1000)
        identity = test_env.ProcessIdentity(4321, "proc-starttime:1000")
        # The old process exits and the pid is handed to another incarnation.
        self._write_stat(4321, "S", starttime=2000)
        # No clock patch: only an immediate identity mismatch can return here.
        self.assertTrue(test_env._wait_for_exit(identity, deadline=None))

    def test_wait_for_exit_returns_false_at_the_deadline(self) -> None:
        self._write_stat(4321, "S", starttime=1000)
        identity = test_env.ProcessIdentity(4321, "proc-starttime:1000")
        clock = FakeClock()
        with self._stack(*self._clock_patches(clock)):
            self.assertFalse(test_env._wait_for_exit(identity, deadline=5.0))
        self.assertGreaterEqual(clock.now, 5.0)

    def test_wait_for_exit_retries_a_transient_probe_failure(self) -> None:
        # Two failed probes (e.g. `ps` under resource pressure) while the
        # gateway is still alive, then a successful probe that confirms the
        # exit. Failures must neither end the wait nor reset the identity.
        identity = test_env.ProcessIdentity(
            4321, "ps-starttime:Mon Dec 14 02:22:05 2026", "ps"
        )
        clock = FakeClock()
        results = iter(
            [
                test_env.ProbeUnavailable("ps: cannot fork"),
                test_env.ProbeUnavailable("ps: cannot fork"),
                identity.token,  # alive: keep waiting
                None,  # confirmed exit
            ]
        )

        def probe(_identity):
            result = next(results)
            if isinstance(result, Exception):
                raise result
            return result

        with self._stack(
            *self._clock_patches(clock),
            mock.patch.object(test_env, "_probe_identity", probe),
        ):
            self.assertTrue(test_env._wait_for_exit(identity, deadline=None))
        self.assertGreaterEqual(clock.now, 3 * test_env.EXIT_POLL_SECS)

    def test_wait_for_exit_gives_up_after_the_probe_error_limit(self) -> None:
        identity = test_env.ProcessIdentity(4321, "proc-starttime:1000")
        clock = FakeClock()
        with self._stack(
            *self._clock_patches(clock),
            mock.patch.object(
                test_env,
                "_probe_identity",
                side_effect=test_env.ProbeUnavailable("cannot read /proc/4321/stat"),
            ),
        ):
            with self.assertRaises(test_env.ProbeUnavailable):
                test_env._wait_for_exit(identity, deadline=None)

    def test_bounded_wait_does_not_raise_on_probe_errors(self) -> None:
        # `stop` is bounded: probe errors just consume the grace and the
        # caller escalates (where it re-probes and fails closed).
        identity = test_env.ProcessIdentity(4321, "proc-starttime:1000")
        clock = FakeClock()
        with self._stack(
            *self._clock_patches(clock),
            mock.patch.object(
                test_env,
                "_probe_identity",
                side_effect=test_env.ProbeUnavailable("cannot read /proc/4321/stat"),
            ),
        ):
            self.assertFalse(test_env._wait_for_exit(identity, deadline=5.0))

    # ── start ─────────────────────────────────────────────────────────────

    def test_start_rejects_a_live_instance(self) -> None:
        self._write_stat(100, "S")
        self._publish(100)
        calls: list = []
        with self._popen(200, calls), self.assertRaises(SystemExit) as ctx:
            test_env.cmd_start(self._args())
        self.assertEqual(ctx.exception.code, 1)
        self.assertEqual(calls, [], "no second instance may be spawned")
        self.assertEqual(self.pid_file.read_text().strip(), "100")

    def test_start_clears_zombie_group_with_existing_lock(self) -> None:
        # A Linux zombie is classified as exited; its pid file, lock and
        # build-info must be cleared as ONE group before the new claim, or the
        # O_EXCL lock acquisition would fail and leave no pid file behind.
        self._write_stat(100, "Z")
        self._publish(100, "gen-dead")
        self.build_info.write_text("{}")
        calls: list = []
        with self._popen(200, calls):
            test_env.cmd_start(self._args())
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.pid_file.read_text().strip(), "200")
        self.assertTrue(self.lock_file.exists(), "the new instance owns the lock")
        self.assertNotEqual(
            self.lock_file.read_text().strip(),
            "gen-dead",
            "a new publication must mint a fresh generation token",
        )
        self.assertIn('"pid": 200', self.build_info.read_text())

    def test_start_clears_an_orphaned_lock_without_a_pid(self) -> None:
        self.lock_file.write_text("gen-orphan")
        self.build_info.write_text("{}")
        calls: list = []
        with self._popen(200, calls):
            test_env.cmd_start(self._args())
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.pid_file.read_text().strip(), "200")

    # ── launcher generation vs OS process identity ────────────────────────

    def test_state_generation_is_the_lock_token_not_filesystem_metadata(self) -> None:
        self._publish(100, "gen-1")
        self.assertEqual(test_env._state_generation(), "gen-1")
        # Rewriting the pid pointer is not a publication: the generation (and
        # therefore ownership) is unchanged.
        self.pid_file.write_text("100")
        self.assertEqual(test_env._state_generation(), "gen-1")
        # Deleting and recreating the lock with the same token keeps it too:
        # no inode / timestamp semantics are involved.
        self.lock_file.unlink()
        self.lock_file.write_text("gen-1")
        self.assertEqual(test_env._state_generation(), "gen-1")
        # A real publication mints a fresh token.
        self._publish(100, "gen-2")
        self.assertEqual(test_env._state_generation(), "gen-2")

    def test_pid_reuse_does_not_change_the_launcher_generation(self) -> None:
        # The OS number is reused by an unrelated process while nobody
        # republishes: ownership must stay with the old generation (so the old
        # exit can be completed), even though the *identity* now differs.
        self._write_stat(100, "S", starttime=1000)
        self._publish(100, "gen-1")
        observed = test_env.ObservedInstance(
            test_env.ProcessIdentity(100, "proc-starttime:1000"), "gen-1"
        )
        self._write_stat(100, "S", starttime=2000)  # reused by a stranger
        self.assertEqual(test_env._state_generation(), "gen-1")
        with test_env._ownership_guard():
            self.assertTrue(test_env._state_is_ours(observed))

    def test_legacy_lock_without_token_falls_back_to_the_pid_pointer(self) -> None:
        # State written before publication tokens existed: no generation to
        # compare, so ownership degrades to "no newer publication" + numeric
        # pointer (documented limit: no original identity to compare).
        self._write_stat(100, "S", starttime=1000)
        self._record_pid(100)
        self.lock_file.write_text("")  # legacy / tokenless marker
        observed = test_env.ObservedInstance(
            test_env.ProcessIdentity(100, "proc-starttime:1000"), ""
        )
        with test_env._ownership_guard():
            self.assertTrue(test_env._state_is_ours(observed))
        # A newer publication writes a token: the legacy observation is out.
        self._publish(100, "gen-new")
        with test_env._ownership_guard():
            self.assertFalse(test_env._state_is_ours(observed))
        # A republished pid pointer under the same tokenless marker also wins.
        self.lock_file.write_text("")
        self._record_pid(200)
        with test_env._ownership_guard():
            self.assertFalse(test_env._state_is_ours(observed))

    # ── stop: bounded emergency path ──────────────────────────────────────

    def test_stop_force_kills_after_the_grace_period(self) -> None:
        self._write_stat(100, "S")
        self._publish(100)
        self.lock_file.write_text("")
        clock = FakeClock()
        kills: list[tuple[int, float]] = []

        def kill(pid: int, sig: int) -> None:
            kills.append((sig, clock.now))
            if sig == signal.SIGKILL:
                self._write_stat(pid, "Z")

        with self._stack(
            *self._clock_patches(clock),
            mock.patch.object(test_env.os, "kill", kill),
        ):
            test_env.cmd_stop()

        self.assertEqual([sig for sig, _ in kills], [signal.SIGTERM, signal.SIGKILL])
        sigkill_at = kills[1][1]
        self.assertGreaterEqual(sigkill_at, test_env.SIGTERM_GRACE_SECS)
        self.assertLess(sigkill_at, test_env.SIGTERM_GRACE_SECS + 1.0)
        self.assertFalse(self.pid_file.exists())
        self.assertFalse(self.lock_file.exists())
        self.assertFalse(self.build_info.exists())
        # The ownership guard is a stable inode: cleanup must never remove it.
        self.assertTrue(self.guard_file.exists())

    def test_stop_does_not_force_kill_a_prompt_exit(self) -> None:
        self._write_stat(100, "S")
        self._publish(100)
        clock = FakeClock()
        kills: list[int] = []

        def kill(pid: int, sig: int) -> None:
            kills.append(sig)
            if sig == signal.SIGTERM:
                self._write_stat(pid, "Z")  # exited (unreaped) before the grace

        with self._stack(
            *self._clock_patches(clock),
            mock.patch.object(test_env.os, "kill", kill),
        ):
            test_env.cmd_stop()

        self.assertEqual(kills, [signal.SIGTERM])
        self.assertLess(clock.now, test_env.SIGTERM_GRACE_SECS)
        self.assertFalse(self.pid_file.exists())

    def test_stop_does_not_force_kill_a_reused_pid(self) -> None:
        # The identity is captured before SIGTERM; during the window the old
        # process exits and its number is reused by an unrelated process. That
        # is our process having exited: no SIGKILL to the stranger, and the
        # old generation is released normally.
        self._write_stat(100, "S", starttime=1000)
        self._publish(100)
        clock = FakeClock()
        kills: list[int] = []

        def kill(pid: int, sig: int) -> None:
            kills.append(sig)
            if sig == signal.SIGTERM:
                self._write_stat(pid, "S", starttime=2000)  # reused!

        with self._stack(
            *self._clock_patches(clock),
            mock.patch.object(test_env.os, "kill", kill),
        ):
            test_env.cmd_stop()

        self.assertEqual(kills, [signal.SIGTERM], "a reused pid must not be killed")
        self.assertFalse(
            self.pid_file.exists(),
            "our generation exited, so its state is released",
        )

    def test_stop_does_not_force_kill_after_another_operation_replaced_the_state(
        self,
    ) -> None:
        # While this stop waits, a concurrent launcher publishes PID 200.
        self._write_stat(100, "S")
        self._write_stat(200, "S")
        self._publish(100)
        clock = FakeClock()
        kills: list[int] = []

        def kill(pid: int, sig: int) -> None:
            kills.append(sig)
            if sig == signal.SIGTERM:
                self._publish(200, "gen-2")  # a newer instance owns the state now

        with self._stack(
            *self._clock_patches(clock),
            mock.patch.object(test_env.os, "kill", kill),
        ):
            test_env.cmd_stop()

        self.assertEqual(kills, [signal.SIGTERM])
        self.assertEqual(
            self.pid_file.read_text().strip(),
            "200",
            "the newer instance's ownership must survive",
        )

    def test_stop_does_not_signal_when_identity_changed_before_sigterm(self) -> None:
        # Between the snapshot and the signal the number is reused (the exact
        # TOCTOU the guard narrows): the recheck must refuse to signal.
        self._write_stat(100, "S", starttime=2000)
        self._publish(100)
        stale = test_env.ObservedInstance(
            test_env.ProcessIdentity(100, "proc-starttime:1000"),
            test_env._state_generation(),
        )
        kill = mock.Mock()
        with self._stack(
            mock.patch.object(test_env, "_observed_target", lambda _allow: stale),
            mock.patch.object(test_env.os, "kill", kill),
        ):
            test_env.cmd_stop()
        kill.assert_not_called()
        # Nothing was signalled; the state is the generation we observed (no
        # republication happened), so `stop` releases it normally.
        self.assertFalse(self.pid_file.exists())

    # ── restart: graceful, unbounded, never SIGKILL ───────────────────────

    def test_restart_waits_past_the_stop_grace_and_never_force_kills(self) -> None:
        self._write_stat(100, "S")
        self._publish(100)
        clock = FakeClock()
        # Deliberately longer than `stop`'s 5s escalation deadline: a model
        # stream can legitimately drain for minutes.
        exits_at = test_env.SIGTERM_GRACE_SECS + 7.0
        kills: list[int] = []
        starts: list[float] = []

        def probe(identity) -> str | None:
            self.assertEqual(identity.pid, 100)
            return identity.token if clock.now < exits_at else None

        with self._stack(
            *self._clock_patches(clock),
            mock.patch.object(test_env, "_probe_identity", probe),
            mock.patch.object(
                test_env.os, "kill", lambda _pid, sig: kills.append(sig)
            ),
            self._popen(200, starts, clock),
        ):
            test_env.cmd_restart(self._args())

        self.assertNotIn(signal.SIGKILL, kills)
        self.assertEqual(kills, [signal.SIGTERM])
        self.assertEqual(len(starts), 1, "the new instance starts exactly once")
        self.assertGreaterEqual(
            starts[0],
            exits_at,
            "the new instance must start only after the old process exited",
        )
        self.assertEqual(self.pid_file.read_text().strip(), "200")

    def test_restart_bails_when_another_restart_replaced_the_instance(self) -> None:
        # Two restarts wait on the same old PID. R1 wins the claim and
        # publishes PID 200; R2 must not clean or kill R1's instance.
        self._write_stat(100, "S", starttime=1000)
        self._publish(100)
        kills: list[int] = []
        starts: list = []
        injected = {"done": False}
        real_wait = test_env._wait_for_exit

        def wait(identity, deadline):
            if not injected["done"]:
                injected["done"] = True
                # R1's complete guarded transition: old generation gone, new
                # instance published. Taking the guard here also proves the
                # waiter released it for the whole drain.
                with test_env._ownership_guard():
                    self._write_stat(100, "Z")
                    self._write_stat(200, "S")
                    test_env._cancel_claim()
                    self._publish(200, "gen-2")
            return real_wait(identity, deadline)

        with self._stack(
            mock.patch.object(
                test_env.os, "kill", lambda _pid, sig: kills.append(sig)
            ),
            mock.patch.object(test_env, "_wait_for_exit", wait),
            self._popen(300, starts),
        ):
            with self.assertRaises(SystemExit) as ctx:
                test_env.cmd_restart(self._args())

        self.assertEqual(ctx.exception.code, 1)
        self.assertEqual(kills, [signal.SIGTERM], "no signal to the replacement")
        self.assertEqual(starts, [], "no duplicate instance")
        self.assertEqual(self.pid_file.read_text().strip(), "200")

    def test_restart_does_not_follow_a_reused_pid(self) -> None:
        # The old process exits and its number is reused by an unrelated
        # process. The wait must end there (identity mismatch = our exit), and
        # the restart must proceed normally — own generation, own state.
        self._write_stat(100, "S", starttime=1000)
        self._publish(100)
        kills: list[int] = []
        starts: list = []

        def kill(pid: int, sig: int) -> None:
            kills.append(sig)
            if sig == signal.SIGTERM:
                self._write_stat(pid, "S", starttime=2000)  # reused by a stranger

        with self._stack(
            mock.patch.object(test_env.os, "kill", kill),
            self._popen(200, starts),
        ):
            test_env.cmd_restart(self._args())

        self.assertEqual(
            kills, [signal.SIGTERM], "the stranger is never signalled again"
        )
        self.assertEqual(len(starts), 1, "a reuse must not block the restart")
        self.assertEqual(self.pid_file.read_text().strip(), "200")

    def test_restart_then_emergency_stop_then_start_leaves_one_instance(
        self,
    ) -> None:
        # `restart` is draining; the operator runs the documented emergency
        # `stop` (SIGKILL), which releases the state. The restart then brings
        # one fresh instance up, and a later `start` correctly refuses.
        self._write_stat(100, "S")
        self._publish(100)
        self.lock_file.write_text("")
        clock = FakeClock()
        kills: list[int] = []
        starts: list[float] = []
        injected = {"stopped": False}
        real_wait = test_env._wait_for_exit

        def kill(pid: int, sig: int) -> None:
            kills.append(sig)
            if sig == signal.SIGKILL:
                self._write_stat(pid, "Z")

        def wait(identity, deadline):
            if deadline is None and not injected["stopped"]:
                injected["stopped"] = True
                # Explicit `stop` during the drain: it must be able to take the
                # guard and signal the draining PID.
                test_env.cmd_stop()
            return real_wait(identity, deadline)

        with self._stack(
            *self._clock_patches(clock),
            mock.patch.object(test_env.os, "kill", kill),
            mock.patch.object(test_env, "_wait_for_exit", wait),
            self._popen(200, starts, clock),
        ):
            test_env.cmd_restart(self._args())

            self.assertEqual(kills, [signal.SIGTERM, signal.SIGTERM, signal.SIGKILL])
            self.assertEqual(len(starts), 1, "restart publishes one instance")
            self.assertEqual(self.pid_file.read_text().strip(), "200")

            # A following `start` must reject the live instance (no duplicate).
            with self.assertRaises(SystemExit) as ctx:
                test_env.cmd_start(self._args())
            self.assertEqual(ctx.exception.code, 1)
            self.assertEqual(len(starts), 1)

    def test_restart_fails_closed_when_the_signal_probe_is_unavailable(self) -> None:
        # Unknown is not "gone": no signal, no cleanup, no replacement.
        self._write_stat(100, "S", starttime=1000)
        self._publish(100, "gen-1")
        starts: list = []
        kill = mock.Mock()
        with self._stack(
            mock.patch.object(
                test_env,
                "_probe_identity",
                side_effect=test_env.ProbeUnavailable("ps: cannot fork"),
            ),
            mock.patch.object(test_env.os, "kill", kill),
            self._popen(200, starts),
        ):
            with self.assertRaises(SystemExit) as ctx:
                test_env.cmd_restart(self._args())

        self.assertEqual(ctx.exception.code, 1)
        kill.assert_not_called()
        self.assertEqual(starts, [], "no replacement on an unknown identity")
        self.assertEqual(self.pid_file.read_text().strip(), "100")
        self.assertEqual(self.lock_file.read_text().strip(), "gen-1")

    def test_restart_fails_closed_when_the_drain_probe_never_recovers(self) -> None:
        # The old process stays alive but the probe keeps failing: after the
        # error limit the restart aborts instead of guessing "exited".
        self._write_stat(100, "S", starttime=1000)
        self._publish(100, "gen-1")
        clock = FakeClock()
        starts: list = []
        kills: list[int] = []
        calls = {"n": 0}

        def probe(identity):
            calls["n"] += 1
            if calls["n"] == 1:
                return identity.token  # SIGTERM path: identity verified
            raise test_env.ProbeUnavailable("cannot read /proc/100/stat")

        with self._stack(
            *self._clock_patches(clock),
            mock.patch.object(test_env, "_probe_identity", probe),
            mock.patch.object(
                test_env.os, "kill", lambda _pid, sig: kills.append(sig)
            ),
            self._popen(200, starts),
        ):
            with self.assertRaises(SystemExit) as ctx:
                test_env.cmd_restart(self._args())

        self.assertEqual(ctx.exception.code, 1)
        self.assertEqual(kills, [signal.SIGTERM], "no SIGKILL escalation")
        self.assertEqual(starts, [], "no replacement while the probe is broken")
        self.assertEqual(self.pid_file.read_text().strip(), "100")
        self.assertEqual(self.lock_file.read_text().strip(), "gen-1")
        # It kept retrying for seconds before giving up (one poll less than
        # the limit: the first poll already counts as failure #1).
        self.assertGreaterEqual(
            clock.now, (test_env.PROBE_ERROR_LIMIT - 1) * test_env.EXIT_POLL_SECS
        )

    def test_restart_keeps_state_when_ps_is_silently_killed_during_drain(
        self,
    ) -> None:
        # Real `ps` result sequence (no probe patching): the snapshot and the
        # SIGTERM precheck see a matching row, then one `ps` child is killed by
        # SIGKILL (-9, silent), the next poll sees the same row again, and only
        # a no-row status 1 *corroborated by ESRCH* may end the drain.
        self._publish(100, "gen-1")
        clock = FakeClock()
        row = "S Mon Dec 14 02:22:05 2026\n"
        results = iter(
            [
                self._ps(0, row),  # snapshot
                self._ps(0, row),  # SIGTERM precheck
                self._ps(-9),  # ps child killed: no verdict
                self._ps(0, row),  # still the same incarnation
                self._ps(1),  # no rows: candidate absence
            ]
        )
        absent = {"now": False}
        signals: list[int] = []
        probes: list[int] = []
        starts: list[float] = []
        calls: list[int] = []

        def run(*_args, **_kwargs):
            result = next(results)
            calls.append(1)
            if result.returncode < 0:
                # While the drain is still running: state untouched, no
                # replacement, no SIGKILL.
                self.assertEqual(self.pid_file.read_text().strip(), "100")
                self.assertEqual(self.lock_file.read_text().strip(), "gen-1")
                self.assertEqual(starts, [])
                self.assertNotIn(signal.SIGKILL, signals)
            if not result.stdout and result.returncode == 1:
                absent["now"] = True  # gone by the time we corroborate
            return result

        def kill(pid: int, sig: int) -> None:
            if sig == 0:
                probes.append(pid)
                if absent["now"]:
                    raise ProcessLookupError
                return
            signals.append(sig)

        with self._stack(
            *self._clock_patches(clock),
            self._no_procfs(),
            mock.patch.object(test_env.subprocess, "run", run),
            mock.patch.object(test_env.os, "kill", kill),
            self._popen(200, starts, clock),
        ):
            test_env.cmd_restart(self._args())

        # Only after the kernel-confirmed absence: one SIGTERM, no SIGKILL,
        # exactly one replacement with a fresh generation. The whole scripted
        # sequence was consumed — the silent -9 was retried, not believed.
        self.assertEqual(len(calls), 5, "the killed ps must not end the drain")
        self.assertEqual(signals, [signal.SIGTERM])
        self.assertTrue(probes, "absence must be corroborated with kill(pid, 0)")
        self.assertEqual(len(starts), 1)
        self.assertEqual(self.pid_file.read_text().strip(), "200")
        self.assertNotEqual(self.lock_file.read_text().strip(), "gen-1")

    def test_restart_recovers_when_the_drain_probe_comes_back(self) -> None:
        # Transient probe failures during the drain: the wait retries, sees the
        # process alive again, and only starts after a confirmed exit.
        self._write_stat(100, "S", starttime=1000)
        self._publish(100, "gen-1")
        clock = FakeClock()
        starts: list[float] = []
        outcomes = iter(["alive", "error", "error", "alive", "exit"])

        def probe(identity):
            outcome = next(outcomes, "exit")
            if outcome == "error":
                raise test_env.ProbeUnavailable("ps: cannot fork")
            if outcome == "exit":
                self._write_stat(100, "Z")  # the fake world agrees it exited
                return None
            return identity.token

        with self._stack(
            *self._clock_patches(clock),
            mock.patch.object(test_env, "_probe_identity", probe),
            mock.patch.object(test_env.os, "kill"),
            self._popen(200, starts, clock),
        ):
            test_env.cmd_restart(self._args())

        self.assertEqual(len(starts), 1)
        self.assertEqual(self.pid_file.read_text().strip(), "200")
        self.assertGreaterEqual(
            starts[0], 3 * test_env.EXIT_POLL_SECS, "started only after the exit"
        )

    def test_stop_fails_closed_when_the_escalation_probe_is_unavailable(self) -> None:
        self._write_stat(100, "S", starttime=1000)
        self._publish(100, "gen-1")
        clock = FakeClock()
        kills: list[int] = []
        calls = {"n": 0}

        def probe(identity):
            calls["n"] += 1
            if calls["n"] == 1:
                return identity.token  # SIGTERM path
            raise test_env.ProbeUnavailable("cannot read /proc/100/stat")

        with self._stack(
            *self._clock_patches(clock),
            mock.patch.object(test_env, "_probe_identity", probe),
            mock.patch.object(
                test_env.os, "kill", lambda _pid, sig: kills.append(sig)
            ),
        ):
            with self.assertRaises(SystemExit) as ctx:
                test_env.cmd_stop()

        # The emergency stop did NOT happen: nonzero exit, nothing killed
        # beyond the already-delivered SIGTERM, ownership preserved.
        self.assertEqual(ctx.exception.code, 1)
        self.assertEqual(kills, [signal.SIGTERM], "no SIGKILL on an unknown identity")
        self.assertEqual(self.pid_file.read_text().strip(), "100")
        self.assertEqual(self.lock_file.read_text().strip(), "gen-1")

    def test_start_fails_closed_when_liveness_is_unknown(self) -> None:
        self._write_stat(100, "S", starttime=1000)
        self._publish(100, "gen-1")
        calls: list = []
        with self._stack(
            mock.patch.object(
                test_env,
                "_capture_identity",
                side_effect=test_env.ProbeUnavailable("cannot read /proc/100/stat"),
            ),
            self._popen(200, calls),
        ):
            with self.assertRaises(SystemExit) as ctx:
                test_env.cmd_start(self._args())

        self.assertEqual(ctx.exception.code, 1)
        self.assertEqual(calls, [], "a live instance's state is never cleared blind")
        self.assertEqual(self.pid_file.read_text().strip(), "100")
        self.assertEqual(self.lock_file.read_text().strip(), "gen-1")

    # ── PID-only (legacy) state: stop must still release it ───────────────

    def test_stop_cleans_pid_only_state_after_a_graceful_exit(self) -> None:
        self._write_stat(100, "S", starttime=1000)
        self._record_pid(100)  # no lock marker: legacy / partial claim
        clock = FakeClock()
        kills: list[int] = []

        def kill(pid: int, sig: int) -> None:
            kills.append(sig)
            if sig == signal.SIGTERM:
                self._write_stat(pid, "Z")

        with self._stack(
            *self._clock_patches(clock),
            mock.patch.object(test_env.os, "kill", kill),
        ):
            test_env.cmd_stop()

        self.assertEqual(kills, [signal.SIGTERM])
        self.assertFalse(self.pid_file.exists(), "the canonical pointer is released")

    def test_stop_cleans_pid_only_state_after_a_forced_exit(self) -> None:
        self._write_stat(100, "S", starttime=1000)
        self._record_pid(100)
        clock = FakeClock()
        kills: list[int] = []

        def kill(pid: int, sig: int) -> None:
            kills.append(sig)
            if sig == signal.SIGKILL:
                self._write_stat(pid, "Z")

        with self._stack(
            *self._clock_patches(clock),
            mock.patch.object(test_env.os, "kill", kill),
        ):
            test_env.cmd_stop()

        self.assertEqual(kills, [signal.SIGTERM, signal.SIGKILL])
        self.assertFalse(self.pid_file.exists(), "the canonical pointer is released")

    def test_stop_keeps_pid_only_state_republished_by_another_operation(self) -> None:
        self._write_stat(100, "S", starttime=1000)
        self._record_pid(100)
        clock = FakeClock()
        kills: list[int] = []

        def kill(pid: int, sig: int) -> None:
            kills.append(sig)
            if sig == signal.SIGTERM:
                self._record_pid(200)  # a newer (still pid-only) claim

        with self._stack(
            *self._clock_patches(clock),
            mock.patch.object(test_env.os, "kill", kill),
        ):
            test_env.cmd_stop()

        self.assertEqual(kills, [signal.SIGTERM], "no SIGKILL to the newer claim")
        self.assertEqual(self.pid_file.read_text().strip(), "200")

    def test_restart_clears_zombie_state_and_starts(self) -> None:
        self._write_stat(100, "Z")
        self._publish(100)
        self.lock_file.write_text("")
        self.build_info.write_text("{}")
        kills: list[int] = []
        starts: list = []
        with self._stack(
            mock.patch.object(
                test_env.os, "kill", lambda _pid, sig: kills.append(sig)
            ),
            self._popen(200, starts),
        ):
            test_env.cmd_restart(self._args())
        self.assertEqual(kills, [], "a zombie is not signalled")
        self.assertEqual(len(starts), 1)
        self.assertEqual(self.pid_file.read_text().strip(), "200")

    def test_restart_clears_stale_state_and_starts(self) -> None:
        self._publish(999999)
        starts: list = []
        with self._stack(self._no_ps(), self._popen(200, starts)):
            test_env.cmd_restart(self._args())
        self.assertEqual(len(starts), 1)
        self.assertEqual(self.pid_file.read_text().strip(), "200")

    def test_restart_without_pid_file_starts_and_clears_orphans(self) -> None:
        self.lock_file.write_text("")
        self.build_info.write_text("{}")
        starts: list = []
        with self._stack(
            mock.patch.object(test_env.os, "kill", side_effect=AssertionError("no kill")),
            self._popen(200, starts),
        ):
            test_env.cmd_restart(self._args())
        self.assertEqual(len(starts), 1)
        self.assertEqual(self.pid_file.read_text().strip(), "200")

    def test_restart_treats_a_vanished_process_as_stopped(self) -> None:
        # The process dies between the snapshot and the signal: the identity
        # recheck refuses to signal, and the restart claims a fresh instance.
        self._write_stat(100, "S", starttime=1000)
        self._publish(100)
        starts: list = []
        # The snapshot sees the old identity; by the time the signal path
        # rechecks it, the process is confirmed gone (no /proc entry, no ps).
        identity = test_env.ProcessIdentity(100, "proc-starttime:1000", "proc")
        captures = iter([identity, None])
        kill = mock.Mock()
        with self._stack(
            mock.patch.object(test_env, "_token_from_ps", lambda _pid: None),
            mock.patch.object(
                test_env, "_capture_identity", lambda _pid: next(captures, None)
            ),
            mock.patch.object(test_env, "_probe_identity", lambda _identity: None),
            mock.patch.object(test_env.os, "kill", kill),
            self._popen(200, starts),
        ):
            test_env.cmd_restart(self._args())
        kill.assert_not_called()
        self.assertEqual(len(starts), 1)
        self.assertEqual(self.pid_file.read_text().strip(), "200")


if __name__ == "__main__":
    unittest.main()
