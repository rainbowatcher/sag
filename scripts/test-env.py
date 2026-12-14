#!/usr/bin/env python3
"""SAG test-env launcher — keeps a release sag binary running in steady state.

Subcommands
-----------
start
    Spawn `./target/release/sag gateway.test.toml` detached, write
    `.test-env/{pid, build-info.json}`. The sag binary follows the XDG
    Base Directory spec (sag-core/src/paths.rs); the launcher overrides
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
    calls cannot both proceed past the lock check. On any failure during
    start, lock + pid + build-info are removed. A stale / zombie pid and its
    associated lock/build-info are cleared together, as one claim, so a dead
    instance can never block a fresh start.

stop
    Read `.test-env/pid` → SIGTERM the recorded PID, wait up to 5s for
    graceful exit, then SIGKILL. Cleans up lock + pid + build-info.
    This bounded escalation is the **emergency** path: it truncates
    in-flight responses instead of letting them finish. Two independent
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
    instance only starts after the old one is gone. If start fails, also
    clean up state. `restart` tolerates a missing pid file (nothing to stop)
    so it can bring up a fresh instance even when no prior service exists.

    Every state transition (snapshot, signal, cleanup, claim/publication) is
    serialized by a short `flock` on `.test-env/guard`, but the guard is
    released for the whole drain wait — so an explicit `stop` can still signal
    the draining PID. If another lifecycle operation replaced the instance
    while a restart waited, the restart exits 1 without touching the newer
    instance (no duplicate / untracked spawn).

status (default when no subcommand given)
    Print pid / started_at / uptime / binary mtime + size / config path +
    config mtime / last 20 log lines (from the latest rolling log file).
    Exits 1 if no `.test-env/pid`.

This script does NOT trigger compilation. To rebuild the binary:
    just build-test

State under `.test-env/`:
    pid           — text file containing the current SAG process PID
                     (canonical pointer; written BEFORE build-info.json)
    lock          — created atomically with O_EXCL; signals "instance owned"
    build-info.json — machine-readable summary of the launch
    guard         — stable inode for the cross-process `flock` that serializes
                     state transitions; never deleted (a recreated file would
                     be a different inode and two launchers could both hold it)
    xdg/          — XDG_* override root (config / data / state); the whole
                     tree is gitignored alongside `.test-env/`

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
from typing import NamedTuple, Optional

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

# `stop` only: SIGTERM → SIGKILL escalation deadline (emergency path).
SIGTERM_GRACE_SECS = 5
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


def _token_from_stat(pid: int) -> Optional[str]:
    """`/proc/<pid>/stat` start time; `None` = no such process or a zombie.

    A missing stat file is the kernel's way of saying "no such pid"; any other
    read error, or a line we cannot parse, is [`ProbeUnavailable`].
    """
    path = PROC_ROOT / str(pid) / "stat"
    try:
        stat = path.read_text()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ProbeUnavailable(f"cannot read {path}: {exc}") from exc
    _, sep, rest = stat.rpartition(")")
    fields = rest.split()
    # 20 fields from state (3) through starttime (22).
    if not sep or len(fields) < 20:
        raise ProbeUnavailable(f"unparsable {path}: {stat[:120]!r}")
    if fields[0] == "Z":
        return None
    return f"proc-starttime:{fields[19]}"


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


def _acquire_lock() -> None:
    """Atomically create the lock marker, or exit 1 if it already exists.

    The marker carries a fresh publication token (a UUID): together with the
    pid file it is the launcher's *generation*, the value that gates cleanup
    and republication (see `_state_generation`). Writing it here — while the
    caller holds the guard — is what makes each claim unique; nothing is
    derived from filesystem metadata (inodes are recyclable).
    """
    token = uuid.uuid4().hex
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
        os.write(fd, token.encode())
    finally:
        os.close(fd)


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

    The whole claim is one guarded transition: classify the recorded
    instance → clear a stale/zombie group (pid + lock + build-info together,
    never the pid file alone) → `O_EXCL` lock with a fresh publication token →
    spawn → pid file → build-info. A concurrent launcher therefore can never observe a
    half-published claim or start a duplicate, and an orphaned lock left by an
    interrupted run is cleared together with the pid that made it orphaned.
    """
    # 1. Pre-check: a recorded pid that's still running means a real instance.
    #    A zombie counts as exited (see `pid_running`), so a container's
    #    unreaped corpse cannot block a fresh start.
    if PID_FILE.exists():
        try:
            existing = int(PID_FILE.read_text().strip())
        except (ValueError, OSError):
            existing = None
        try:
            running = existing is not None and pid_running(existing)
        except ProbeUnavailable as exc:
            log(
                "ERR",
                f"cannot determine whether PID {existing} is still running "
                f"({exc}); refusing to clear its state or start",
            )
            sys.exit(1)
        if running:
            log(
                "ERR",
                f"test-env already running with PID {existing}. "
                "Run `python3 scripts/test-env.py stop` first "
                "(or `just test-env-stop`).",
            )
            sys.exit(1)
        log("SYS", "previous pid file was stale; clearing")
        _cancel_claim()
    elif LOCK_FILE.exists() or BUILD_INFO.exists():
        # A lock / build-info without a pid is orphaned: under the guard no
        # cooperating launcher is mid-publication. Clear the whole group so
        # the O_EXCL claim below cannot collide with a corpse of the previous
        # run.
        log("SYS", "orphaned lock/build-info without a pid; clearing")
        _cancel_claim()

    # 2. Atomic claim (O_EXCL) — unreachable under the guard unless a
    #    non-cooperating writer created the marker.
    _acquire_lock()

    try:
        # 3. Spawn detached. The sag binary writes its own logs to
        #    daily-rotating files under `logs/` via tracing-appender;
        #    we redirect stdout to DEVNULL so the launcher does
        #    not interfere with file-based logging. stderr is captured
        #    to `.test-env/stderr.log` (truncated on each start) so
        #    panics / non-tracing errors are never silently lost.
        #    start_new_session=True puts sag in its own process group
        #    so SIGTERM targets only sag. `close_fds=True` (the POSIX
        #    default, made explicit) keeps the child from inheriting the
        #    guard fd — otherwise it would keep the flock alive after this
        #    process released it.
        stderr_handle = open(STDERR_LOG, "w")
        proc = subprocess.Popen(
            [str(binary), str(config)],
            cwd=PROJECT_ROOT,
            env=child_env(),
            stdout=subprocess.DEVNULL,
            stderr=stderr_handle,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )

        # 4. Write the canonical pointer (pid file) FIRST. After this point,
        #    `stop` and `status` will see sag as "real". build-info.json is
        #    metadata; partial-write here would still leave pid_file pointing
        #    at the live process. The generation that gates cleanup is the
        #    lock marker's token (written by `_acquire_lock` above), never
        #    filesystem metadata.
        PID_FILE.write_text(str(proc.pid))
        # Close the parent's copy of the stderr fd; the child keeps its own,
        #    so the file remains writable by the sag process.
        stderr_handle.close()

        # 5. Now write build-info.json with the pid resolved.
        info = {
            "pid": proc.pid,
            "started_at": now_rfc3339(),
            "binary_path": str(binary.resolve()),
            "binary_mtime": file_mtime_rfc3339(binary),
            "binary_size_bytes": binary.stat().st_size,
            "config_path": str(config.resolve()),
            "config_mtime": file_mtime_rfc3339(config),
        }
        BUILD_INFO.write_text(json.dumps(info, indent=2))

        log("OK", f"test-env launched: PID {proc.pid}")
        log("SYS", f"binary: {binary}")
        log("SYS", f"config: {config}")
        log("SYS", f"logs:   {LOGS_DIR}/sag.log.DATE (daily rotating)")
        log("SYS", f"stderr: {STDERR_LOG}")
        log("SYS", f"info:   {BUILD_INFO}")
    except Exception:
        log("ERR", "start failed; cleaning up lock / pid / build-info")
        _cancel_claim()
        raise


