#!/usr/bin/env python3
"""SAG test-env launcher — keeps a release sag binary running in steady state.

Subcommands
-----------
start
    Spawn `./target/release/sag gateway.test.toml` detached through the exec
    shim `scripts/test_env_exec.py`, then publish `.test-env/{pid, lock,
    build-info.json}` (see "State under `.test-env/`"). Publication is
    deliberately ordered "identity first, execution second": the shim blocks on
    a pipe, the launcher captures the pinned process identity of the (not yet
    exec'd) shim, writes the numeric pid pointer and the identity record, and
    only then sends the single ready byte that makes the shim `execv` the
    binary **in the same pid**. So no reader ever sees a running gateway without
    its published identity, and a crash or failure in between can only leave a
    claim — the shim exits on pipe EOF instead of starting anything, and the
    claim is never cleared on the assumption that nothing ran (see "Fail-closed
    rules"). After the ready byte (the irreversible commit point) nothing that
    goes wrong — not even a closed stdout — may reap the gateway or drop its
    state. The sag binary follows the XDG Base Directory spec
    (sag-core/src/paths.rs); the launcher overrides
    XDG_CONFIG_HOME / XDG_DATA_HOME / XDG_STATE_HOME to project-local
    `.test-env/xdg/{config,data,state}` so the test track is physically
    isolated from the developer's user-level XDG directories:
    the analytics DB lands in `.test-env/xdg/data/sag/` and the sag
    binary writes its own logs to daily-rotating files under
    `.test-env/xdg/state/sag/logs/` (e.g.
    `.test-env/xdg/state/sag/logs/sag.log.2026-06-26`) via
    tracing-appender. stdout is redirected to `os.devnull` (the binary
    does file-based logging), while stderr is captured to
    `.test-env/stderr.log` so panics and non-tracing `Error:` output
    leave a trace instead of vanishing silently.
    Locks are acquired atomically (O_EXCL) so two concurrent `start`
    calls cannot both proceed past the lock check. A failure during start
    removes lock + pid + build-info only once the child is confirmed reaped;
    otherwise the unfinished claim is kept (see "Fail-closed rules"). A stale /
    zombie pid and its
    associated lock/build-info are cleared together, as one claim, so a dead
    instance can never block a fresh start. A start whose new instance's
    identity cannot be captured is aborted instead of publishing a pointer that
    no later command could verify: the shim is reaped (pipe EOF, then SIGTERM /
    `wait` as a backstop) and the exit is confirmed before the claim is cleared.
    If the exit cannot be confirmed the state is kept and `start` exits 1.

stop
    Read `.test-env/pid` → SIGTERM the recorded PID, wait up to 5s for
    graceful exit, then SIGKILL. Cleans up lock + pid + build-info.
    This bounded escalation is the **emergency** path: it truncates
    in-flight responses instead of letting them finish. The identity recorded
    at publication is compared with the process currently wearing the number
    *before* anything is sent: a mismatch means the gateway exited and its pid
    was reused (release the claim, never signal the stranger), an unanswerable
    probe is never read as an exit, and a state recording no identity at all is
    never adopted (`_classify_state` / `_fail_closed`). SIGKILL is followed by a
    bounded exit confirmation (`SIGKILL_CONFIRM_SECS`): "stopped" is only
    reported once the incarnation is really gone, and a confirmation that times
    out or cannot be probed keeps the state and exits 1. Two independent
    scopes are captured at the start: the OS process *incarnation*
    (`ProcessIdentity`, probed through one pinned source) gates the wait, the
    signal and the SIGKILL escalation — a probe that cannot answer is never
    read as an exit (the drain keeps waiting; an unreadable source fails closed
    with an actionable error, leaving state intact), while a pid reused during
    the 5s window is never signalled and counts as our process having exited;
    the launcher *generation* (`_state_generation`) gates cleanup — state
    republished by a newer instance is never removed.

restart
    Graceful restart: SIGTERM the recorded PID and wait for the process to
    actually exit — no deadline, no SIGKILL escalation — so responses that
    were already in flight (including model streams) finish first and the new
    instance only starts after the old one is gone. If the publication of the
    replacement fails, its claim is cleared only after the reaping is confirmed
    (see `start`). `restart` tolerates a missing pid file (nothing to stop)
    so it can bring up a fresh instance even when no prior service exists.

    Every state transition (snapshot, signal, cleanup, claim/publication) is
    serialized by a short `flock` on `.test-env/guard`, but the guard is
    released for the whole drain wait — so an explicit `stop` can still signal
    the draining PID. If another lifecycle operation replaced the instance
    while a restart waited, the restart exits 1 without touching the newer
    instance (no duplicate / untracked spawn).

status (default when no subcommand given)
    Print pid / recorded identity / started_at / uptime / binary mtime + size /
    config path + config mtime / last 20 log lines (from the latest rolling log
    file). Exits 1 if no `.test-env` state, or if the recorded state is
    unusable/inconsistent.

This script does NOT trigger compilation. To rebuild the binary:
    just build-test

State under `.test-env/`:
    pid           — text file holding the bare numeric PID (canonical pointer,
                     written BEFORE build-info.json and BEFORE execution is
                     released). Deliberately still a plain number: older
                     launchers, shell one-liners (`kill $(cat .test-env/pid)`)
                     and humans keep working — and a number-only state is
                     *never adopted*, because it names a pid but cannot prove
                     which incarnation it belongs to.
    lock          — created atomically with O_EXCL; signals "instance owned" and
                     carries the publication record as one single-line JSON
                     object:
                         {"v":2,"generation":"<uuid>","pid":<int>|null,
                          "source":"proc"|"ps","token":"<source token>"}
                     `pid: null` is the *claim* written before the spawn (the
                     generation gates cleanup from that moment). The complete
                     record binds generation + pid + incarnation and is written
                     atomically after the identity is captured. Markers written
                     before records existed (a bare token, or empty) are
                     *legacy*: usable as a generation, carrying no identity.
    build-info.json — machine-readable summary of the launch
    guard         — stable inode for the cross-process `flock` that serializes
                     state transitions; never deleted (a recreated file would
                     be a different inode and two launchers could both hold it)
    xdg/          — XDG_* override root (config / data / state); the whole
                     tree is gitignored alongside `.test-env/`

Fail-closed rules for the recorded state (`_classify_state`):
    - complete record, identity verified against the live pid ⇒ the instance is
      addressable; `stop` / `restart` may signal it;
    - complete record, identity mismatch (different token, confirmed absent,
      zombie) ⇒ the gateway we published has exited; its dead claim is released;
    - identity source could not answer ⇒ *unknown*: no signal, no cleanup, exit
      1 with an actionable hint;
    - no recorded identity (bare numeric pointer / pre-record marker) while the
      process is alive ⇒ unverifiable: never signalled, never adopted, never
      cleared; exit 1 asking for manual verification. Only a confirmed exit /
      zombie releases it;
    - unfinished publication ⇒ fail closed, and nothing is assumed: a claim
      with a pid pointer (`unconfirmed`) may be an unreaped exec shim (absence
      is verified, never signalled), and a claim without one (`unpublished`)
      cannot even prove that nothing was spawned (the pointer write may have
      failed after the spawn). Both keep the state and exit 1 with manual
      recovery steps; only the failure that *confirmed* the reaping clears its
      own claim;
    - a complete record without the pid pointer, a pointer that disagrees with
      the record, or an unparsable record ⇒ *invalid*: exit 1, nothing
      signalled or cleared.

Logs:
    .test-env/xdg/state/sag/logs/sag.log.YYYY-MM-DD — daily-rotating,
        managed by tracing-appender (under the launcher's XDG_STATE_HOME
        override)
    .test-env/stderr.log — captured stderr of the sag process (overwritten
        on every start), for panics / non-tracing errors
"""

import argparse
import contextlib
import fcntl
import json
import os
import signal
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple, NoReturn, Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent
TEST_ENV_DIR = PROJECT_ROOT / ".test-env"
# XDG_* override root injected into the sag child process (see module
# docstring): keeps config / data / state physically inside the project.
XDG_ROOT = TEST_ENV_DIR / "xdg"
# The sag binary resolves its log dir as `$XDG_STATE_HOME/sag/logs`
# (sag-core/src/paths.rs → default_log_dir).
LOGS_DIR = XDG_ROOT / "state" / "sag" / "logs"
PID_FILE = TEST_ENV_DIR / "pid"
LOCK_FILE = TEST_ENV_DIR / "lock"
BUILD_INFO = TEST_ENV_DIR / "build-info.json"
STDERR_LOG = TEST_ENV_DIR / "stderr.log"
# Cross-process ownership guard. A *stable* inode (never deleted, unlike the
# `lock` marker) used only for short `flock` critical sections; see
# `_ownership_guard`. Lives in the isolated `.test-env/` tree.
GUARD_FILE = TEST_ENV_DIR / "guard"
# procfs root, used for the process identity (and zombie) checks. Linux-only;
# absent elsewhere, where the `ps` fallback applies (a bare `kill(pid, 0)`
# existence check is deliberately not a fallback: it cannot tell incarnations
# apart, so it would misreport a reused pid).
PROC_ROOT = Path("/proc")
# Daily-rotated log files are named `sag.log.YYYY-MM-DD` (tracing-appender
# prefixes the file with "sag.log" and appends the date).
LOG_GLOB = ".test-env/xdg/state/sag/logs/sag.log.*"

