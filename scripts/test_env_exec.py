#!/usr/bin/env python3
"""Ready-gated exec shim for `scripts/test-env.py`.

The launcher spawns this shim with the *read* end of a pipe and sends exactly
one byte only after the instance has been fully published (numeric pid pointer
+ identity record). Therefore:

- byte received → `execv` the sag binary **in this same pid**. An exec does not
  change the process incarnation (`/proc/<pid>/stat` start time / `ps` lstart),
  so the identity recorded during the handshake stays valid for the gateway,
  and nothing was ever started before it was published.
- EOF first → the launcher died (or deliberately aborted) before publication,
  so this exits without starting anything. An interrupted `start` can therefore
  never leave an untracked gateway behind.

No `preexec_fn` is involved: the pipe fd is handed over with `pass_fds` and
everything else arrives through argv.
"""

import os
import sys

# Distinct, grep-able status meaning "the launcher never released us".
EXIT_NO_LAUNCHER = 70
EXIT_BAD_USAGE = 64
EXIT_EXEC_FAILED = 126


def main(argv):
    if len(argv) < 3:
        print(
            "test_env_exec: usage: <ready-fd> <binary> [args...]",
            file=sys.stderr,
        )
        return EXIT_BAD_USAGE
    try:
        ready_fd = int(argv[1])
    except ValueError:
        print(f"test_env_exec: bad ready fd {argv[1]!r}", file=sys.stderr)
        return EXIT_BAD_USAGE

    command = argv[2:]
    try:
        released = os.read(ready_fd, 1)
    except OSError as exc:
        print(f"test_env_exec: cannot read the ready pipe: {exc}", file=sys.stderr)
        return EXIT_NO_LAUNCHER
    finally:
        try:
            os.close(ready_fd)
        except OSError:
            pass

    if not released:
        return EXIT_NO_LAUNCHER
    try:
        os.execv(command[0], command)
    except OSError as exc:
        print(f"test_env_exec: cannot exec {command[0]}: {exc}", file=sys.stderr)
        return EXIT_EXEC_FAILED
    raise AssertionError("unreachable: os.execv returned")


if __name__ == "__main__":
    sys.exit(main(sys.argv))