class ObservedInstance(NamedTuple):
    """What a lifecycle operation captured about the recorded instance.

    The two halves are deliberately independent:

    - `identity` — the OS-level pid *incarnation* (see [`ProcessIdentity`]).
      Gates polling and signalling only. A pid reused by an unrelated process
      makes it mismatch, which means "our process exited", never "a newer
      instance exists".
    - `generation` — the launcher's own publication token (see
      [`_state_generation`]). Gates cleanup and publication only, so state that
      was republished by a concurrent `start` / `restart` is never removed.
      `None` / `""` for legacy state written before tokens existed.
    """

    identity: ProcessIdentity
    generation: Optional[str]


def _read_recorded_pid() -> Optional[int]:
    """Parse `.test-env/pid`; `None` when it is missing or unparsable."""
    try:
        return int(PID_FILE.read_text().strip())
    except (OSError, ValueError):
        return None


def _state_generation() -> Optional[str]:
    """Publication token of the current ownership generation.

    `_acquire_lock` writes a fresh UUID into the `lock` marker on every claim,
    so the marker's content *is* the generation — unique per publication and
    independent of filesystem metadata (inodes are recyclable, so an inode is
    not a publication identity). Returns:

    - the token string while an instance owns the state;
    - `None` when there is no lock marker (the generation was released);
    - `""` for a legacy marker written before tokens existed.

    Read under the guard, so it cannot change between this check and the
    cleanup / publication it authorises.
    """
    try:
        return LOCK_FILE.read_text().strip()
    except FileNotFoundError:
        return None
    except OSError:
        return ""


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