DEFAULT_BINARY = PROJECT_ROOT / "target" / "release" / "sag"
DEFAULT_CONFIG = PROJECT_ROOT / "gateway.test.toml"
# Ready-gated exec shim spawned in place of the binary (see `_start_locked`).
WRAPPER_SCRIPT = Path(__file__).resolve().parent / "test_env_exec.py"

# `stop` only: SIGTERM → SIGKILL escalation deadline (emergency path).
SIGTERM_GRACE_SECS = 5
# `stop` only: after SIGKILL, how long the kernel gets to reap before the launcher
# refuses to report "stopped" (state kept, exit 1).
SIGKILL_CONFIRM_SECS = 2
# How long an unpublished child gets to exit before `start` gives up confirming
# the reaping (state kept, exit 1). The exec shim exits immediately on pipe EOF,
# so this only ever covers an unresponsive child.
REAP_CONFIRM_SECS = 2
# Poll interval of every exit wait (0.2s: fast enough to notice a prompt exit,
# cheap enough to leave the CPU alone during a long drain).
EXIT_POLL_SECS = 0.2
# Consecutive identity-probe failures tolerated by an *unbounded* exit wait
# (~5s at EXIT_POLL_SECS) before giving up with an actionable error. A probe
# failure is never a verdict — a transient read/exec error must not be read as
# "the gateway exited" — but an unreadable source forever is not a drain
# either, and a bounded wait (`stop`) is already bounded by its deadline.
PROBE_ERROR_LIMIT = 25

# ── logging ───────────────────────────────────────────────────────────────

_COLORS = {"SYS": "\033[36m", "OK": "\033[32m", "ERR": "\033[31m"}
_RESET = "\033[0m"


def _stdout_is_really_broken() -> bool:
    """Did the *real* stdout just fail to flush (a closed pipe)?

    Only then may the process redirect stdout: a `BrokenPipeError` raised by
    something else (a patched logger in tests, an embedded consumer) must not
    touch the caller's stdout.
    """
    try:
        sys.stdout.flush()
    except (BrokenPipeError, ValueError):
        return True
    except OSError:
        return False
    return False


def _redirect_stdout_to_devnull() -> None:
    """Point stdout at `/dev/null` after a real EPIPE.

    Python flushes `sys.stdout` again when the interpreter exits and turns a
    failed flush into **exit status 120**. Once the pipe's reader is gone there
    is nowhere to deliver output, but the operation itself succeeded (and its
    exit code must say so), so the remaining writes go to `/dev/null` instead.
    """
    try:
        fd = sys.stdout.fileno()
    except (AttributeError, ValueError, OSError):
        return
    try:
        devnull = os.open(os.devnull, os.O_WRONLY)
    except OSError:
        return
    try:
        os.dup2(devnull, fd)
    except OSError:
        pass
    finally:
        os.close(devnull)


def log_quiet(tag: str, msg: str) -> None:
    """Log an *outcome* line without letting a closed stdout change the result.

    Automation reads exit codes: a `BrokenPipeError` must never turn a
    successful start / stop / restart into a failure (or, worse, into an abort
    path that undoes committed work), and the interpreter's exit-time flush
    must not turn it into status 120 either.
    """
    try:
        log(tag, msg)
    except BrokenPipeError:
        if _stdout_is_really_broken():
            _redirect_stdout_to_devnull()
    except OSError:
        pass


def log(tag: str, msg: str) -> None:
    if sys.stdout.isatty():
        c = _COLORS.get(tag, "")
        print(f"{c}[{tag}]{_RESET} {msg}", flush=True)
    else:
        print(f"[{tag}] {msg}", flush=True)


# ── time helpers ──────────────────────────────────────────────────────────


def now_rfc3339() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def file_mtime_rfc3339(path: Path) -> str:
    return datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


# ── state helpers ─────────────────────────────────────────────────────────


def ensure_state_dirs() -> None:
    TEST_ENV_DIR.mkdir(parents=True, exist_ok=True)
    LOGS_DIR.mkdir(parents=True, exist_ok=True)


def child_env() -> dict:
    """Environment for the sag child process with XDG_* overridden to the
    project-local `.test-env/xdg/` tree, so the test track never touches the
    developer's user-level XDG directories (physical isolation, mirroring
    the dev/test track split in AGENTS.md)."""
    env = os.environ.copy()
    env["XDG_CONFIG_HOME"] = str(XDG_ROOT / "config")
    env["XDG_DATA_HOME"] = str(XDG_ROOT / "data")
    env["XDG_STATE_HOME"] = str(XDG_ROOT / "state")
    return env


class ProbeUnavailable(Exception):
    """The identity source could not answer.

    Deliberately not an `Optional` result: "I could not read the process
    table" must never be mistaken for "the process exited". Every caller
    either retries (the drain wait) or fails closed with an actionable error
    while leaving the ownership files untouched and starting nothing.
    """


# Identity sources. Pinned per observed process: a probe never switches
# source, so a transient `/proc` failure cannot turn a `proc` token into a
# `ps` token (which would read as a spurious "exit").
SOURCE_PROC = "proc"
SOURCE_PS = "ps"


class ProcessIdentity(NamedTuple):
    """A pid plus the OS-backed identity of that *incarnation* of the pid.

    Pids are reusable: after the old gateway exits, the kernel may hand its
    number to an unrelated process. Every wait / signal decision is therefore
    scoped to the incarnation observed when the operation started, not to the
    bare number. `token` is opaque (produced by the source named in `source`,
    which is pinned for the lifetime of this observation).
    """

    pid: int
    token: str
    source: str = SOURCE_PROC


def pid_running(pid: int) -> bool:
    """Return True iff `pid` is a running (non-zombie) process.

    A zombie (exited but unreaped — common in Linux containers where PID 1
    does not reap) counts as exited, so every wait loop treats it that way and
    `stop` never SIGKILLs a corpse.

    Raises [`ProbeUnavailable`] when the identity source cannot answer; it
    never guesses "gone".
    """
    return _capture_identity(pid) is not None


def _procfs_available() -> bool:
    """Is a procfs tree present at [`PROC_ROOT`]?"""
    return PROC_ROOT.is_dir()


def _procfs_trusted() -> bool:
    """Can procfs answer "no such pid" (rather than "no procfs")?

    A missing `<pid>/stat` only means "no such process" while the tree still
    answers for ourselves: a wiped / unmounted / partially mounted procfs
    returns ENOENT for *every* lookup, which must never be read as "everything
    exited".
    """
    if not PROC_ROOT.is_dir():
        return False
    try:
        (PROC_ROOT / "self" / "stat").read_text()
        return True
    except OSError:
        return False


def _confirm_absence_from_stat(pid: int, path: Path) -> None:
    """`<pid>/stat` is missing: corroborate with the kernel, never guess.

    Returns `None` only when the pinned source is still trustworthy *and* the
    kernel confirms the pid does not exist (`ESRCH`). A pid the kernel still
    knows (success / EPERM) is [`ProbeUnavailable`], exactly like a procfs that
    cannot be trusted to answer — unknown, never "exited".
    """
    if pid <= 0:
        # `kill(0, 0)` addresses the process group; never corroborate with it.
        raise ProbeUnavailable(f"cannot confirm absence of non-positive pid {pid}")
    if not _procfs_trusted():
        raise ProbeUnavailable(
            f"{path} is missing but procfs cannot be trusted to say 'no such pid'"
        )
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return None
    except OSError as exc:
        raise ProbeUnavailable(
            f"kill({pid}, 0) failed for a missing {path}: {exc}"
        ) from exc
    raise ProbeUnavailable(f"{path} is missing but PID {pid} still exists")


def _capture_identity(pid: int) -> Optional[ProcessIdentity]:
    """Observe `pid`'s incarnation and pin the source that answered.

    `None` means the chosen source *confirmed* there is no such (non-zombie)
    process. [`ProbeUnavailable`] means "unknown": the caller must fail
    closed, never treat it as an exit and never fall back to another source.
    """
    if _procfs_available():
        token = _token_from_stat(pid)
        return None if token is None else ProcessIdentity(pid, token, SOURCE_PROC)
    token = _token_from_ps(pid)
    return None if token is None else ProcessIdentity(pid, token, SOURCE_PS)


