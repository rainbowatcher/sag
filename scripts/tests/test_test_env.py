#!/usr/bin/env python3
"""`scripts/test-env.py` 单测：进程身份、所有权守卫与 stop/restart 生命周期。

覆盖范围（不启动真进程、不发真信号、不碰仓库内 `.test-env/`）:
  - `_capture_identity` / `_probe_identity`：Linux `/proc` start-time、僵尸、
    `ps` 便携回退、来源钉死、探针失败（`ProbeUnavailable`）与确认退出的区分
  - 持久身份：pid 文件保持裸数字，身份记录在 `lock`（claim / 完整记录）、
    严格解析、原子发布、发布期探针重试与失败即不发布
  - 握手：exec shim 等 pipe 字节后同 pid `execv`（真实进程）、EOF 不启动、
    发布异常回收 shim、确认不到回收即保态
  - `_classify_state`：absent / ours / gone / legacy / unknown / invalid 矩阵
  - `_ownership_guard`：短临界区、跨 drain 等待释放
  - `start`：活实例拒绝、僵尸 + 既有 lock 的整组清理、孤立 lock、非法状态
  - `stop`：5s SIGKILL 兜底、及时退出、PID 复用、状态被并发操作替换、
    持久身份在首个命令前即被复用 ⇒ 不发信号、只释放死 claim；SIGKILL 后有界
    确认退出，超时 / 探针未知一律保态并非零退出
  - `restart`：无 deadline / 永不 SIGKILL、被并发 restart 取代则放弃、
    PID 复用不跟随、restart + stop + start 只留一个实例
  - procfs：`<pid>/stat` ENOENT 需 `kill(pid, 0)` 佐证，来源不可信 / EPERM /
    存活一律为 unknown（不是退出）
  - 旧裸 PID 状态（有无 generation）：存活 / 未知一律拒绝并保态，确认退出才清理
  - `status`：持久身份展示、PID 复用报 DEAD、legacy 标记、非法状态 fail closed

两种跑法都要通:
  python3 scripts/tests/test_test_env.py -v
  python3 -m unittest discover -s scripts/tests -t scripts -p 'test_test_env.py' -v
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent
# Fake boot identity of the temp procfs: a persisted proc token is bound to the
# boot it was observed in, so tests must speak the same tag as `_token_from_stat`.
FAKE_BOOT_ID = "11111111-2222-3333-4444-555555555555"


def _proc_token(starttime: int = 1000, boot: str = FAKE_BOOT_ID) -> str:
    """The `proc` token a trusted fake procfs produces for `starttime`."""
    return f"proc-starttime:boot:{boot}:{starttime}"
sys.path.insert(0, str(SCRIPTS_DIR))


def _load_module(name: str, filename: str):
    """Import a `scripts/` file (dashes / the plain name are not module names)."""
    path = SCRIPTS_DIR / filename
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


test_env = _load_module("test_env", "test-env.py")
# The exec shim is a real program too: its exit codes are part of the contract.
test_env_exec = _load_module("test_env_exec", "test_env_exec.py")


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
    """Stand-in for `subprocess.Popen`: the pid plus the reaping controls.

    `_abort_spawn` closes the handshake pipe and then waits for the child; a
    `reapable=False` fake never exits, even after `terminate()`, so the "cannot
    confirm the reaping" path can be exercised.
    """

    def __init__(self, pid: int, reapable: bool = True) -> None:
        self.pid = pid
        self.reapable = reapable
        self.wait_calls = 0
        self.terminate_calls = 0

    def terminate(self) -> None:
        self.terminate_calls += 1

    def wait(self, timeout=None) -> int:
        self.wait_calls += 1
        if not self.reapable:
            raise subprocess.TimeoutExpired(cmd="fake-sag", timeout=timeout)
        return 0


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
        # A trusted procfs answers for ourselves; a missing `<pid>/stat` is then
        # "no such pid" (corroborated with kill(pid, 0)) rather than "no procfs".
        (self.proc_root / "self").mkdir()
        (self.proc_root / "self" / "stat").write_text("0 (self) S\n")
        # proc identities carry the boot they were observed in (a reboot can
        # reproduce both pid and start tick).
        boot_dir = self.proc_root / "sys" / "kernel" / "random"
        boot_dir.mkdir(parents=True)
        (boot_dir / "boot_id").write_text(f"{FAKE_BOOT_ID}\n")
        self.binary = root / "sag"
        self.binary.write_text("#!/bin/sh\n")
        self.config = root / "gateway.test.toml"
        self.config.write_text("")
        self.logs: list[str] = []
        self.child_read_fd: Optional[int] = None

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
            # Keep `status`'s log glob (and anything else path-derived) inside
            # the temp tree: the repo's own `.test-env/` must never be read.
            mock.patch.object(test_env, "PROJECT_ROOT", root),
            mock.patch.object(test_env, "log", log),
        ]
        for patcher in self._patches:
            patcher.start()

    def tearDown(self) -> None:
        for patcher in reversed(self._patches):
            patcher.stop()
        if self.child_read_fd is not None:
            with contextlib.suppress(OSError):
                os.close(self.child_read_fd)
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

    def _popen(
        self,
        pid: int,
        calls: list,
        clock: FakeClock | None = None,
        *,
        reapable: bool = True,
    ):
        """Intercept the spawn and record it as a live process.

        The fake also writes the new process's `/proc` entry, so follow-up
        identity checks see a running instance (and never fall through to the
        real `ps`, which shares the patched `subprocess.Popen`). The spawned
        `FakePopen` is kept on `self.spawned` so reaping assertions can inspect
        it (it is the *shim*, hence still unpublished when it is reaped).
        """

        def popen(argv, **_kwargs):
            # The real child inherits the handshake pipe's read end; the fake
            # keeps a copy so the launcher's write end has a reader (an
            # unread pipe would raise EPIPE on the ready byte).
            self.child_read_fd = os.dup(int(argv[2]))
            calls.append(clock.now if clock is not None else None)
            self._write_stat(pid, "S")
            self.spawned = FakePopen(pid, reapable=reapable)
            return self.spawned

        self.spawned = None
        return mock.patch.object(test_env.subprocess, "Popen", popen)

    def _no_ps(self):
        """`_token_from_ps` -> None (a dead pid when /proc has no entry)."""
        return mock.patch.object(test_env, "_token_from_ps", lambda _pid: None)

    def _publish(
        self,
        pid: int,
        generation: Optional[str] = None,
        *,
        token: Optional[str] = None,
        source: str = test_env.SOURCE_PROC,
    ) -> str:
        """Publish an instance the way the launcher does.

        The pid file stays a bare numeric pointer; the identity pinned at
        publication time (`source` + `token`) lives in the lock record, bound to
        the generation and the pid. Tests pass the generation explicitly wherever
        an assertion depends on it, so nothing depends on inode or timestamp
        allocation. `token` defaults to the token for `starttime=1000`, which is
        what `_write_stat` writes by default.
        """
        generation = generation or f"gen-{pid}"
        token = token or _proc_token()
        self.pid_file.write_text(f"{pid}\n")
        self.lock_file.write_text(
            json.dumps(
                {
                    "v": test_env.LOCK_RECORD_VERSION,
                    "generation": generation,
                    "pid": pid,
                    "source": source,
                    "token": token,
                },
                sort_keys=True,
            )
            + "\n"
        )
        return generation

    def _claim_publish(
        self, generation: str = "gen-claim", pid: Optional[int] = None
    ) -> None:
        """State from an interrupted publication: claim record, byte never sent."""
        if pid is not None:
            self.pid_file.write_text(f"{pid}\n")
        self.lock_file.write_text(
            json.dumps(
                {
                    "v": test_env.LOCK_RECORD_VERSION,
                    "generation": generation,
                    "pid": None,
                },
                sort_keys=True,
            )
            + "\n"
        )

    def _legacy_publish(self, pid: int, generation: Optional[str] = None) -> None:
        """State written before records existed: numeric pointer, no identity."""
        self.pid_file.write_text(f"{pid}\n")
        if generation is not None:
            self.lock_file.write_text(generation)

    def _pid_pointer(self) -> Optional[int]:
        """The numeric pid the canonical pointer records (first line)."""
        try:
            return int(self.pid_file.read_text().splitlines()[0].strip())
        except (OSError, IndexError, ValueError):
            return None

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
            test_env.ProcessIdentity(4321, _proc_token(4242), "proc"),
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
            self.assertEqual(test_env._probe_identity(identity), _proc_token())

    # ── wait scoped to the observed incarnation ───────────────────────────

    def test_wait_for_exit_detects_pid_reuse_immediately(self) -> None:
        self._write_stat(4321, "S", starttime=1000)
        identity = test_env.ProcessIdentity(4321, _proc_token())
        # The old process exits and the pid is handed to another incarnation.
        self._write_stat(4321, "S", starttime=2000)
        # No clock patch: only an immediate identity mismatch can return here.
        self.assertTrue(test_env._wait_for_exit(identity, deadline=None))

    def test_wait_for_exit_returns_false_at_the_deadline(self) -> None:
        self._write_stat(4321, "S", starttime=1000)
        identity = test_env.ProcessIdentity(4321, _proc_token())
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
        identity = test_env.ProcessIdentity(4321, _proc_token())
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
        identity = test_env.ProcessIdentity(4321, _proc_token())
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
        self.assertEqual(self._pid_pointer(), 100)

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
        self.assertEqual(self._pid_pointer(), 200)
        self.assertTrue(self.lock_file.exists(), "the new instance owns the lock")
        self.assertNotEqual(
            test_env._state_generation(),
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
        self.assertEqual(self._pid_pointer(), 200)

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
            test_env.ProcessIdentity(100, _proc_token()), "gen-1"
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
            test_env.ProcessIdentity(100, _proc_token()), ""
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
            self._pid_pointer(),
            200,
            "the newer instance's ownership must survive",
        )

    def test_stop_does_not_signal_when_identity_changed_before_sigterm(self) -> None:
        # Between the snapshot and the signal the number is reused (the exact
        # TOCTOU the guard narrows): the recheck must refuse to signal.
        self._write_stat(100, "S", starttime=2000)
        self._publish(100)
        stale = test_env.ObservedInstance(
            test_env.ProcessIdentity(100, _proc_token()),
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
        self.assertEqual(self._pid_pointer(), 200)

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
        self.assertEqual(self._pid_pointer(), 200)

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
        self.assertEqual(self._pid_pointer(), 200)

    def test_restart_then_emergency_stop_then_start_leaves_one_instance(
        self,
    ) -> None:
        # `restart` is draining; the operator runs the documented emergency
        # `stop` (SIGKILL), which releases the state. The restart then brings
        # one fresh instance up, and a later `start` correctly refuses.
        self._write_stat(100, "S")
        self._publish(100)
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
            self.assertEqual(self._pid_pointer(), 200)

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
        self.assertEqual(self._pid_pointer(), 100)
        self.assertEqual(test_env._state_generation(), "gen-1")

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
            if calls["n"] <= 2:
                # 1: snapshot verification, 2: SIGTERM precheck.
                return identity.token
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
        self.assertEqual(self._pid_pointer(), 100)
        self.assertEqual(test_env._state_generation(), "gen-1")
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
        row = "S Mon Dec 14 02:22:05 2026\n"
        self._publish(
            100,
            "gen-1",
            source="ps",
            # `ps -o stat= -o lstart=` → the token keeps only the lstart field.
            token="ps-starttime:Mon Dec 14 02:22:05 2026",
        )
        clock = FakeClock()
        results = iter(
            [
                self._ps(0, row),  # snapshot verification
                self._ps(0, row),  # SIGTERM precheck
                self._ps(-9),  # ps child killed: no verdict
                self._ps(0, row),  # still the same incarnation
                self._ps(1),  # no rows: candidate absence
                self._ps(0, row),  # publication identity of PID 200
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
                self.assertEqual(self._pid_pointer(), 100)
                self.assertEqual(test_env._state_generation(), "gen-1")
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
        self.assertEqual(
            len(calls), 6, "the killed ps must not end the drain (one row per probe)"
        )
        self.assertEqual(signals, [signal.SIGTERM])
        self.assertTrue(probes, "absence must be corroborated with kill(pid, 0)")
        self.assertEqual(len(starts), 1)
        self.assertEqual(self._pid_pointer(), 200)
        self.assertNotEqual(test_env._state_generation(), "gen-1")

    def test_restart_recovers_when_the_drain_probe_comes_back(self) -> None:
        # Transient probe failures during the drain: the wait retries, sees the
        # process alive again, and only starts after a confirmed exit.
        self._write_stat(100, "S", starttime=1000)
        self._publish(100, "gen-1")
        clock = FakeClock()
        starts: list[float] = []
        # 1st: snapshot verification, 2nd: SIGTERM precheck, then the drain.
        outcomes = iter(["alive", "alive", "error", "error", "alive", "exit"])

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
        self.assertEqual(self._pid_pointer(), 200)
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
            if calls["n"] <= 2:
                # 1: snapshot verification, 2: SIGTERM precheck.
                return identity.token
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
        self.assertEqual(self._pid_pointer(), 100)
        self.assertEqual(test_env._state_generation(), "gen-1")

    def test_start_fails_closed_when_liveness_is_unknown(self) -> None:
        self._write_stat(100, "S", starttime=1000)
        self._publish(100, "gen-1")
        calls: list = []
        with self._stack(
            mock.patch.object(
                test_env,
                "_probe_identity",
                side_effect=test_env.ProbeUnavailable("cannot read /proc/100/stat"),
            ),
            self._popen(200, calls),
        ):
            with self.assertRaises(SystemExit) as ctx:
                test_env.cmd_start(self._args())

        self.assertEqual(ctx.exception.code, 1)
        self.assertEqual(calls, [], "a live instance's state is never cleared blind")
        self.assertEqual(self._pid_pointer(), 100)
        self.assertEqual(test_env._state_generation(), "gen-1")

    # ── legacy (identity-less) state: never signalled, never adopted ──────

    def test_stop_refuses_a_live_legacy_pointer_without_a_generation(self) -> None:
        # A bare pointer records no identity, so the live pid may be a reused
        # number. It must never be signalled, adopted or cleared: exit 1 and ask
        # the operator to verify by hand.
        self._write_stat(100, "S", starttime=1000)
        self._record_pid(100)  # no lock marker either: legacy / partial claim
        kill = mock.Mock()
        with self._stack(mock.patch.object(test_env.os, "kill", kill)):
            with self.assertRaises(SystemExit) as ctx:
                test_env.cmd_stop()
        self.assertEqual(ctx.exception.code, 1)
        kill.assert_not_called()
        self.assertEqual(self._pid_pointer(), 100, "the pointer is kept")
        self.assertTrue(any("verify" in msg for msg in self.logs), self.logs)

    def test_stop_refuses_a_live_legacy_pointer_even_with_a_generation(self) -> None:
        # A generation does not make a pointer verifiable: identity is what must
        # be recorded, and its absence refuses the operation either way.
        self._write_stat(100, "S", starttime=1000)
        self._legacy_publish(100, "gen-1")
        kill = mock.Mock()
        with self._stack(mock.patch.object(test_env.os, "kill", kill)):
            with self.assertRaises(SystemExit) as ctx:
                test_env.cmd_stop()
        self.assertEqual(ctx.exception.code, 1)
        kill.assert_not_called()
        self.assertEqual(self._pid_pointer(), 100)
        self.assertEqual(test_env._state_generation(), "gen-1")

    def test_stop_refuses_a_legacy_pointer_when_liveness_is_unknown(self) -> None:
        self._record_pid(100)
        with self._stack(
            mock.patch.object(
                test_env,
                "_capture_identity",
                side_effect=test_env.ProbeUnavailable("ps: cannot fork"),
            ),
            mock.patch.object(
                test_env.os,
                "kill",
                side_effect=AssertionError("unknown must never signal"),
            ),
        ):
            with self.assertRaises(SystemExit) as ctx:
                test_env.cmd_stop()
        self.assertEqual(ctx.exception.code, 1)
        self.assertEqual(self._pid_pointer(), 100)

    def test_stop_releases_legacy_state_only_after_a_confirmed_exit(self) -> None:
        # A zombie / absent pid IS a confirmed exit, so the dead claim can be
        # released without ever signalling anything.
        self._write_stat(100, "Z")
        self._record_pid(100)
        kill = mock.Mock()
        with self._stack(mock.patch.object(test_env.os, "kill", kill)):
            test_env.cmd_stop()
        kill.assert_not_called()
        self.assertFalse(self.pid_file.exists(), "the dead claim is released")

    def test_restart_refuses_a_live_legacy_pointer(self) -> None:
        self._write_stat(100, "S", starttime=1000)
        self._legacy_publish(100, "gen-1")
        kill = mock.Mock()
        starts: list = []
        with self._stack(
            mock.patch.object(test_env.os, "kill", kill),
            self._popen(200, starts),
        ):
            with self.assertRaises(SystemExit) as ctx:
                test_env.cmd_restart(self._args())
        self.assertEqual(ctx.exception.code, 1)
        kill.assert_not_called()
        self.assertEqual(starts, [], "no replacement over an unverifiable instance")
        self.assertEqual(self._pid_pointer(), 100)
        self.assertEqual(test_env._state_generation(), "gen-1")

    def test_start_refuses_a_live_legacy_pointer(self) -> None:
        # `start` never signals, but clearing the pointer would start a second
        # instance behind a live (possibly reused) pid: fail closed instead.
        self._write_stat(100, "S", starttime=1000)
        self._legacy_publish(100, "gen-1")
        calls: list = []
        with self._stack(self._popen(200, calls)):
            with self.assertRaises(SystemExit) as ctx:
                test_env.cmd_start(self._args())
        self.assertEqual(ctx.exception.code, 1)
        self.assertEqual(calls, [], "no instance is spawned")
        self.assertEqual(self._pid_pointer(), 100)
        self.assertEqual(test_env._state_generation(), "gen-1")

    def test_restart_clears_zombie_state_and_starts(self) -> None:
        self._write_stat(100, "Z")
        self._publish(100)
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
        self.assertEqual(self._pid_pointer(), 200)

    def test_restart_clears_stale_state_and_starts(self) -> None:
        self._publish(999999)
        starts: list = []
        with self._stack(
            self._no_ps(),
            mock.patch.object(
                test_env.os, "kill", side_effect=ProcessLookupError
            ),
            self._popen(200, starts),
        ):
            test_env.cmd_restart(self._args())
        self.assertEqual(len(starts), 1)
        self.assertEqual(self._pid_pointer(), 200)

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
        self.assertEqual(self._pid_pointer(), 200)

    def test_restart_treats_a_vanished_process_as_stopped(self) -> None:
        # The recorded incarnation is already gone when the snapshot is verified:
        # the dead claim is released, nothing is signalled, and a fresh instance
        # is published with its own identity.
        self._publish(100)
        starts: list = []
        kill = mock.Mock()
        with self._stack(
            mock.patch.object(test_env, "_probe_identity", lambda _identity: None),
            mock.patch.object(test_env.os, "kill", kill),
            self._popen(200, starts),
        ):
            test_env.cmd_restart(self._args())
        kill.assert_not_called()
        self.assertEqual(len(starts), 1)
        self.assertEqual(self._pid_pointer(), 200)
        record = test_env._read_lock_record()
        self.assertIsNotNone(record)
        self.assertIsNotNone(record.identity, "the replacement carries its identity")
        self.assertEqual(record.pid, 200)

    # ── the pid pointer stays numeric, the record lives in `lock` ──────────

    def test_parse_pid_number_accepts_a_bare_number(self) -> None:
        self.assertEqual(test_env._parse_pid_number("100\n"), 100)
        # Same shape an older launcher / `kill $(cat .test-env/pid)` expects.
        self.assertEqual(test_env._parse_pid_number(" 42 "), 42)

    def test_parse_pid_number_rejects_junk(self) -> None:
        cases = {
            "empty": ("\n\n", "empty"),
            "not a number": ("garbage\n", "not a bare number"),
            "non-positive": ("-5\n", "not positive"),
            "two lines": ("100\nproc\n", "not a bare number"),
        }
        for name, (text, expected) in cases.items():
            with self.subTest(case=name):
                with self.assertRaises(test_env.StateInvalid) as ctx:
                    test_env._parse_pid_number(text)
                self.assertIn(expected, str(ctx.exception))

    def test_write_pid_number_leaves_a_bare_number_and_no_temp(self) -> None:
        self.pid_file.write_text("999\n")
        test_env._write_pid_number(200)
        self.assertEqual(self.pid_file.read_text(), "200\n")
        self.assertEqual(
            list(self.state_dir.glob(".pid.tmp.*")),
            [],
            "the temp file is renamed, never left behind",
        )

    def test_parse_lock_record_reads_a_legacy_bare_token(self) -> None:
        record = test_env._parse_lock_record("gen-legacy\n")
        self.assertEqual(record.generation, "gen-legacy")
        self.assertTrue(record.legacy, "pre-record marker: no identity")
        self.assertIsNone(record.pid)
        self.assertEqual(test_env._parse_lock_record("").generation, "")

    def test_parse_lock_record_reads_a_claim(self) -> None:
        record = test_env._parse_lock_record(
            '{"generation": "gen-1", "pid": null, "v": 2}'
        )
        self.assertEqual(record.generation, "gen-1")
        self.assertIsNone(record.pid, "claim: publication not completed")
        self.assertFalse(record.legacy)

    def test_parse_lock_record_reads_the_complete_record(self) -> None:
        record = test_env._parse_lock_record(
            '{"v": 2, "generation": "gen-1", "pid": 100, "source": "ps",'
            ' "token": "ps-starttime:Mon Dec 14 02:22:05 2026"}'
        )
        self.assertEqual(record.pid, 100)
        self.assertEqual(
            record.identity,
            test_env.ProcessIdentity(
                100, "ps-starttime:Mon Dec 14 02:22:05 2026", "ps"
            ),
        )

    def test_parse_lock_record_rejects_broken_records(self) -> None:
        cases = {
            "broken json": ('{"v": 2, "generation"', "not valid JSON"),
            "wrong version": ('{"v": 1, "generation": "g", "pid": null}', "version"),
            "no generation": ('{"v": 2, "pid": null}', "no generation"),
            "identity without pid": (
                '{"v": 2, "generation": "g", "pid": null, "source": "proc",'
                ' "token": "proc-starttime:boot:x:1"}',
                "without a pid",
            ),
            "bad pid": ('{"v": 2, "generation": "g", "pid": -1}', "positive integer"),
            "unknown source": (
                '{"v": 2, "generation": "g", "pid": 1, "source": "psutil",'
                ' "token": "proc-starttime:1"}',
                "unknown identity source",
            ),
            "wrong token prefix": (
                '{"v": 2, "generation": "g", "pid": 1, "source": "ps",'
                ' "token": "proc-starttime:1"}',
                "not a ps identity token",
            ),
            "unknown boot kind": (
                '{"v": 2, "generation": "g", "pid": 1, "source": "proc",'
                ' "token": "proc-starttime:bogus:1"}',
                "not a proc identity token",
            ),
            "pre-boot-aware token": (
                '{"v": 2, "generation": "g", "pid": 1, "source": "proc",'
                ' "token": "proc-starttime:1"}',
                "not a verifiable proc identity",
            ),
            "btime token": (
                '{"v": 2, "generation": "g", "pid": 1, "source": "proc",'
                ' "token": "proc-starttime:btime:1760000000:1"}',
                "not a verifiable proc identity",
            ),
        }
        for name, (text, expected) in cases.items():
            with self.subTest(case=name):
                with self.assertRaises(test_env.StateInvalid) as ctx:
                    test_env._parse_lock_record(text)
                self.assertIn(expected, str(ctx.exception))

    def test_write_publication_record_is_one_json_line(self) -> None:
        test_env._write_publication_record(
            test_env.PublicationRecord(
                "gen-1",
                200,
                test_env.ProcessIdentity(200, _proc_token(), "proc"),
            )
        )
        text = self.lock_file.read_text()
        self.assertTrue(text.endswith("\n"))
        self.assertEqual(text.count("\n"), 1, "one line: grep / tail friendly")
        data = json.loads(text)
        self.assertEqual(data["pid"], 200)
        self.assertEqual(data["token"], _proc_token())
        self.assertEqual(data["generation"], "gen-1")
        self.assertEqual(list(self.state_dir.glob(".lock.tmp.*")), [])

    def test_acquire_lock_writes_a_claim_and_returns_the_generation(self) -> None:
        generation = test_env._acquire_lock()
        self.assertTrue(generation)
        record = test_env._read_lock_record()
        self.assertEqual(record.generation, generation)
        self.assertIsNone(record.pid, "the identity is published after the spawn")
        self.assertFalse(record.legacy)

    # ── boot identity: a persisted proc token is bound to its boot ────────

    def test_classify_state_treats_a_previous_boot_as_gone(self) -> None:
        # Same pid *and* same start tick, but a different boot: the recorded
        # incarnation cannot exist any more, so it is gone — never "ours".
        self._write_stat(100, "S", starttime=1000)
        self._publish(100, "gen-1")
        boot_id = self.proc_root / "sys" / "kernel" / "random" / "boot_id"
        boot_id.write_text("99999999-8888-7777-6666-555555555555\n")

        self.assertEqual(test_env._classify_state().status, test_env.STATE_GONE)
        kill = mock.Mock()
        with self._stack(mock.patch.object(test_env.os, "kill", kill)):
            test_env.cmd_stop()
        kill.assert_not_called()
        self.assertFalse(self.pid_file.exists(), "the dead claim is released")

    def test_operation_rejects_a_pre_boot_aware_token(self) -> None:
        # A record published before boot tags existed cannot be verified (a
        # reboot can reproduce pid + tick), so it must fail closed, not compare.
        self._write_stat(100, "S", starttime=1000)
        self.pid_file.write_text("100\n")
        self.lock_file.write_text(
            json.dumps(
                {
                    "v": test_env.LOCK_RECORD_VERSION,
                    "generation": "gen-1",
                    "pid": 100,
                    "source": test_env.SOURCE_PROC,
                    "token": "proc-starttime:1000",
                },
                sort_keys=True,
            )
            + "\n"
        )
        kill = mock.Mock()
        with self._stack(mock.patch.object(test_env.os, "kill", kill)):
            with self.assertRaises(SystemExit) as ctx:
                test_env.cmd_stop()
        self.assertEqual(ctx.exception.code, 1)
        kill.assert_not_called()
        self.assertEqual(self._pid_pointer(), 100, "state kept")
        self.assertTrue(
            any("is not a verifiable proc identity" in msg for msg in self.logs),
            self.logs,
        )

    def test_capture_identity_requires_a_boot_identity(self) -> None:
        # No boot tag ⇒ a start-time token could match a process from an
        # earlier boot: unknown, never a token.
        (self.proc_root / "sys" / "kernel" / "random" / "boot_id").unlink()
        self._write_stat(4321, "S", starttime=1000)
        with self.assertRaises(test_env.ProbeUnavailable):
            test_env._capture_identity(4321)

    def test_proc_boot_identity_has_no_btime_fallback(self) -> None:
        # A fallback would be a *different* identity scheme: a temporarily
        # unreadable boot_id would silently switch schemes and the resulting
        # mismatch would read as "the gateway exited".
        (self.proc_root / "sys" / "kernel" / "random" / "boot_id").unlink()
        (self.proc_root / "stat").write_text("cpu 0 0 0\nbtime 1760000000\n")
        self._write_stat(4321, "S", starttime=1000)
        with self.assertRaises(test_env.ProbeUnavailable):
            test_env._capture_identity(4321)

    def test_boot_id_temporarily_unreadable_is_unknown_not_gone(self) -> None:
        # Same boot, same pid + tick: an unreadable boot_id must fail closed
        # (no signal, no cleanup), never be compared against another scheme.
        self._write_stat(100, "S", starttime=1000)
        self._publish(100, "gen-1")
        boot_dir = self.proc_root / "sys" / "kernel" / "random"
        boot_id = boot_dir / "boot_id"
        saved = boot_id.read_text()
        boot_id.unlink()
        kill = mock.Mock()
        with self._stack(mock.patch.object(test_env.os, "kill", kill)):
            with self.assertRaises(SystemExit) as ctx:
                test_env.cmd_stop()
        self.assertEqual(ctx.exception.code, 1)
        kill.assert_not_called()
        self.assertEqual(self._pid_pointer(), 100, "state kept")
        self.assertTrue(self.lock_file.exists(), "state kept")

        # …and once the boot_id is readable again the very same state is
        # addressable: nothing was lost by the transient probe failure.
        boot_id.write_text(saved)
        clock = FakeClock()
        kills: list[int] = []

        def kill_again(pid: int, sig: int) -> None:
            kills.append(sig)
            if sig == signal.SIGTERM:
                self._write_stat(pid, "Z")

        with self._stack(
            *self._clock_patches(clock),
            mock.patch.object(test_env.os, "kill", kill_again),
        ):
            test_env.cmd_stop()
        self.assertEqual(kills, [signal.SIGTERM])
        self.assertFalse(self.pid_file.exists(), "recovery releases the state")

    def test_btime_record_is_unverifiable(self) -> None:
        # A record published under the btime scheme cannot be verified here.
        self._write_stat(100, "S", starttime=1000)
        self.pid_file.write_text("100\n")
        self.lock_file.write_text(
            json.dumps(
                {
                    "v": test_env.LOCK_RECORD_VERSION,
                    "generation": "gen-1",
                    "pid": 100,
                    "source": test_env.SOURCE_PROC,
                    "token": "proc-starttime:btime:1760000000:1000",
                },
                sort_keys=True,
            )
            + "\n"
        )
        kill = mock.Mock()
        with self._stack(mock.patch.object(test_env.os, "kill", kill)):
            with self.assertRaises(SystemExit) as ctx:
                test_env.cmd_stop()
        self.assertEqual(ctx.exception.code, 1)
        kill.assert_not_called()
        self.assertEqual(self._pid_pointer(), 100, "state kept")

    # ── classification matrix ─────────────────────────────────────────────

    def test_classify_state_matrix(self) -> None:
        with self.subTest(case="absent"):
            self.assertEqual(test_env._classify_state().status, test_env.STATE_ABSENT)

        with self.subTest(case="invalid"):
            self.pid_file.write_text("not-a-pid\n")
            state = test_env._classify_state()
            self.assertEqual(state.status, test_env.STATE_INVALID)
            self.assertIn("not a bare number", state.detail)
            self.pid_file.unlink()

        with self.subTest(case="ours"):
            self._write_stat(100, "S", starttime=1000)
            self._publish(100)
            state = test_env._classify_state()
            self.assertEqual((state.status, state.pid), (test_env.STATE_OURS, 100))
            self.assertEqual(state.identity.token, _proc_token())

        with self.subTest(case="gone: the pid was reused"):
            self._write_stat(100, "S", starttime=2000)
            self.assertEqual(test_env._classify_state().status, test_env.STATE_GONE)

        with self.subTest(case="gone: zombie"):
            self._write_stat(100, "Z")
            self.assertEqual(test_env._classify_state().status, test_env.STATE_GONE)

        with self.subTest(case="unknown: the probe cannot answer"):
            self._write_stat(100, "S")
            with mock.patch.object(
                test_env,
                "_probe_identity",
                side_effect=test_env.ProbeUnavailable("ps: cannot fork"),
            ):
                state = test_env._classify_state()
            self.assertEqual(state.status, test_env.STATE_UNKNOWN)
            self.assertIn("cannot fork", state.detail)

        with self.subTest(case="legacy: alive but unverifiable"):
            self._legacy_publish(100, "gen-1")
            state = test_env._classify_state()
            self.assertEqual(state.status, test_env.STATE_LEGACY)
            self.assertIsNone(state.identity)

    def test_classify_pins_the_recorded_source(self) -> None:
        # The record says `ps`: a now-available procfs must not be consulted
        # (its token would compare unequal and read as a spurious exit).
        self._publish(
            100,
            source=test_env.SOURCE_PS,
            token="ps-starttime:Mon Dec 14 02:22:05 2026",
        )
        completed = self._ps(0, "S Mon Dec 14 02:22:05 2026\n")
        with self._stack(
            mock.patch.object(test_env.subprocess, "run", return_value=completed),
            mock.patch.object(
                test_env,
                "_token_from_stat",
                side_effect=AssertionError("the pinned source is ps"),
            ),
        ):
            state = test_env._classify_state()
        self.assertEqual(state.status, test_env.STATE_OURS)
        self.assertEqual(state.identity.source, test_env.SOURCE_PS)

    def test_verified_record_is_never_re_captured(self) -> None:
        # A verified record is addressed by its own identity, never by a fresh
        # capture (which would bless whatever currently wears the number).
        self._write_stat(100, "S", starttime=1000)
        self._publish(100)
        kills: list[int] = []

        def kill(pid: int, sig: int) -> None:
            kills.append(sig)
            if sig == signal.SIGTERM:
                self._write_stat(pid, "Z")

        with self._stack(
            mock.patch.object(
                test_env,
                "_capture_identity",
                side_effect=AssertionError("a verified record must not be re-captured"),
            ),
            mock.patch.object(test_env.os, "kill", kill),
        ):
            test_env.cmd_stop()
        self.assertEqual(kills, [signal.SIGTERM])
        self.assertFalse(self.pid_file.exists())

    def test_stop_does_not_signal_a_pid_reused_before_the_first_operation(self) -> None:
        # The regression this feature closes: the persisted identity is compared
        # before anything is sent, so a number reused after the gateway exited
        # is never signalled — not even by the first `stop` after a publication.
        self._write_stat(100, "S", starttime=1000)
        self._publish(100)  # identity recorded at publication time
        self._write_stat(100, "S", starttime=2000)  # the number was reused
        kill = mock.Mock()
        with self._stack(mock.patch.object(test_env.os, "kill", kill)):
            test_env.cmd_stop()
        kill.assert_not_called()
        self.assertFalse(self.pid_file.exists(), "the dead claim is released")
        self.assertFalse(self.lock_file.exists())
        self.assertTrue(any("not running" in msg for msg in self.logs), self.logs)

    def test_restart_republishes_when_the_recorded_pid_was_reused(self) -> None:
        self._write_stat(100, "S", starttime=1000)
        self._publish(100, "gen-1")
        self._write_stat(100, "S", starttime=2000)  # reused: our instance exited
        kill = mock.Mock()
        starts: list = []
        with self._stack(
            mock.patch.object(test_env.os, "kill", kill),
            self._popen(200, starts),
        ):
            test_env.cmd_restart(self._args())
        kill.assert_not_called()
        self.assertEqual(len(starts), 1, "the dead claim is replaced")
        self.assertEqual(self._pid_pointer(), 200)
        self.assertNotEqual(test_env._state_generation(), "gen-1")

    # ── publication: identity is recorded atomically or not at all ────────

    def test_start_publishes_the_instance_identity(self) -> None:
        calls: list = []
        released: list[int] = []
        with self._stack(
            self._popen(200, calls),
            mock.patch.object(test_env, "_release_child", released.append),
        ):
            test_env.cmd_start(self._args())
        record = test_env._read_lock_record()
        self.assertEqual(record.pid, 200)
        self.assertEqual(
            record.identity,
            test_env.ProcessIdentity(200, _proc_token(), test_env.SOURCE_PROC),
        )
        # The pointer stays a bare number (older readers keep working) and the
        # identity lives in the lock record, bound to generation + pid.
        self.assertEqual(self.pid_file.read_text(), "200\n")
        self.assertEqual(
            record.generation,
            test_env._state_generation(),
        )
        self.assertEqual(len(released), 1, "execution is released exactly once")
        self.assertEqual(list(self.state_dir.glob(".pid.tmp.*")), [])
        self.assertEqual(list(self.state_dir.glob(".lock.tmp.*")), [])

    def test_start_releases_execution_only_after_publication(self) -> None:
        # The ready byte is the LAST step: while the shim is held back, the
        # whole state a later command needs must already be on disk.
        seen: list[tuple] = []

        def release(write_fd: int) -> None:
            seen.append(
                (
                    self.pid_file.read_text(),
                    test_env._read_lock_record(),
                    self.build_info.exists(),
                )
            )
            os.write(write_fd, test_env.HANDSHAKE_BYTE)

        with self._stack(
            self._popen(200, []),
            mock.patch.object(test_env, "_release_child", release),
        ):
            test_env.cmd_start(self._args())

        (pointer, record, has_info) = seen[0]
        self.assertEqual(pointer, "200\n")
        self.assertEqual(record.pid, 200)
        self.assertIsNotNone(record.identity)
        self.assertTrue(has_info, "build-info is published before the release")

    def test_start_retries_a_transient_identity_probe_failure(self) -> None:
        identity = test_env.ProcessIdentity(200, _proc_token())
        with self._stack(
            mock.patch.object(
                test_env,
                "_capture_identity",
                side_effect=[
                    test_env.ProbeUnavailable("cannot read /proc/200/stat"),
                    identity,
                ],
            ),
            mock.patch.object(test_env.time, "sleep", lambda _secs: None),
            self._popen(200, []),
        ):
            test_env.cmd_start(self._args())
        self.assertEqual(test_env._read_lock_record().identity, identity)

    def test_start_fails_closed_when_the_identity_cannot_be_captured(self) -> None:
        with self._stack(
            mock.patch.object(
                test_env,
                "_capture_identity",
                side_effect=test_env.ProbeUnavailable("cannot read /proc/200/stat"),
            ),
            mock.patch.object(test_env.time, "sleep", lambda _secs: None),
            self._popen(200, []),
        ):
            with self.assertRaises(SystemExit) as ctx:
                test_env.cmd_start(self._args())
        self.assertEqual(ctx.exception.code, 1)
        self.assertFalse(
            self.pid_file.exists(), "an unverifiable pointer is never published"
        )
        self.assertFalse(self.lock_file.exists())
        self.assertFalse(self.build_info.exists())

    def test_start_does_not_publish_a_child_that_already_exited(self) -> None:
        with self._stack(
            mock.patch.object(test_env, "_capture_identity", lambda _pid: None),
            self._popen(200, []),
        ):
            with self.assertRaises(SystemExit) as ctx:
                test_env.cmd_start(self._args())
        self.assertEqual(ctx.exception.code, 1)
        self.assertFalse(self.pid_file.exists())

    # ── invalid state: fail closed everywhere ─────────────────────────────

    def test_stop_fails_closed_on_an_invalid_record(self) -> None:
        self.lock_file.write_text("gen-1")
        self.pid_file.write_text("100\nproc\nnot-a-proc-token\n")
        kill = mock.Mock()
        with self._stack(mock.patch.object(test_env.os, "kill", kill)):
            with self.assertRaises(SystemExit) as ctx:
                test_env.cmd_stop()
        self.assertEqual(ctx.exception.code, 1)
        kill.assert_not_called()
        self.assertEqual(self.pid_file.read_text(), "100\nproc\nnot-a-proc-token\n")
        self.assertEqual(test_env._state_generation(), "gen-1")

    def test_start_fails_closed_on_an_invalid_record(self) -> None:
        self.lock_file.write_text("gen-1")
        self.pid_file.write_text("garbage\n")
        calls: list = []
        with self._stack(self._popen(200, calls)):
            with self.assertRaises(SystemExit) as ctx:
                test_env.cmd_start(self._args())
        self.assertEqual(ctx.exception.code, 1)
        self.assertEqual(calls, [])
        self.assertEqual(self.pid_file.read_text(), "garbage\n")
        self.assertEqual(test_env._state_generation(), "gen-1")

    def test_restart_fails_closed_on_an_invalid_record(self) -> None:
        self.lock_file.write_text("gen-1")
        self.pid_file.write_text("garbage\n")
        kill = mock.Mock()
        starts: list = []
        with self._stack(
            mock.patch.object(test_env.os, "kill", kill),
            self._popen(200, starts),
        ):
            with self.assertRaises(SystemExit) as ctx:
                test_env.cmd_restart(self._args())
        self.assertEqual(ctx.exception.code, 1)
        kill.assert_not_called()
        self.assertEqual(starts, [])
        self.assertEqual(self.pid_file.read_text(), "garbage\n")
        self.assertEqual(test_env._state_generation(), "gen-1")

    # ── status: report the recorded identity ──────────────────────────────

    def _status_output(self) -> str:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            test_env.cmd_status()
        return out.getvalue()

    def test_status_shows_the_recorded_identity(self) -> None:
        self._write_stat(100, "S", starttime=1000)
        self._publish(100, "gen-1")
        text = self._status_output()
        self.assertIn("PID:        100", text)
        self.assertIn("alive (identity verified)", text)
        self.assertIn(f"Identity:   {_proc_token()}  (proc)", text)

    def test_status_reports_a_reused_pid_as_dead(self) -> None:
        self._write_stat(100, "S", starttime=1000)
        self._publish(100, "gen-1")
        self._write_stat(100, "S", starttime=2000)
        text = self._status_output()
        self.assertIn("DEAD (recorded identity confirms it exited)", text)
        self.assertIn(_proc_token(), text, "the recorded identity is shown")

    def test_status_flags_legacy_state(self) -> None:
        self._write_stat(100, "S", starttime=1000)
        self._legacy_publish(100, "gen-1")
        text = self._status_output()
        self.assertIn("no recorded identity", text)
        self.assertIn("not recorded", text)

    def test_status_fails_closed_on_an_invalid_record(self) -> None:
        self.pid_file.write_text("100\nproc\n")
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                test_env.cmd_status()
        self.assertEqual(ctx.exception.code, 1)
        self.assertTrue(any("corrupt test-env state" in msg for msg in self.logs), self.logs)

    # ── procfs: ENOENT is not an exit unless the kernel confirms it ────────

    def _wiped_procfs(self) -> None:
        """Make procfs unable to answer for ourselves (wiped / unmounted)."""
        (self.proc_root / "self" / "stat").unlink()

    def test_missing_stat_with_untrusted_procfs_is_unknown(self) -> None:
        self._wiped_procfs()
        kill = mock.Mock(side_effect=AssertionError("no kernel probe"))
        with self._stack(mock.patch.object(test_env.os, "kill", kill)):
            with self.assertRaises(test_env.ProbeUnavailable):
                test_env._capture_identity(4321)
        kill.assert_not_called()

    def test_missing_stat_confirms_absence_via_kernel(self) -> None:
        with self._stack(
            mock.patch.object(test_env.os, "kill", side_effect=ProcessLookupError)
        ):
            self.assertIsNone(test_env._capture_identity(4321))

    def test_missing_stat_with_a_live_pid_is_unknown(self) -> None:
        # procfs cannot see it, the kernel can: unknown, never "gone".
        with self._stack(mock.patch.object(test_env.os, "kill", return_value=None)):
            with self.assertRaises(test_env.ProbeUnavailable):
                test_env._capture_identity(4321)

    def test_missing_stat_with_eperm_is_unknown(self) -> None:
        with self._stack(
            mock.patch.object(
                test_env.os,
                "kill",
                side_effect=PermissionError(1, "Operation not permitted"),
            )
        ):
            with self.assertRaises(test_env.ProbeUnavailable):
                test_env._capture_identity(4321)

    def test_missing_stat_non_positive_pid_is_unknown_without_a_probe(self) -> None:
        with self._stack(
            mock.patch.object(
                test_env.os,
                "kill",
                side_effect=AssertionError("kill(0, 0) must never run"),
            )
        ):
            with self.assertRaises(test_env.ProbeUnavailable):
                test_env._capture_identity(0)

    # ── SIGKILL: bounded confirmation before releasing the claim ──────────

    def test_stop_confirms_a_delayed_exit_after_sigkill(self) -> None:
        # SIGKILL is uninterceptible but the kernel still reaps: a corpse that
        # takes a couple of polls to appear must still release the claim.
        self._write_stat(100, "S", starttime=1000)
        self._publish(100, "gen-1")
        clock = FakeClock()
        kills: list[int] = []
        state = {"killed": False, "polls": 0}

        def probe(_identity):
            if not state["killed"]:
                return _proc_token()
            state["polls"] += 1
            return None if state["polls"] >= 3 else _proc_token()

        def kill(_pid: int, sig: int) -> None:
            kills.append(sig)
            if sig == signal.SIGKILL:
                state["killed"] = True

        with self._stack(
            *self._clock_patches(clock),
            mock.patch.object(test_env, "_probe_identity", probe),
            mock.patch.object(test_env.os, "kill", kill),
        ):
            test_env.cmd_stop()

        self.assertEqual(kills, [signal.SIGTERM, signal.SIGKILL])
        self.assertFalse(self.pid_file.exists(), "a confirmed exit releases the claim")
        self.assertGreaterEqual(clock.now, test_env.SIGTERM_GRACE_SECS)
        self.assertTrue(any("stopped" in msg for msg in self.logs), self.logs)

    def test_stop_keeps_state_when_sigkill_does_not_kill(self) -> None:
        self._write_stat(100, "S", starttime=1000)
        self._publish(100, "gen-1")
        clock = FakeClock()
        kills: list[int] = []

        with self._stack(
            *self._clock_patches(clock),
            mock.patch.object(test_env, "_probe_identity", lambda _i: _proc_token()),
            mock.patch.object(
                test_env.os, "kill", lambda _pid, sig: kills.append(sig)
            ),
        ):
            with self.assertRaises(SystemExit) as ctx:
                test_env.cmd_stop()

        self.assertEqual(ctx.exception.code, 1)
        self.assertEqual(kills, [signal.SIGTERM, signal.SIGKILL])
        self.assertEqual(self._pid_pointer(), 100, "state is kept")
        self.assertEqual(test_env._state_generation(), "gen-1")
        self.assertFalse(any("stopped" in msg for msg in self.logs), self.logs)

    def test_stop_keeps_state_when_the_confirm_probe_is_unavailable(self) -> None:
        self._write_stat(100, "S", starttime=1000)
        self._publish(100, "gen-1")
        clock = FakeClock()
        kills: list[int] = []
        health = {"probe": True}

        def probe(identity):
            if not health["probe"]:
                raise test_env.ProbeUnavailable("procfs vanished")
            return identity.token

        def kill(_pid: int, sig: int) -> None:
            kills.append(sig)
            if sig == signal.SIGKILL:
                health["probe"] = False  # the source dies right after SIGKILL

        with self._stack(
            *self._clock_patches(clock),
            mock.patch.object(test_env, "_probe_identity", probe),
            mock.patch.object(test_env.os, "kill", kill),
        ):
            with self.assertRaises(SystemExit) as ctx:
                test_env.cmd_stop()

        self.assertEqual(ctx.exception.code, 1)
        self.assertEqual(kills, [signal.SIGTERM, signal.SIGKILL])
        self.assertEqual(self._pid_pointer(), 100)
        self.assertEqual(test_env._state_generation(), "gen-1")

    # ── spawn protocol: publish first, release execution second ───────────

    def test_publication_failure_reaps_the_shim_and_clears_the_claim(self) -> None:
        def boom(*_args, **_kwargs):
            raise OSError("disk full")

        with self._stack(
            self._popen(200, []),
            mock.patch.object(test_env, "_write_publication_record", boom),
        ):
            with self.assertRaises(OSError):
                test_env.cmd_start(self._args())

        # The ready byte was never sent, so the child was still the shim: it is
        # reaped (pipe EOF) before the claim disappears.
        self.assertGreaterEqual(self.spawned.wait_calls, 1)
        self.assertEqual(self.spawned.terminate_calls, 0, "EOF alone stops the shim")
        self.assertFalse(self.pid_file.exists())
        self.assertFalse(self.lock_file.exists())
        self.assertFalse(self.build_info.exists())

    def test_publication_failure_keeps_state_when_the_child_is_not_reaped(self) -> None:
        with self._stack(
            self._popen(200, [], reapable=False),
            mock.patch.object(
                test_env,
                "_capture_publication_identity",
                side_effect=test_env.ProbeUnavailable("cannot read /proc/200/stat"),
            ),
        ):
            with self.assertRaises(SystemExit) as ctx:
                test_env.cmd_start(self._args())

        self.assertEqual(ctx.exception.code, 1)
        self.assertEqual(self.spawned.terminate_calls, 1, "SIGTERM is the backstop")
        self.assertEqual(self.spawned.wait_calls, 2, "two bounded waits")
        # Unconfirmed reaping ⇒ the pointer + claim are kept so a later command
        # can verify the pid it could not verify now.
        self.assertEqual(self._pid_pointer(), 200, "the pointer is kept")
        self.assertTrue(self.lock_file.exists(), "state kept")
        self.assertTrue(
            any("could not be confirmed" in msg for msg in self.logs), self.logs
        )

        # The next command must not clear what it cannot verify: the recorded
        # pid is still alive here, so start / stop fail closed without spawning
        # or signalling.
        calls: list = []
        kill = mock.Mock()
        with self._stack(
            self._popen(300, calls),
            mock.patch.object(test_env.os, "kill", kill),
        ):
            with self.assertRaises(SystemExit) as next_start:
                test_env.cmd_start(self._args())
            self.assertEqual(next_start.exception.code, 1)
            with self.assertRaises(SystemExit) as next_stop:
                test_env.cmd_stop()
        self.assertEqual(next_stop.exception.code, 1)
        self.assertEqual(calls, [], "no instance over the unconfirmed child")
        kill.assert_not_called()
        self.assertEqual(self._pid_pointer(), 200, "state still kept")

    def test_capture_probe_failure_reaps_and_clears_when_confirmed(self) -> None:
        with self._stack(
            self._popen(200, []),
            mock.patch.object(
                test_env,
                "_capture_publication_identity",
                side_effect=test_env.ProbeUnavailable("cannot read /proc/200/stat"),
            ),
            mock.patch.object(test_env.time, "sleep", lambda _secs: None),
        ):
            with self.assertRaises(SystemExit) as ctx:
                test_env.cmd_start(self._args())

        self.assertEqual(ctx.exception.code, 1)
        self.assertGreaterEqual(self.spawned.wait_calls, 1)
        self.assertFalse(self.lock_file.exists(), "the reaped claim is cleared")
        self.assertFalse(self.pid_file.exists(), "nothing unverifiable was published")

    def test_unconfirmed_claim_keeps_state_and_is_never_signalled(self) -> None:
        # Interrupted publication with a recorded pointer: the process may be an
        # unreaped exec shim (no identity was recorded), so a later command may
        # only *verify absence* — it must not signal, clear or spawn.
        self._write_stat(100, "S", starttime=1000)
        self._claim_publish(pid=100)
        kill = mock.Mock()
        with self._stack(mock.patch.object(test_env.os, "kill", kill)):
            with self.assertRaises(SystemExit) as ctx:
                test_env.cmd_stop()
        self.assertEqual(ctx.exception.code, 1)
        kill.assert_not_called()
        self.assertEqual(self._pid_pointer(), 100, "state kept")
        self.assertTrue(self.lock_file.exists(), "unfinished claim kept")
        self.assertTrue(
            any("publication never completed" in msg for msg in self.logs), self.logs
        )

    def test_unconfirmed_claim_fails_closed_across_start_and_restart(self) -> None:
        # The unconfirmed shim stays recorded until its absence is confirmed: a
        # later `start` / `restart` must not clear it and spawn over it.
        self._write_stat(100, "S", starttime=1000)
        self._claim_publish(pid=100)
        calls: list = []
        kill = mock.Mock()
        with self._stack(
            self._popen(200, calls),
            mock.patch.object(test_env.os, "kill", kill),
        ):
            with self.assertRaises(SystemExit) as ctx:
                test_env.cmd_start(self._args())
            self.assertEqual(ctx.exception.code, 1)
            self.assertEqual(calls, [], "no instance over an unreaped shim")
            with self.assertRaises(SystemExit) as restart_ctx:
                test_env.cmd_restart(self._args())
        self.assertEqual(restart_ctx.exception.code, 1)
        kill.assert_not_called()
        self.assertEqual(self._pid_pointer(), 100)
        self.assertTrue(self.lock_file.exists())
        self.assertEqual(calls, [])

    def test_unconfirmed_claim_is_cleared_once_absence_is_confirmed(self) -> None:
        # A zombie / absent pid *is* a confirmed absence: the unfinished claim
        # can be released without ever signalling the shim.
        self._write_stat(100, "Z")
        self._claim_publish(pid=100)
        kill = mock.Mock()
        with self._stack(mock.patch.object(test_env.os, "kill", kill)):
            test_env.cmd_stop()
        kill.assert_not_called()
        self.assertFalse(self.pid_file.exists(), "the dead claim is released")
        self.assertFalse(self.lock_file.exists())

    def test_claim_without_a_pointer_fails_closed(self) -> None:
        # A pointer-less claim cannot prove "nothing was spawned" (the pointer
        # write itself may have failed after the spawn), so it is never cleared
        # on an assumption: every command fails closed and keeps it.
        self._claim_publish()
        calls: list = []
        kill = mock.Mock()
        with self._stack(
            self._popen(200, calls),
            mock.patch.object(test_env.os, "kill", kill),
        ):
            with self.assertRaises(SystemExit) as ctx:
                test_env.cmd_start(self._args())
            self.assertEqual(ctx.exception.code, 1)
            self.assertEqual(calls, [], "no instance over an unprovable claim")
            with self.assertRaises(SystemExit) as stop_ctx:
                test_env.cmd_stop()
            self.assertEqual(stop_ctx.exception.code, 1)
            with self.assertRaises(SystemExit) as restart_ctx:
                test_env.cmd_restart(self._args())
        self.assertEqual(restart_ctx.exception.code, 1, "restart fails closed too")
        kill.assert_not_called()
        self.assertTrue(self.lock_file.exists(), "the claim is kept")
        self.assertFalse(self.pid_file.exists())
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit) as status_ctx:
                test_env.cmd_status()
        self.assertEqual(status_ctx.exception.code, 1)
        self.assertTrue(
            any("without a pid pointer" in msg for msg in self.logs), self.logs
        )

    def test_pointer_write_failure_keeps_an_unverifiable_claim(self) -> None:
        # The spawn succeeded, the pointer write failed (ENOSPC), and the shim
        # could not be confirmed reaped: the claim is kept *without* a pointer,
        # and the next command must not treat it as "nothing ran".
        def enospc(_pid: int) -> None:
            raise OSError(28, "No space left on device")

        with self._stack(
            self._popen(200, [], reapable=False),
            mock.patch.object(test_env, "_write_pid_number", enospc),
        ):
            with self.assertRaises(OSError):
                test_env.cmd_start(self._args())

        self.assertFalse(self.pid_file.exists(), "no pointer could be written")
        self.assertTrue(self.lock_file.exists(), "the claim is kept")

        calls: list = []
        kill = mock.Mock()
        with self._stack(
            self._popen(300, calls),
            mock.patch.object(test_env.os, "kill", kill),
        ):
            with self.assertRaises(SystemExit) as ctx:
                test_env.cmd_stop()
        self.assertEqual(ctx.exception.code, 1, "fail closed, not 'nothing ran'")
        kill.assert_not_called()
        self.assertEqual(calls, [])
        self.assertTrue(self.lock_file.exists(), "still kept")

    def test_pointer_write_failure_clears_the_claim_once_reaping_is_confirmed(
        self,
    ) -> None:
        # The in-process abort *did* confirm the child's exit: that failure can
        # clean up after itself, pointer or not.
        with self._stack(
            self._popen(200, [], reapable=True),
            mock.patch.object(
                test_env,
                "_write_pid_number",
                side_effect=OSError(28, "No space left on device"),
            ),
        ):
            with self.assertRaises(OSError):
                test_env.cmd_start(self._args())

        self.assertGreaterEqual(self.spawned.wait_calls, 1, "the reap was confirmed")
        self.assertFalse(self.lock_file.exists(), "claim cleared")
        self.assertFalse(self.pid_file.exists())

    def test_dangling_record_fails_closed(self) -> None:
        # A complete record without the pointer cannot be acted on either way.
        self._write_stat(100, "S", starttime=1000)
        self._publish(100, "gen-1")
        self.pid_file.unlink()
        kill = mock.Mock()
        with self._stack(mock.patch.object(test_env.os, "kill", kill)):
            with self.assertRaises(SystemExit) as ctx:
                test_env.cmd_stop()
        self.assertEqual(ctx.exception.code, 1)
        kill.assert_not_called()
        self.assertEqual(test_env._state_generation(), "gen-1", "state kept")
        self.assertIn("complete publication record", " ".join(self.logs))


class RealShimHandshakeTest(unittest.TestCase):
    """Real, isolated processes: the publish-then-release contract end to end.

    A throwaway state dir plus a fake "sag" that writes a marker and sleeps, so
    the handshake can be observed from outside: nothing may run before the ready
    byte, the exec must keep the pid (identity stays valid), and a launcher that
    dies before the byte must leave no gateway behind.
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.root = root
        self.state_dir = root / "state"
        self.state_dir.mkdir()
        self.marker = root / "executed"
        self.binary = root / "fake-sag"
        self.binary.write_text(
            "#!/usr/bin/env python3\n"
            "import pathlib, time\n"
            f"pathlib.Path({str(self.marker)!r}).write_text('executed')\n"
            "time.sleep(60)\n"
        )
        self.binary.chmod(0o755)
        self.config = root / "gateway.test.toml"
        self.config.write_text("")
        self.pid = None
        self._patches = [
            mock.patch.object(test_env, "PROJECT_ROOT", root),
            mock.patch.object(test_env, "XDG_ROOT", root / "xdg"),
            mock.patch.object(test_env, "TEST_ENV_DIR", self.state_dir),
            mock.patch.object(test_env, "LOGS_DIR", self.state_dir / "logs"),
            mock.patch.object(test_env, "PID_FILE", self.state_dir / "pid"),
            mock.patch.object(test_env, "LOCK_FILE", self.state_dir / "lock"),
            mock.patch.object(test_env, "BUILD_INFO", self.state_dir / "build-info.json"),
            mock.patch.object(test_env, "STDERR_LOG", self.state_dir / "stderr.log"),
            mock.patch.object(test_env, "GUARD_FILE", self.state_dir / "guard"),
            # No procfs here (macOS / CI): the real `ps` source is exercised.
            mock.patch.object(test_env, "PROC_ROOT", root / "no-procfs"),
        ]
        for patcher in self._patches:
            patcher.start()

    def tearDown(self) -> None:
        if self.pid is not None:
            with contextlib.suppress(OSError):
                os.kill(self.pid, signal.SIGKILL)
            with contextlib.suppress(OSError, ChildProcessError):
                os.waitpid(self.pid, 0)
        for patcher in reversed(self._patches):
            patcher.stop()
        self._tmp.cleanup()

    @staticmethod
    def _stack(*patchers) -> contextlib.ExitStack:
        stack = contextlib.ExitStack()
        for patcher in patchers:
            stack.enter_context(patcher)
        return stack

    def _wait_until(self, predicate, reason: str) -> None:
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.02)
        self.fail(f"timed out waiting for: {reason}")

    def test_release_execs_the_binary_in_the_same_pid(self) -> None:
        spawned: list = []
        real_popen = subprocess.Popen

        def recording_popen(*args, **kwargs):
            proc = real_popen(*args, **kwargs)
            spawned.append(proc)
            return proc

        with mock.patch.object(test_env.subprocess, "Popen", recording_popen):
            with test_env._ownership_guard():
                test_env._start_locked(self.binary, self.config)

        self.pid = int((self.state_dir / "pid").read_text().strip())
        self._wait_until(self.marker.exists, "the exec shim never got released")

        record = test_env._read_lock_record()
        self.assertEqual(record.pid, self.pid)
        self.assertEqual(
            test_env._probe_identity(record.identity),
            record.identity.token,
            "an exec must not change the pid's incarnation",
        )

        test_env.cmd_stop()
        self.assertFalse((self.state_dir / "pid").exists(), "the claim is released")
        self.assertFalse((self.state_dir / "lock").exists())
        # Reap the (now exited) child so the Popen object does not linger.
        spawned[0].wait(timeout=15)

    def test_broken_stdout_after_the_ready_byte_keeps_the_gateway(self) -> None:
        # The ready byte is the irreversible commit point: a stdout that dies
        # right after it (closed pipe on `flush`) must not reap the now-running
        # gateway or clear its published state.
        spawned: list = []
        real_popen = subprocess.Popen
        real_log = test_env.log
        fired: list[str] = []

        def recording_popen(*args, **kwargs):
            proc = real_popen(*args, **kwargs)
            spawned.append(proc)
            return proc

        def log(tag, msg):
            if msg.startswith("test-env launched"):
                fired.append(tag)
                raise BrokenPipeError(32, "Broken pipe")
            real_log(tag, msg)

        with self._stack(
            mock.patch.object(test_env.subprocess, "Popen", recording_popen),
            mock.patch.object(test_env, "log", log),
        ):
            with test_env._ownership_guard():
                test_env._start_locked(self.binary, self.config)

        self.assertTrue(fired, "the post-commit logging path ran")
        self.pid = int((self.state_dir / "pid").read_text().strip())
        self._wait_until(self.marker.exists, "the gateway should be running")
        record = test_env._read_lock_record()
        self.assertEqual(record.pid, self.pid, "publication survived the failure")
        self.assertEqual(
            test_env._probe_identity(record.identity),
            record.identity.token,
            "the running gateway was never reaped",
        )

        test_env.cmd_stop()
        spawned[0].wait(timeout=15)
        self.assertFalse((self.state_dir / "pid").exists(), "stop still works")

    def test_real_broken_stdout_keeps_a_committed_start_at_exit_zero(self) -> None:
        # A closed stdout pipe must not turn a committed start into exit 120
        # (Python's failed exit-time flush). Real subprocess, real pipe: the
        # reader is closed before the launcher writes anything.
        runner = self.root / "runner.py"
        runner.write_text(
            "import importlib.util, pathlib, sys, time\n"
            "spec = importlib.util.spec_from_file_location('test_env', sys.argv[1])\n"
            "m = importlib.util.module_from_spec(spec)\n"
            "sys.modules['test_env'] = m\n"
            "spec.loader.exec_module(m)\n"
            "root = pathlib.Path(sys.argv[2]); state = root / 'state'\n"
            "m.PROJECT_ROOT = root\n"
            "m.XDG_ROOT = root / 'xdg'\n"
            "m.TEST_ENV_DIR = state\n"
            "m.LOGS_DIR = state / 'logs'\n"
            "m.PID_FILE = state / 'pid'\n"
            "m.LOCK_FILE = state / 'lock'\n"
            "m.BUILD_INFO = state / 'build-info.json'\n"
            "m.STDERR_LOG = state / 'stderr.log'\n"
            "m.GUARD_FILE = state / 'guard'\n"
            "m.PROC_ROOT = root / 'no-procfs'\n"
            "time.sleep(0.5)  # let the parent close the stdout reader first\n"
            "m.cmd_start(type('A', (), {'binary': sys.argv[3], 'config': sys.argv[4]})())\n"
        )
        proc = subprocess.Popen(
            [
                sys.executable,
                str(runner),
                str(SCRIPTS_DIR / "test-env.py"),
                str(self.root),
                str(self.binary),
                str(self.config),
            ],
            cwd=self.root,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        # The reader is gone: every later launcher write raises a real EPIPE
        # (never use `head -c 0`, which rejects a zero byte count here).
        proc.stdout.close()
        code = proc.wait(timeout=20)
        stderr = proc.stderr.read().decode("utf-8", "replace")
        proc.stderr.close()
        self.assertEqual(code, 0, f"exit {code}; stderr={stderr}")
        self.assertNotIn("Exception ignored", stderr)
        self.assertNotIn("BrokenPipe", stderr)

        self.pid = int((self.state_dir / "pid").read_text().strip())
        self._wait_until(self.marker.exists, "the gateway should be running")
        test_env.cmd_stop()
        self.pid = None

    def test_shim_without_the_ready_byte_never_starts_the_binary(self) -> None:
        read_fd, write_fd = os.pipe()
        proc = subprocess.Popen(
            [
                sys.executable,
                str(test_env.WRAPPER_SCRIPT),
                str(read_fd),
                str(self.binary),
                str(self.config),
            ],
            cwd=self.root,
            env=test_env.child_env(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
            pass_fds=(read_fd,),
        )
        os.close(read_fd)
        # The launcher "dies" before publication: EOF is the shim's exit signal.
        os.close(write_fd)
        try:
            self.assertEqual(proc.wait(timeout=15), test_env_exec.EXIT_NO_LAUNCHER)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=15)
        self.assertFalse(self.marker.exists(), "nothing may ever start un-published")

    def test_publication_failure_reaps_the_real_shim(self) -> None:
        spawned: list = []
        real_popen = subprocess.Popen

        def recording_popen(*args, **kwargs):
            proc = real_popen(*args, **kwargs)
            spawned.append(proc)
            return proc

        with self._stack(
            mock.patch.object(test_env.subprocess, "Popen", recording_popen),
            mock.patch.object(
                test_env,
                "_capture_publication_identity",
                side_effect=test_env.ProbeUnavailable("cannot read /proc/1/stat"),
            ),
            mock.patch.object(test_env.time, "sleep", lambda _secs: None),
        ):
            with self.assertRaises(SystemExit) as ctx:
                with test_env._ownership_guard():
                    test_env._start_locked(self.binary, self.config)

        self.assertEqual(ctx.exception.code, 1)
        self.assertEqual(len(spawned), 1)
        self.assertIsNotNone(spawned[0].poll(), "the shim is reaped, not orphaned")
        self.assertFalse(self.marker.exists())
        self.assertFalse((self.state_dir / "pid").exists())
        self.assertFalse((self.state_dir / "lock").exists())


if __name__ == "__main__":
    unittest.main()