def _observed_target(allow_missing: bool) -> Optional[ObservedInstance]:
    """Resolve the recorded instance to a live process identity.

    MUST be called under the guard. Returns `None` — after clearing the
    ownership group when it is stale — when there is nothing to stop: no pid
    file (an orphaned lock/build-info is cleared too), an unparsable pid file,
    or a recorded pid that no longer runs (exited / zombie). Exits 1 with an
    actionable error when the identity source cannot answer: "unknown" must
    never be acted on as "gone" (no signal, no cleanup).

    Both halves of the captured [`ObservedInstance`] are taken here, once:
    `identity` scopes every later wait / signal / force stop, `generation`
    scopes cleanup and publication. A stale pid file from an arbitrary legacy
    invocation has no recorded identity, so a number that was reused before
    this capture cannot be told apart from a real instance — `stop` would
    signal it (documented limit; nothing can fix the absence of an original
    identity).
    """
    if not PID_FILE.exists():
        if not allow_missing:
            log("ERR", "no pid file - nothing to stop")
            sys.exit(1)
        # A lock without a pid is always orphaned (the pid is the canonical
        # pointer). Clear stale lock/build-info so the next `start` isn't
        # blocked by a leftover lock from an interrupted run.
        if LOCK_FILE.exists() or BUILD_INFO.exists():
            log("SYS", "no pid file; clearing orphaned lock/build-info")
            _cancel_claim()
        else:
            log("SYS", "no pid file - nothing to stop (continuing)")
        return None

    try:
        pid = int(PID_FILE.read_text().strip())
    except (ValueError, OSError) as exc:
        log("ERR", f"corrupt pid file: {exc}")
        _cancel_claim()
        if not allow_missing:
            sys.exit(1)
        return None

    try:
        identity = _capture_identity(pid)
    except ProbeUnavailable as exc:
        # Unknown, not "gone": refuse to signal or delete anything.
        log(
            "ERR",
            f"cannot determine whether PID {pid} is running ({exc}); "
            "refusing to touch its state",
        )
        sys.exit(1)
    if identity is None:
        log("SYS", f"PID {pid} not running — clearing stale state")
        _cancel_claim()
        return None
    # No lock marker (pid-only state) or a legacy marker ⇒ `None` / `""`;
    # `_state_is_ours` then degrades to the numeric pointer.
    return ObservedInstance(identity, _state_generation())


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
        log("OK", f"PID {pid} exited gracefully")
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

    # SIGKILL is uninterceptible, but allow the kernel a moment to reap.
    time.sleep(0.5)
    with _ownership_guard():
        if _release_if_ours(target):
            log("OK", f"PID {pid} stopped")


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
    predicate, so a **PID-only (legacy) claim** — no `lock` marker at all, but
    the pid file still records the process we observed — is cleaned like any
    other generation; otherwise `stop` would terminate the gateway and leave
    its canonical pointer behind. Returns False, leaving the group untouched,
    when a newer publication owns it (so a concurrent `start` / `restart`
    keeps its instance).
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
        log("OK", f"PID {pid} exited before start")
        return

    # Nothing was draining (no state, or the observed process was already
    # gone): claim + start, same guarded transition as a plain `start`.
    with _ownership_guard():
        log("SYS", "restart: starting fresh instance")
        _start_locked(binary, config)


def cmd_status(_args: Optional[argparse.Namespace] = None) -> None:
    # 1. pid file is the canonical pointer; missing means no instance.
    if not PID_FILE.exists():
        log("ERR", "no test-env state (`.test-env/pid` missing)")
        sys.exit(1)

    try:
        pid = int(PID_FILE.read_text().strip())
    except (ValueError, OSError) as exc:
        log("ERR", f"corrupt pid file: {exc}")
        sys.exit(1)

    try:
        state = "alive" if pid_running(pid) else "DEAD"
    except ProbeUnavailable as exc:
        # Read-only report: never guess, and never fail the whole status read.
        state = f"unknown ({exc})"

    # 2. build-info.json is best-effort metadata. Treat missing/unreadable
    #    as "partial state" rather than failing the whole status read.
    info = None
    if BUILD_INFO.exists():
        try:
            info = json.loads(BUILD_INFO.read_text())
        except (OSError, json.JSONDecodeError):
            pass

    print("== test-env status ==")
    print(f"PID:        {pid}  ({state})")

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