def _probe_identity(identity: ProcessIdentity) -> Optional[str]:
    """Re-probe the *pinned* source of `identity`.

    Same contract as [`_capture_identity`]: `None` = confirmed gone, raise =
    unknown. The source is never switched mid-observation.
    """
    if identity.source == SOURCE_PROC:
        return _token_from_stat(identity.pid)
    return _token_from_ps(identity.pid)


def _proc_boot_identity() -> Optional[str]:
    """The boot tag of the *current* boot (`boot:<boot_id>`), or `None`.

    `/proc/<pid>/stat` start time is measured *since boot*, so after a reboot a
    different process can reuse the same pid **and** the same tick. The
    published identity therefore includes `/proc/sys/kernel/random/boot_id`.

    Deliberately the **only** source: a fallback (`/proc/stat`'s `btime`) is a
    *different* identity scheme, so a temporarily unreadable `boot_id` would
    silently switch schemes, and the resulting token mismatch would read as
    "the gateway exited" — releasing a live instance's state. `None` therefore
    means "unknown", never "another boot" (see [`_token_from_stat`]).
    """
    try:
        value = (PROC_ROOT / "sys" / "kernel" / "random" / "boot_id").read_text()
    except OSError:
        return None
    value = value.strip()
    return f"boot:{value}" if value else None


def _token_from_stat(pid: int) -> Optional[str]:
    """`/proc/<pid>/stat` start time; `None` = no such process or a zombie.

    The token is `proc-starttime:<boot tag>:<ticks>`: the boot tag makes a
    persisted identity distinguishable across reboots, so a pid+tick reused
    after a reboot reads as a *different* incarnation (never as "ours").
    A missing stat file is *not* by itself proof of absence — see
    [`_confirm_absence_from_stat`] (a vanished procfs answers ENOENT for every
    pid). Any other read error, or a line we cannot parse, is
    [`ProbeUnavailable`].
    """
    path = PROC_ROOT / str(pid) / "stat"
    try:
        stat = path.read_text()
    except FileNotFoundError:
        return _confirm_absence_from_stat(pid, path)
    except OSError as exc:
        raise ProbeUnavailable(f"cannot read {path}: {exc}") from exc
    _, sep, rest = stat.rpartition(")")
    fields = rest.split()
    # 20 fields from state (3) through starttime (22).
    if not sep or len(fields) < 20:
        raise ProbeUnavailable(f"unparsable {path}: {stat[:120]!r}")
    if fields[0] == "Z":
        return None
    boot = _proc_boot_identity()
    if boot is None:
        # Without a boot identity a persisted start-time could match a process
        # from a previous boot: unknown, never a token.
        raise ProbeUnavailable(
            f"cannot read a boot identity under {PROC_ROOT}; a bare start-time "
            "is not distinguishable across reboots"
        )
    return f"proc-starttime:{boot}:{fields[19]}"


def _token_from_ps(pid: int) -> Optional[str]:
    """POSIX fallback identity via `ps` (hosts without procfs).

    Three-state, like every probe:

    - one parsable row ⇒ that incarnation's token (zombie state ⇒ `None`);
    - **no rows** with a normal `ps` no-match status (0 or 1) and no
      diagnostic ⇒ *candidate* absence, corroborated with `kill(pid, 0)`:
      only `ESRCH` on a positive pid confirms the process is gone;
    - anything else — a negative status (the `ps` child was killed by a
      signal), an unexpected status, diagnostics with no rows, or unparsable
      output ⇒ [`ProbeUnavailable`].

    `kill(pid, 0)` is absence corroboration **only**: it is never turned into
    an identity token and never authorises a signal. A pid that `ps` cannot see
    but the kernel does (success or EPERM) is unknown, not gone.
    """
    if pid <= 0:
        # `kill(0, 0)` addresses the process group; never probe with it.
        raise ProbeUnavailable(f"cannot confirm absence of non-positive pid {pid}")
    try:
        proc = subprocess.run(
            ["ps", "-o", "stat=", "-o", "lstart=", "-p", str(pid)],
            capture_output=True,
            text=True,
            check=False,
            # Keep the timestamp in one fixed format: the token is compared
            # for equality within this process, and a localized `lstart`
            # (e.g. `一 12月/14 …`) is unreadable noise in logs.
            env={**os.environ, "LC_ALL": "C"},
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ProbeUnavailable(f"cannot run ps: {exc}") from exc
    if proc.returncode < 0:
        raise ProbeUnavailable(
            f"ps killed by signal {-proc.returncode} (no verdict)"
        )
    out = proc.stdout.strip()
    if out:
        if proc.returncode != 0:
            raise ProbeUnavailable(f"ps exited {proc.returncode} with {out!r}")
        state, _, started = out.partition(" ")
        if state.startswith("Z"):
            return None
        if not started.strip():
            raise ProbeUnavailable(f"unparsable ps output: {out!r}")
        return f"ps-starttime:{started.strip()}"
    if proc.stderr.strip():
        raise ProbeUnavailable(f"ps failed ({proc.returncode}): {proc.stderr.strip()}")
    if proc.returncode not in (0, 1):
        raise ProbeUnavailable(
            f"ps exited {proc.returncode} without rows (ambiguous)"
        )
    # Candidate absence: corroborate with the kernel. Only ESRCH confirms it.
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return None
    except OSError as exc:
        raise ProbeUnavailable(
            f"ps reported no rows for PID {pid} but kill({pid}, 0) failed: {exc}"
        ) from exc
    raise ProbeUnavailable(f"ps reported no rows for PID {pid}, which still exists")


# ── publication record (identity in `lock`) ───────────────────────────────
#
# `.test-env/pid` stays a bare numeric pointer on purpose: older launchers,
# shell one-liners (`kill $(cat .test-env/pid)`) and humans keep working, and a
# number-only state is *never adopted* — it names a pid but cannot prove which
# incarnation it belongs to.
#
# The incarnation is published inside `lock`, the marker that already carries
# the publication generation, as one single-line JSON record:
#
#     {"v":2,"generation":"<uuid>","pid":<int>|null,"source":"proc"|"ps",
#      "token":"<source token>"}
#
# `pid: null` is the claim `_acquire_lock` writes before the spawn. The complete
# record (pid + source + token) is written atomically after the identity is
# captured, and execution is released only afterwards (see
# `scripts/test_env_exec.py`), so a complete record always means "the identity
# was pinned before the binary started". A claim means "publication did not
# finish", which is *not* proof that nothing ran: the numeric pointer is written
# right after the spawn, so a claim with a pointer may be an unreaped shim and a
# claim without one may still hide a shim whose pointer write failed. Both are
# kept and failed closed (recovery in `_fail_closed`).
#
# Pre-record markers (a bare token, or empty) are *legacy*: a usable generation,
# no identity.
SOURCE_TOKEN_PREFIX = {SOURCE_PROC: "proc-starttime:", SOURCE_PS: "ps-starttime:"}


def _proc_token_is_valid(token: str) -> bool:
    """`proc-starttime:boot:<boot_id>:<ticks>`, with a non-empty boot id.

    Only the unstable-free `boot_id` scheme is accepted. The 2-part form
    (`proc-starttime:<ticks>`) predates boot-aware identities and the `btime:`
    form is a *different* scheme (both can be reproduced/moved across reboots
    and across a temporarily unreadable `boot_id`), so they are rejected rather
    than compared: a mismatch would read as "our process exited" and release a
    live instance's state.
    """
    parts = token.split(":")
    if len(parts) != 4 or parts[0] != "proc-starttime" or parts[1] != "boot":
        return False
    return bool(parts[2]) and parts[3].isdigit()


def _is_unverifiable_proc_token(token: str) -> bool:
    """A proc token this host cannot verify (`<ticks>` or `btime:<epoch>`).

    Both predate (or bypass) the pinned `boot_id` scheme: neither may be
    compared, because a mismatch would release a live instance's state.
    """
    parts = token.split(":")
    if len(parts) == 2:
        return parts[0] == "proc-starttime" and parts[1].isdigit()
    if len(parts) == 4:
        return parts[0] == "proc-starttime" and parts[1] == "btime"
    return False


def _token_is_valid(source: str, token: str) -> bool:
    if source == SOURCE_PROC:
        return _proc_token_is_valid(token)
    prefix = SOURCE_TOKEN_PREFIX[source]
    return token.startswith(prefix) and len(token) > len(prefix)
LOCK_RECORD_VERSION = 2
# Attempts for the publication-time capture (one poll interval apart): a
# transient probe failure right after the spawn must not lose the identity of an
# instance that is already running.
PUBLICATION_PROBE_ATTEMPTS = 5
# The single ready byte that lets the exec shim start the binary. Sent last.
HANDSHAKE_BYTE = b"\x01"


class StateInvalid(Exception):
    """The recorded state cannot be interpreted.

    Fail closed: a record we cannot read is neither "nothing recorded" (which
    would clear state or spawn over a live instance) nor "the instance exited".
    The operator has to look at `.test-env/` and resolve it by hand.
    """


class StartFailed(Exception):
    """Publication cannot continue: the child must be reaped, the claim cleared."""


class PublicationRecord(NamedTuple):
    """The `lock` marker: publication generation + pinned identity.

    `pid is None` marks a claim whose publication never completed. `legacy`
    means the marker predates records (bare generation token, or empty): the
    generation is still usable for ownership, but no identity exists.
    """

    generation: str
    pid: Optional[int] = None
    identity: Optional[ProcessIdentity] = None
    legacy: bool = False


def _is_positive_pid(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _parse_lock_record(text: str) -> PublicationRecord:
    """Parse the `lock` marker strictly; [`StateInvalid`] on a broken record."""
    stripped = text.strip()
    if not stripped:
        # Legacy (or interrupted before a token was written) marker.
        return PublicationRecord("", legacy=True)
    if not stripped.startswith("{"):
        return PublicationRecord(stripped, legacy=True)  # legacy bare token
    try:
        data = json.loads(stripped)
    except json.JSONDecodeError as exc:
        raise StateInvalid(f"lock record is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise StateInvalid(f"lock record is not an object: {stripped[:80]!r}")
    if data.get("v") != LOCK_RECORD_VERSION:
        raise StateInvalid(
            f"lock record version {data.get('v')!r} is not {LOCK_RECORD_VERSION}"
        )
    generation = data.get("generation")
    if not isinstance(generation, str) or not generation:
        raise StateInvalid("lock record has no generation")
    pid = data.get("pid")
    if pid is None:
        if data.get("source") is not None or data.get("token") is not None:
            raise StateInvalid("claim record carries an identity without a pid")
        return PublicationRecord(generation)
    if not _is_positive_pid(pid):
        raise StateInvalid(f"lock record pid is not a positive integer: {pid!r}")
    source, token = data.get("source"), data.get("token")
    if not isinstance(source, str) or source not in SOURCE_TOKEN_PREFIX:
        raise StateInvalid(f"unknown identity source {source!r}")
    if not isinstance(token, str) or not _token_is_valid(source, token):
        # A garbled token would compare unequal to any real observation and
        # therefore read as "our process exited": never let that pass as valid.
        # A pre-boot-aware `proc-starttime:<ticks>` token is rejected for the
        # same reason (a reboot can reproduce both pid and tick).
        if source == SOURCE_PROC and _is_unverifiable_proc_token(token):
            raise StateInvalid(
                f"token {token!r} is not a verifiable proc identity (boot_id "
                "scheme required; state kept: verify the pid by hand)"
            )
        raise StateInvalid(f"token {token!r} is not a {source} identity token")
    return PublicationRecord(generation, pid, ProcessIdentity(pid, token, source))


def _read_lock_record() -> Optional[PublicationRecord]:
    """Read the `lock` marker; `None` = no marker, [`StateInvalid`] = broken."""
    try:
        raw = LOCK_FILE.read_text()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise StateInvalid(f"cannot read {LOCK_FILE}: {exc}") from exc
    return _parse_lock_record(raw)


def _lock_record_text(record: PublicationRecord) -> str:
    """Serialize the marker: one JSON line, claim (`pid: null`) or complete."""
    data = {
        "v": LOCK_RECORD_VERSION,
        "generation": record.generation,
        "pid": record.pid,
    }
    if record.identity is not None:
        data["source"] = record.identity.source
        data["token"] = record.identity.token
    return json.dumps(data, sort_keys=True) + "\n"


def _write_publication_record(record: PublicationRecord) -> None:
    """Atomically publish the complete record (generation + pid + identity)."""
    assert record.pid is not None and record.identity is not None
    _atomic_write(LOCK_FILE, _lock_record_text(record))


def _parse_pid_number(text: str) -> int:
    """Parse the pointer contents: one bare positive number, nothing else.

    Strict on purpose: a pointer that may be anything else must never be
    silently read as "no instance" (that would clear state or spawn over a
    live gateway) — it is [`StateInvalid`], i.e. fail closed.
    """
    stripped = text.strip()
    if not stripped:
        raise StateInvalid("pid file is empty")
    try:
        pid = int(stripped)
    except ValueError as exc:
        raise StateInvalid(f"pid file is not a bare number: {stripped!r}") from exc
    if pid <= 0:
        raise StateInvalid(f"pid is not positive: {pid}")
    return pid


def _read_pid_number() -> Optional[int]:
    """Read `.test-env/pid`; `None` = no pointer, [`StateInvalid`] = junk."""
    try:
        raw = PID_FILE.read_text()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise StateInvalid(f"cannot read {PID_FILE}: {exc}") from exc
    return _parse_pid_number(raw)


def _write_pid_number(pid: int) -> None:
    """Atomically publish the canonical pointer (bare number, unchanged format)."""
    _atomic_write(PID_FILE, f"{pid}\n")


def _atomic_write(path: Path, text: str) -> None:
    """Replace `path` with `text` in one rename (no truncated reader view).

    A sibling temp file with a unique name (`O_EXCL`, mode 0o644) is written
    first and then `os.replace`d over the target, so neither the pointer nor the
    record ever exists in a half-written state — a partial artifact could make a
    lifecycle command misread a live instance.
    """
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}")
    fd = os.open(str(tmp), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    try:
        try:
            os.write(fd, text.encode())
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def _capture_publication_identity(pid: int) -> Optional[ProcessIdentity]:
    """Identity of the instance just spawned (`None` = it already exited).

    [`ProbeUnavailable`] is retried a bounded number of times: a transient probe
    failure immediately after the spawn must not lose the identity of a running
    instance (an identity-less publication could never be verified later, so
    `_start_locked` aborts instead of publishing one).
    """
    last_error: Optional[ProbeUnavailable] = None
    for attempt in range(PUBLICATION_PROBE_ATTEMPTS):
        try:
            return _capture_identity(pid)
        except ProbeUnavailable as exc:
            last_error = exc
            if attempt + 1 < PUBLICATION_PROBE_ATTEMPTS:
                time.sleep(EXIT_POLL_SECS)
    assert last_error is not None
    raise last_error


def _release_child(write_fd: int) -> None:
    """Send the single ready byte that lets the exec shim start the binary.

    Deliberately the LAST publication step: everything a later command needs
    (pointer + record) is already on disk, so a crash in between can only leave
    a claim, never a running gateway without state.
    """
    os.write(write_fd, HANDSHAKE_BYTE)


def _abort_spawn(proc: Optional["subprocess.Popen"], write_fd: Optional[int]) -> bool:
    """Stop an unpublished child and confirm it is gone (True = confirmed).

    Closing the pipe's write end is the shim's stop signal (it reads EOF and
    exits without ever launching the binary); SIGTERM then a bounded `wait` is
    the backstop. A child we cannot confirm gone keeps its state: "start failed"
    must never be reported while something we cannot see may still be running.
    """
    if write_fd is not None:
        with contextlib.suppress(OSError):
            os.close(write_fd)
    if proc is None:
        return True
    try:
        proc.wait(timeout=REAP_CONFIRM_SECS)
        return True
    except subprocess.TimeoutExpired:
        pass
    with contextlib.suppress(OSError):
        proc.terminate()
    try:
        proc.wait(timeout=REAP_CONFIRM_SECS)
        return True
    except subprocess.TimeoutExpired:
        return False


def _confirm_exit(identity: ProcessIdentity, deadline: float) -> bool:
    """Bounded exit confirmation after SIGKILL: True = the incarnation is gone.

    Unlike [`_wait_for_exit`], a probe that never recovers is not reported as a
    plain timeout: [`ProbeUnavailable`] propagates, so `stop` keeps the state
    and exits 1 instead of guessing "exited" (or "still alive").
    """
    while True:
        try:
            current = _probe_identity(identity)
        except ProbeUnavailable:
            if time.monotonic() >= deadline:
                raise
        else:
            if current != identity.token:
                return True
            if time.monotonic() >= deadline:
                return False
        time.sleep(EXIT_POLL_SECS)


@contextlib.contextmanager
def _ownership_guard():
    """Serialize launcher state transitions across processes.

    An advisory `flock(LOCK_EX)` on [`GUARD_FILE`] — a stable, never-deleted
    inode in the isolated `.test-env/` tree (the `lock` marker cannot serve as
    the guard: it is created and unlinked as ownership changes, so two launchers
    could hold flocks on different inodes with the same path).

    Held ONLY around short critical sections:
    - state snapshot / classification,
    - signal initiation (identity recheck + `kill`),
    - cleanup of an owned generation,
    - start publication (claim lock → spawn → pid file → build-info).

    It is deliberately released across the drain wait, so an explicit `stop`
    can still acquire it and signal the PID a `restart` is waiting on.
    """
    GUARD_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(GUARD_FILE), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _acquire_lock() -> str:
    """Atomically claim the state; returns the fresh publication generation.

    The marker is created with `O_EXCL` and immediately carries the *claim*
    record (`pid: null`): the generation gates cleanup and republication from
    here on, while the identity is filled in after the spawn (see
    [`_write_publication_record`]). Writing it here — under the guard — is what
    makes each claim unique; nothing is derived from filesystem metadata
    (inodes are recyclable).
    """
    generation = uuid.uuid4().hex
    try:
        fd = os.open(str(LOCK_FILE), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError:
        log(
            "ERR",
            f"lock file {LOCK_FILE} already exists. Either another `start` is "
            "in progress, or a previous run was interrupted. Inspect "
            "`.test-env/` and either run `stop` or remove stale files.",
        )
        sys.exit(1)
    try:
        os.write(fd, _lock_record_text(PublicationRecord(generation)).encode())
    finally:
        os.close(fd)
    return generation


# ── subcommands ───────────────────────────────────────────────────────────


def cmd_start(args: argparse.Namespace) -> None:
    ensure_state_dirs()
    binary, config = _resolve_launch_files(args)
    with _ownership_guard():
        _start_locked(binary, config)


def _resolve_launch_files(args: argparse.Namespace) -> tuple[Path, Path]:
    """Resolve binary + config and bail fast on a missing file.

    Runs *before* the guard claims anything: a broken invocation must never
    clear state or take the ownership lock.
    """
    binary = Path(args.binary) if args.binary else DEFAULT_BINARY
    config = Path(args.config) if args.config else DEFAULT_CONFIG

    if not binary.exists():
        log(
            "ERR",
            f"binary not found: {binary}\n"
            "       did you run `just build-test`?",
        )
        sys.exit(1)
    if not config.exists():
        log(
            "ERR",
            f"config not found: {config}\n"
            "       copy gateway.test.example.toml to gateway.test.toml "
            "and fill in keys.",
        )
        sys.exit(1)
    return binary, config


def _start_locked(binary: Path, config: Path) -> None:
    """Claim the state and publish a new instance. MUST hold the guard.

    One guarded transition: classify the recorded state → clear a stale / dead
    claim (pid + lock + build-info together, never the pid pointer alone) →
    `O_EXCL` claim carrying the generation → spawn the exec shim → publish the
    numeric pointer → capture the child's identity → publish the complete
    record + build-info → release execution with the ready byte.
    A concurrent launcher therefore never observes a half-published claim, and
    an orphaned marker from an interrupted run is cleared only when it is safe:
    a complete record is never discarded, and an unfinished claim is never
    cleared on the assumption that nothing ran (see `_classify_state`).
    """
    # 1. Pre-check: only a *verified* identity counts as a running instance.
    #    A dead claim is cleared as one group; anything that cannot be verified
    #    (legacy pointer, unfinished publication, unreadable probe, disagreeing
    #    artifacts) fails closed — no clearing, no spawn.
    state = _classify_state()
    if state.status == STATE_OURS:
        log(
            "ERR",
            f"test-env already running with PID {state.pid}. "
            "Run `python3 scripts/test-env.py stop` first "
            "(or `just test-env-stop`).",
        )
        sys.exit(1)
    if state.status in UNVERIFIABLE:
        _fail_closed(state)
    if state.status == STATE_GONE:
        log("SYS", "previous pid file was stale; clearing")
        _cancel_claim()
    elif LOCK_FILE.exists() or BUILD_INFO.exists():
        # A legacy lock / build-info without a pid is orphaned: under the guard
        # no cooperating launcher is mid-publication. Clear the whole group so
        # the O_EXCL claim below cannot collide with a corpse of the previous
        # run.
        log("SYS", "orphaned lock/build-info without a pid; clearing")
        _cancel_claim()

    # 2. Atomic claim (O_EXCL) carrying the publication generation.
    generation = _acquire_lock()

    proc: Optional[subprocess.Popen] = None
    read_fd: Optional[int] = None
    write_fd: Optional[int] = None
    stderr_handle = None
    try:
        # 3. Spawn the exec shim (NOT the binary): it blocks on the read end of
        #    the pipe and `execv`s the binary only when the ready byte arrives.
        #    `pass_fds` hands that fd over (no `preexec_fn`); `close_fds` keeps
        #    the guard fd out of the child (otherwise it would keep the flock
        #    alive after this process released it); `start_new_session` puts the
        #    future gateway in its own process group so SIGTERM targets only it.
        #    stdout is DEVNULL (the binary logs to files via tracing-appender),
        #    stderr is captured so panics / non-tracing errors leave a trace.
        read_fd, write_fd = os.pipe()
        stderr_handle = open(STDERR_LOG, "w")
        proc = subprocess.Popen(
            [
                sys.executable,
                str(WRAPPER_SCRIPT),
                str(read_fd),
                str(binary),
                str(config),
            ],
            cwd=PROJECT_ROOT,
            env=child_env(),
            stdout=subprocess.DEVNULL,
            stderr=stderr_handle,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
            pass_fds=(read_fd,),
        )
        # The child owns the read end now; the parent must not keep a copy.
        os.close(read_fd)
        read_fd = None

        # 4. Publish the numeric pointer EARLY: if the identity below cannot be
        #    captured *and* the child cannot be confirmed reaped, the unfinished
        #    claim must still name the pid so a later command can verify it
        #    instead of clearing an orphan it cannot see.
        _write_pid_number(proc.pid)

        # 5. Capture the identity while the child is still the shim. An exec
        #    does not change the pid's incarnation (`/proc` start time / `ps`
        #    lstart), so the recorded identity stays valid for the gateway that
        #    the very same pid becomes below.
        try:
            identity = _capture_publication_identity(proc.pid)
        except ProbeUnavailable as exc:
            raise StartFailed(
                f"cannot record PID {proc.pid}'s identity ({exc}); refusing to "
                "release an instance that no later command could verify"
            ) from exc
        if identity is None:
            raise StartFailed(
                f"PID {proc.pid} exited during the handshake (see {STDERR_LOG});"
                " nothing to publish"
            )

        # 6. Publish the record that binds generation + pid + incarnation, then
        #    build-info. Between the pointer and the record the state is an
        #    *unconfirmed claim*: a later command can only verify the pid's
        #    absence (never signal it), because the ready byte below has not been
        #    sent yet.
        _write_publication_record(
            PublicationRecord(generation, identity.pid, identity)
        )
        info = {
            "pid": identity.pid,
            "started_at": now_rfc3339(),
            "binary_path": str(binary.resolve()),
            "binary_mtime": file_mtime_rfc3339(binary),
            "binary_size_bytes": binary.stat().st_size,
            "config_path": str(config.resolve()),
            "config_mtime": file_mtime_rfc3339(config),
            "identity_source": identity.source,
            "identity_token": identity.token,
        }
        BUILD_INFO.write_text(json.dumps(info, indent=2))

        # 7. COMMIT POINT: the ready byte is irreversible. Every artifact the
        #    instance needs is on disk, so from here on it is a published,
        #    running gateway — no later failure (a closed stdout, a log write,
        #    a close()) may reap it or clear its state.
        _release_child(write_fd)
        write_fd = None
    except Exception as exc:
        # Publication failed, so the ready byte was never sent: the child is
        # still the shim, which exits on pipe EOF. Reap it and only then clear
        # the claim; a child we cannot confirm gone keeps the state.
        if read_fd is not None:
            with contextlib.suppress(OSError):
                os.close(read_fd)
            read_fd = None
        reaped = _abort_spawn(proc, write_fd)
        write_fd = None
        with contextlib.suppress(OSError):
            if stderr_handle is not None:
                stderr_handle.close()
        # A closed stdout must not swallow the exit code of a failed start
        # (nor turn it into the interpreter's 120).
        if reaped:
            log_quiet("ERR", f"start failed: {exc}\n       child reaped; claim cleared")
        else:
            log_quiet(
                "ERR",
                f"start failed: {exc}\n       the spawned child could not be "
                "confirmed reaped; state kept — inspect `ps` and `.test-env/`",
            )
        if reaped:
            _cancel_claim()
        if isinstance(exc, StartFailed):
            sys.exit(1)
        raise

    # ── committed: only best-effort tidying from here on ──────────────────
    # A broken stdout (a `flush()` on a closed pipe) must never be mistaken for
    # a failed publication: the gateway is already exec'd and published.
    with contextlib.suppress(OSError):
        if stderr_handle is not None:
            # Close the parent's copy of the stderr fd; the child keeps its own,
            # so the file remains writable by the sag process.
            stderr_handle.close()
    for tag, msg in (
        ("OK", f"test-env launched: PID {identity.pid}"),
        ("SYS", f"binary: {binary}"),
        ("SYS", f"config: {config}"),
        ("SYS", f"logs:   {LOGS_DIR}/sag.log.DATE (daily rotating)"),
        ("SYS", f"stderr: {STDERR_LOG}"),
        ("SYS", f"info:   {BUILD_INFO}"),
    ):
        log_quiet(tag, msg)


class ObservedInstance(NamedTuple):
    """What a lifecycle operation captured about the recorded instance.

    The two halves are deliberately independent:

    - `identity` — the OS-level pid *incarnation* (see [`ProcessIdentity`]),
      taken from the identity persisted at publication and re-probed through
      its pinned source (see [`_classify_state`]) — never captured lazily by
      this command. Gates polling and signalling only. A pid reused by an
      unrelated process makes it mismatch, which means "our process exited",
      never "a newer instance exists".
    - `generation` — the launcher's own publication token (see
      [`_state_generation`]). Gates cleanup and publication only, so state that
      was republished by a concurrent `start` / `restart` is never removed.
      `None` / `""` for legacy state written before tokens existed.
    """

    identity: ProcessIdentity
    generation: Optional[str]


def _read_recorded_pid() -> Optional[int]:
    """Numeric pointer from `.test-env/pid`; `None` when absent or unparsable."""
    try:
        return _read_pid_number()
    except StateInvalid:
        return None


def _state_generation() -> Optional[str]:
    """Publication token of the current ownership generation.

    `_acquire_lock` writes a fresh UUID into the `lock` marker on every claim,
    so the marker's record *is* the generation — unique per publication and
    independent of filesystem metadata (inodes are recyclable, so an inode is
    not a publication identity). Returns:

    - the generation string while an instance owns the state (claim or complete
      record alike);
    - `None` when there is no lock marker (the generation was released);
    - `""` for a legacy marker written before records existed (or a marker we
      cannot read, which `_classify_state` refuses as `invalid` anyway).

    Read under the guard, so it cannot change between this check and the
    cleanup / publication it authorises.
    """
    try:
        record = _read_lock_record()
    except StateInvalid:
        return ""
    return None if record is None else record.generation


def _state_is_ours(target: ObservedInstance) -> bool:
    """Does the recorded state still belong to the generation we observed?

    MUST be called under the guard, so no cooperating launcher can republish
    between this check and the cleanup it authorises. Purely a launcher-state
    question — the OS pid's current inhabitant is irrelevant, so a pid reused
    by an unrelated process never looks like a newer instance.
    """
    current = _state_generation()
    if target.generation:
        return current == target.generation
    # Legacy state (no publication token when observed): there is no
    # generation to compare, so degrade to "no newer publication took over"
    # plus the numeric pointer. This cannot distinguish "the old process
    # exited" from "a newer launcher happened to reuse the same pid" — the
    # known limit of legacy state, which carries no original identity.
    return not current and _read_recorded_pid() == target.identity.pid


# ── classification of the recorded state ────────────────────────────────
# Statuses returned by `_classify_state`; every entry point branches on them
# instead of re-deriving "is it ours?" from the raw files.
STATE_ABSENT = "absent"  # no pointer and no record
STATE_OURS = "ours"  # complete record verified against the live pid
STATE_GONE = "gone"  # recorded incarnation confirmed exited (or its pid reused)
STATE_LEGACY = "legacy"  # alive, but no identity recorded (pre-record state)
STATE_UNPUBLISHED = "unpublished"  # claim, no pointer: cannot prove nothing ran
STATE_UNCONFIRMED = "unconfirmed"  # claim + pointer: unverified shim, never signal
STATE_DANGLING = "dangling"  # complete record without the canonical pointer
STATE_UNKNOWN = "unknown"  # identity source could not answer
STATE_INVALID = "invalid"  # pointer / record unusable or disagreeing

# Statuses that must never be acted on: no signal, no cleanup, no spawn.
UNVERIFIABLE = (
    STATE_UNPUBLISHED,
    STATE_LEGACY,
    STATE_UNCONFIRMED,
    STATE_UNKNOWN,
    STATE_INVALID,
    STATE_DANGLING,
)


class RecordedState(NamedTuple):
    """Verified classification of the recorded state plus the probe outcome."""

    status: str
    pid: Optional[int] = None
    identity: Optional[ProcessIdentity] = None
    detail: str = ""


def _classify_state() -> RecordedState:
    """Verify the recorded state before any command acts on it.

    The recorded identity is the only thing that separates "the gateway this
    launcher published" from "an unrelated process that inherited the pid", so
    it is compared FIRST — through the source it was recorded with, never a
    fresh capture (which could even pick a different source and turn a live
    instance into a spurious mismatch, or bless a reused pid as ours).

    Read-only, so no guard is required: it never removes anything. Callers that
    then mutate state MUST hold [`_ownership_guard`].
    """
    try:
        pid = _read_pid_number()
        record = _read_lock_record()
    except StateInvalid as exc:
        return RecordedState(STATE_INVALID, detail=str(exc))
    if record is not None and record.pid is not None:
        # Complete record: the identity was pinned before execution was
        # released, so it is the authoritative description of the instance.
        if pid is None:
            return RecordedState(STATE_DANGLING, record.pid, record.identity)
        if pid != record.pid:
            return RecordedState(
                STATE_INVALID,
                pid,
                record.identity,
                f"pid file says {pid}, lock record says {record.pid}",
            )
        try:
            current = _probe_identity(record.identity)
        except ProbeUnavailable as exc:
            return RecordedState(STATE_UNKNOWN, pid, record.identity, str(exc))
        if current != record.identity.token:
            # Gone *or* the number was reused: either way the instance we
            # published has exited (it cannot be alive *and* another incarnation).
            return RecordedState(STATE_GONE, pid, record.identity)
        return RecordedState(STATE_OURS, pid, record.identity)
    if record is not None and not record.legacy:
        # Claim record (`pid: null`): publication never completed. Without a
        # pointer we cannot *prove* that nothing was spawned (the pointer write
        # can itself have failed, e.g. ENOSPC, after the spawn), so the claim is
        # never cleared on an assumption — a later command fails closed. With a
        # pointer the pid may be an unconfirmed exec shim, released only once its
        # absence is confirmed (and never signalled: a bare pointer is not an
        # identity).
        if pid is None:
            return RecordedState(STATE_UNPUBLISHED)
        try:
            alive = pid_running(pid)
        except ProbeUnavailable as exc:
            return RecordedState(STATE_UNCONFIRMED, pid, detail=str(exc))
        if alive:
            return RecordedState(STATE_UNCONFIRMED, pid)
        return RecordedState(STATE_GONE, pid)
    if pid is None:
        return RecordedState(STATE_ABSENT)
    # No identity recorded (a pre-record marker, or a pointer with no marker at
    # all): liveness is knowable, the incarnation is not.
    try:
        alive = pid_running(pid)
    except ProbeUnavailable as exc:
        return RecordedState(STATE_UNKNOWN, pid, detail=str(exc))
    return RecordedState(STATE_LEGACY, pid) if alive else RecordedState(STATE_GONE, pid)


def _fail_closed(state: RecordedState) -> NoReturn:
    """Refuse to act on a state that cannot be verified; keep it and exit 1."""
    if state.status == STATE_LEGACY:
        reason = (
            f"`.test-env` records PID {state.pid} without a persisted process "
            "identity (state written before identities were recorded in `lock`)"
        )
    elif state.status == STATE_UNKNOWN:
        reason = f"cannot verify PID {state.pid}: {state.detail}"
    elif state.status == STATE_DANGLING:
        reason = (
            "`.test-env/lock` holds a complete publication record but "
            "`.test-env/pid` is missing"
        )
    elif state.status == STATE_UNCONFIRMED:
        reason = (
            f"`.test-env/pid` names PID {state.pid} but its publication never "
            "completed (no identity was recorded), so the process may be the "
            "unreaped exec shim of an interrupted start"
        )
    elif state.status == STATE_UNPUBLISHED:
        reason = (
            "`.test-env/lock` holds a publication claim without a pid pointer, "
            "so an interrupted start may have spawned an exec shim that could "
            "not be recorded (a pointer write failure looks the same as a crash "
            "before the spawn)"
        )
    else:
        reason = f"`.test-env` state is unusable: {state.detail}"
    log_quiet("ERR", f"{reason}\n       refusing to signal, clear or adopt it (state kept)")
    if state.status == STATE_UNPUBLISHED:
        log_quiet(
            "SYS",
            "confirm nothing is left running (`ps -ef | grep test_env_exec`), then "
            "remove the unconfirmed state by hand: "
            "`rm .test-env/{lock,pid,build-info.json}` — the in-process abort of a "
            "start that *did* confirm the child's exit clears it automatically",
        )
    if state.pid is not None:
        log_quiet(
            "SYS",
            f"verify by hand (`ps -o pid,lstart,stat,command -p {state.pid}`); "
            "stop the gateway yourself, then re-run `just test-env status` — "
            "once the process is confirmed gone its state is released normally",
        )
    else:
        log_quiet(
            "SYS",
            "inspect `.test-env/{pid,lock,build-info.json}` by hand, then "
            "re-run `just test-env status`",
        )
    sys.exit(1)


def _observed_target(allow_missing: bool) -> Optional[ObservedInstance]:
    """Resolve the recorded instance to a *verified* live identity.

    MUST be called under the guard. Returns `None` — after releasing a claim
    whose incarnation is confirmed gone, or one whose publication never
    completed — when there is nothing to stop: no pointer (an orphaned
    lock/build-info is cleared too), an interrupted publication, or a recorded
    instance that has exited (confirmed absent / zombie / its pid reused since
    publication).

    The observation is anchored on the identity recorded at publication time
    (see [`_classify_state`]) and re-probed through the source it was recorded
    with, so a pid reused in between reads as "our process exited" (release the
    claim, never signal the stranger) while an unreadable probe is "unknown",
    not "gone".

    Exits 1, leaving everything untouched, when the state cannot be verified: a
    probe that cannot answer, a legacy pointer without a recorded identity, or a
    state whose artifacts disagree. Such a state is never adopted — capturing an
    identity now would bless whatever currently wears the number as if it were
    the gateway.
    """
    state = _classify_state()
    if state.status == STATE_ABSENT:
        if not allow_missing:
            log("ERR", "no pid file - nothing to stop")
            sys.exit(1)
        # A legacy lock without a pid is orphaned (the pid is the canonical
        # pointer). Clear stale lock/build-info so the next `start` isn't
        # blocked by a leftover marker from an interrupted run.
        if LOCK_FILE.exists() or BUILD_INFO.exists():
            log("SYS", "no pid file; clearing orphaned lock/build-info")
            _cancel_claim()
        else:
            log("SYS", "no pid file - nothing to stop (continuing)")
        return None
    if state.status in UNVERIFIABLE:
        _fail_closed(state)
    if state.status == STATE_GONE:
        log("SYS", f"PID {state.pid} not running — clearing stale state")
        _cancel_claim()
        return None
    assert state.identity is not None  # STATE_OURS
    # `generation` scopes cleanup; it is read under the guard, so no cooperating
    # launcher can republish between this snapshot and the cleanup it authorises.
    return ObservedInstance(state.identity, _state_generation())


def _send_signal(identity: ProcessIdentity, sig: int) -> bool:
    """Signal the observed incarnation, rechecking identity first.

    MUST be called under the guard: the identity check and the `kill` are two
    separate operations (there is no pidfd here), so the guard is what keeps a
    cooperating launcher from replacing the state — and thereby the pid's
    incarnation — in between. A pid whose incarnation *changed* is never
    signalled. Returns False only for a confirmed exit/reuse; raises
    [`ProbeUnavailable`] when the incarnation cannot be verified, so callers
    fail closed instead of signalling or cleaning up on a guess.
    """
    name = signal.Signals(sig).name
    if _probe_identity(identity) != identity.token:
        log(
            "SYS",
            f"PID {identity.pid} is no longer the process we observed "
            f"(exited or pid reused); not sending {name}",
        )
        return False
    log("SYS", f"{name} -> PID {identity.pid}")
    try:
        os.kill(identity.pid, sig)
        return True
    except ProcessLookupError:
        # Raced the process's own exit: it is gone, which is what we wanted.
        log("SYS", f"PID {identity.pid} exited before {name} was delivered")
        return False


def _wait_for_exit(identity: ProcessIdentity, deadline: Optional[float]) -> bool:
    """Poll until `identity` stops matching, or until `deadline` passes.

    Identity-scoped on purpose: if the old process exits and its pid is reused
    between polls, the mismatch counts as exit — an unbounded wait can never
    end up following (and later signalling) a stranger. `deadline=None` waits
    without a bound: the graceful-restart path, where the old process may
    drain for as long as its longest in-flight response runs. Returns True when
    the observed incarnation exited (zombies count).

    A probe *failure* is never an exit: it is retried (the source may be
    transiently unavailable, e.g. `ps` under resource pressure). A bounded
    wait simply reaches its deadline and its caller then fails closed; an
    unbounded wait gives up with [`ProbeUnavailable`] after
    [`PROBE_ERROR_LIMIT`] consecutive failures instead of spinning forever or
    guessing.
    """
    errors = 0
    while True:
        try:
            current = _probe_identity(identity)
        except ProbeUnavailable:
            errors += 1
            if deadline is None and errors >= PROBE_ERROR_LIMIT:
                raise
        else:
            errors = 0
            if current != identity.token:
                return True
        if deadline is not None and time.monotonic() >= deadline:
            return False
        time.sleep(EXIT_POLL_SECS)


def cmd_stop(
    _args: Optional[argparse.Namespace] = None, allow_missing: bool = True
) -> None:
    """SIGTERM → SIGKILL after `SIGTERM_GRACE_SECS`: the emergency path.

    Bounded by design: only an explicit `stop` may truncate a drain, so the
    deadline is never raised into `restart` (see `cmd_restart`). The identity
    captured before SIGTERM is rechecked before the SIGKILL escalation and
    before any cleanup, so a pid reused during the 5s window is neither
    killed nor have its (new owner's) state removed.
    """
    with _ownership_guard():
        target = _observed_target(allow_missing)
        if target is None:
            return
        try:
            signalled = _send_signal(target.identity, signal.SIGTERM)
        except ProbeUnavailable as exc:
            log(
                "ERR",
                f"cannot verify PID {target.identity.pid} before SIGTERM "
                f"({exc}); refusing to signal or clean up",
            )
            sys.exit(1)

    if not signalled:
        with _ownership_guard():
            _release_if_ours(target)
        return

    pid = target.identity.pid
    if _wait_for_exit(target.identity, time.monotonic() + SIGTERM_GRACE_SECS):
        log_quiet("OK", f"PID {pid} exited gracefully")
        with _ownership_guard():
            _release_if_ours(target)
        return

    log("SYS", f"PID {pid} still alive after {SIGTERM_GRACE_SECS}s; SIGKILL")
    with _ownership_guard():
        if not _state_is_ours(target):
            log(
                "SYS",
                "state now belongs to another lifecycle operation; "
                "not force-killing",
            )
            return
        try:
            _send_signal(target.identity, signal.SIGKILL)
        except ProbeUnavailable as exc:
            # Fail closed: keep the state and the process, and make the failure
            # visible to automation — `stop` did NOT stop anything.
            log(
                "ERR",
                f"cannot verify PID {pid} before SIGKILL ({exc}); "
                "refusing to force-kill (state kept)",
            )
            sys.exit(1)

    # SIGKILL is uninterceptible, but the kernel still has to reap it: confirm
    # the incarnation is really gone before releasing the claim, so automation
    # never reads "stopped" for a process that is still there.
    try:
        confirmed = _confirm_exit(
            target.identity, time.monotonic() + SIGKILL_CONFIRM_SECS
        )
    except ProbeUnavailable as exc:
        log(
            "ERR",
            f"cannot confirm PID {pid} exited after SIGKILL ({exc}); "
            "refusing to release its state",
        )
        sys.exit(1)
    if not confirmed:
        log(
            "ERR",
            f"PID {pid} still alive {SIGKILL_CONFIRM_SECS}s after SIGKILL; "
            "refusing to release its state",
        )
        sys.exit(1)
    with _ownership_guard():
        if _release_if_ours(target):
            log_quiet("OK", f"PID {pid} stopped")


def _cleanup_state() -> None:
    PID_FILE.unlink(missing_ok=True)
    LOCK_FILE.unlink(missing_ok=True)
    BUILD_INFO.unlink(missing_ok=True)


def _cancel_claim() -> None:
    """Delete the ownership group (pid + lock + build-info) as one step.

    Callers MUST hold the guard and MUST have established ownership (stale or
    zombie generation, or a claim they just made) — this is the only place the
    canonical artifacts disappear.
    """
    _cleanup_state()


def _release_if_ours(target: ObservedInstance) -> bool:
    """Clean the ownership group only while it still belongs to the observation.

    MUST be called under the guard. `_state_is_ours` is the single ownership
    predicate; its tokenless degradation also covers state that carries a
    persisted identity but no publication generation (a manually rewritten
    marker), so `stop` never leaves the canonical pointer of the instance it
    terminated behind. Returns False, leaving the group untouched, when a newer
    publication owns it (so a concurrent `start` / `restart` keeps its
    instance).
    """
    if _state_is_ours(target):
        _cancel_claim()
        return True
    if _state_generation() is None:
        log("SYS", "state was already released; nothing to clean up")
    else:
        log("SYS", "state is owned by a newer instance; leaving it untouched")
    return False


def cmd_restart(args: argparse.Namespace) -> None:
    """Graceful restart: drain the old process completely, then start.

    SIGTERM stops the old instance from accepting new connections; the wait
    below has **no deadline and never escalates to SIGKILL**, so responses that
    were already in flight (a model stream can take minutes) finish before the
    new instance binds the port. The bounded `stop` remains the explicit
    emergency path; this command deliberately does not inherit it.

    Concurrency: the guard is only taken for the snapshot + signal, the final
    claim, and cleanup — never across the drain wait, so an explicit `stop` can
    still signal the draining PID. If another lifecycle operation replaced the
    instance while this one waited, the claim is abandoned (exit 1) instead of
    removing or killing the newer instance.
    """
    ensure_state_dirs()
    binary, config = _resolve_launch_files(args)
    log("SYS", "restart: stopping existing instance (if any)")

    with _ownership_guard():
        target = _observed_target(allow_missing=True)
        try:
            signalled = target is not None and _send_signal(
                target.identity, signal.SIGTERM
            )
        except ProbeUnavailable as exc:
            log(
                "ERR",
                f"cannot verify the recorded instance before SIGTERM ({exc}); "
                "refusing to signal, clean up or start a replacement",
            )
            sys.exit(1)

    if target is not None and signalled:
        pid = target.identity.pid
        log(
            "SYS",
            f"PID {pid}: draining in-flight requests (waiting for exit, "
            "no deadline)",
        )
        # Identity-scoped: a pid reused by an unrelated process counts as our
        # process having exited, so the wait never follows a stranger. A
        # persistently unreadable probe is *not* an exit either: fail closed
        # and keep the state instead of starting a replacement on a guess.
        try:
            _wait_for_exit(target.identity, deadline=None)
        except ProbeUnavailable as exc:
            log(
                "ERR",
                f"lost track of PID {pid} while draining ({exc}); refusing to "
                "start a replacement",
            )
            log(
                "SYS",
                "state kept — re-run `just test-env status`, then `stop` when "
                "the probe recovers",
            )
            sys.exit(1)
        with _ownership_guard():
            if not _state_is_ours(target):
                if _state_generation() is None:
                    # The drained generation's claim was released by another
                    # operation (e.g. the documented emergency `stop`). Nothing
                    # owns the state, so a fresh instance is the right outcome.
                    log(
                        "SYS",
                        "restart: the drained instance's state was released by "
                        "another operation; starting fresh",
                    )
                else:
                    log(
                        "ERR",
                        "restart: the instance was republished by another "
                        "lifecycle operation while this one waited; leaving it "
                        "untouched",
                    )
                    log(
                        "SYS",
                        "restart: nothing was killed or removed — check "
                        "`just test-env status`",
                    )
                    sys.exit(1)
            else:
                _cancel_claim()
            log("SYS", "restart: starting fresh instance")
            _start_locked(binary, config)
        log_quiet("OK", f"PID {pid} exited before start")
        return

    # Nothing was draining (no state, or the observed process was already
    # gone): claim + start, same guarded transition as a plain `start`.
    with _ownership_guard():
        log("SYS", "restart: starting fresh instance")
        _start_locked(binary, config)


def cmd_status(_args: Optional[argparse.Namespace] = None) -> None:
    # 1. The recorded state is classified before anything is reported, so a
    #    reused pid (or an unverifiable legacy pointer) is never presented as a
    #    healthy instance.
    recorded = _classify_state()
    if recorded.status == STATE_ABSENT:
        log("ERR", "no test-env state (`.test-env/pid` missing)")
        sys.exit(1)
    if recorded.status == STATE_INVALID:
        log("ERR", f"corrupt test-env state: {recorded.detail}")
        sys.exit(1)
    if recorded.status == STATE_UNPUBLISHED:
        log(
            "ERR",
            "`.test-env/lock` holds a publication claim without a pid pointer; "
            "an interrupted start may have spawned an unrecorded exec shim — "
            "confirm nothing runs (`ps -ef | grep test_env_exec`) and remove "
            "`.test-env/{lock,pid,build-info.json}` by hand",
        )
        sys.exit(1)
    if recorded.status == STATE_DANGLING:
        log(
            "ERR",
            "`.test-env/lock` holds a complete publication record but "
            "`.test-env/pid` is missing; inspect by hand",
        )
        sys.exit(1)

    pid = recorded.pid
    # Read-only report: never guess, and never fail the whole status read on an
    # unanswerable probe — but say plainly what could not be verified.
    state = {
        STATE_OURS: "alive (identity verified)",
        STATE_GONE: "DEAD (recorded identity confirms it exited)",
        STATE_LEGACY: (
            "alive, but no recorded identity (unverifiable — a reused pid "
            "cannot be told apart from the gateway; verify by hand)"
        ),
        STATE_UNCONFIRMED: (
            "unknown (publication never completed; the recorded pid may be an "
            "unreaped exec shim — verify by hand)"
        ),
        STATE_UNKNOWN: f"unknown ({recorded.detail})",
    }[recorded.status]

    # 2. build-info.json is best-effort metadata. Treat missing/unreadable
    #    as "partial state" rather than failing the whole status read.
    info = None
    if BUILD_INFO.exists():
        try:
            info = json.loads(BUILD_INFO.read_text())
        except (OSError, json.JSONDecodeError):
            pass

    print("== test-env status ==")
    print(f"PID:        {pid if pid is not None else '(none)'}  ({state})")
    if recorded.identity is not None:
        print(f"Identity:   {recorded.identity.token}  ({recorded.identity.source})")
    else:
        print(
            "Identity:   (not recorded — state written before identities were "
            "recorded in `lock`)"
        )

    if info is None:
        print("(build-info.json unavailable — partial state)")
    else:
        try:
            started = datetime.fromisoformat(
                info["started_at"].replace("Z", "+00:00")
            )
            uptime_secs = max(
                0.0, (datetime.now(timezone.utc) - started).total_seconds()
            )
            h = int(uptime_secs // 3600)
            m = int((uptime_secs % 3600) // 60)
            s = int(uptime_secs % 60)
            print(f"Started:    {info['started_at']}")
            print(f"Uptime:     {h:02d}:{m:02d}:{s:02d}")
        except (KeyError, ValueError):
            print("(build-info.json started_at unparseable)")
        print(f"Binary:     {info.get('binary_path', '?')}")
        if "binary_mtime" in info:
            print(f"  mtime:    {info['binary_mtime']}")
        if "binary_size_bytes" in info:
            print(f"  size:     {info['binary_size_bytes']} bytes")
        print(f"Config:     {info.get('config_path', '?')}")
        if "config_mtime" in info:
            print(f"  mtime:    {info['config_mtime']}")

    # 3. Find the latest rolling log file (logs/sag.log.*).
    log_files = sorted(
        PROJECT_ROOT.glob(LOG_GLOB),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    latest_log = log_files[0] if log_files else None

    print()
    # stderr capture: surface it if present (e.g. a startup panic).
    if STDERR_LOG.exists():
        stderr_size = STDERR_LOG.stat().st_size
        if stderr_size:
            print(f"== stderr ({STDERR_LOG}, {stderr_size} bytes) ==")
            try:
                with open(STDERR_LOG, "rb") as err_f:
                    err_f.seek(0, os.SEEK_END)
                    err_f.seek(max(0, err_f.tell() - 4096))
                    tail = err_f.read().decode("utf-8", errors="replace").splitlines()[-20:]
                for line in tail:
                    print(f"  {line}")
            except OSError as exc:
                print(f"  (could not read: {exc})")
        print()
    if latest_log:
        print(f"== log tail (last 20 of {latest_log}) ==")
        try:
            with open(latest_log, "rb") as log_f:
                log_f.seek(0, os.SEEK_END)
                size = log_f.tell()
                log_f.seek(max(0, size - 4096))
                tail = log_f.read().decode("utf-8", errors="replace").splitlines()[-20:]
            for line in tail:
                print(f"  {line}")
        except OSError as exc:
            print(f"  (could not read: {exc})")
    else:
        print(f"  (no log files matching {LOG_GLOB})")


# ── entrypoint ────────────────────────────────────────────────────────────


def main() -> None:
    parser = argparse.ArgumentParser(description="SAG test-env launcher")
    sub = parser.add_subparsers(dest="cmd")

    p_start = sub.add_parser("start", help="spawn sag binary (rejects duplicate)")
    p_start.add_argument(
        "--binary", help=f"override binary path (default: {DEFAULT_BINARY})"
    )
    p_start.add_argument(
        "--config", help=f"override config path (default: {DEFAULT_CONFIG})"
    )

    sub.add_parser(
        "stop",
        help="SIGTERM (5s grace) → SIGKILL the running test-env (emergency path)",
    )

    p_restart = sub.add_parser(
        "restart",
        help="graceful restart: SIGTERM, wait for exit (no deadline), then start",
    )
    p_restart.add_argument("--binary")
    p_restart.add_argument("--config")

    sub.add_parser("status", help="print pid / uptime / binary metadata / log tail")

    args = parser.parse_args()

    dispatch = {
        "start": cmd_start,
        "stop": cmd_stop,
        "restart": cmd_restart,
        "status": cmd_status,
    }
    if args.cmd not in dispatch:
        # Default to status when called with no subcommand.
        cmd_status()
        return
    dispatch[args.cmd](args)


if __name__ == "__main__":
    main()
