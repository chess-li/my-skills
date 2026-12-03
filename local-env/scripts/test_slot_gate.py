#!/usr/bin/env python3
"""Concurrency slot gate for .local-env/test in multi-agent worktree workflows.

Uses OS-level advisory file locks (fcntl.flock) on slot-{1..N}.lock so:
- There is zero TOCTOU race or stale-PID deadlocking (the OS kernel releases
  the lock immediately if a holder dies, even on SIGKILL).
- Fast targeted test commands bypass slot gating.
- Heavy commands run in their own process group; SIGINT/SIGTERM is forwarded to
  the entire process group and the slot is released only after the child exits.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path


def _is_fast_targeted_command(cmd: list[str]) -> bool:
    for idx, arg in enumerate(cmd):
        if arg.startswith("-Dtest=") or arg.startswith("-Dit.test="):
            if arg.split("=", 1)[1].strip():
                return True
        if arg in ("--tests", "-k") and idx + 1 < len(cmd) and cmd[idx + 1].strip():
            return True
    return False


def _read_owner(lock_file: Path) -> dict | None:
    try:
        data = json.loads(lock_file.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _count_active_slots(lock_dir: Path, slots: int, own_index: int) -> int:
    active = 1  # current process holds own_index
    for idx in range(1, slots + 1):
        if idx == own_index:
            continue
        lock_file = lock_dir / f"slot-{idx}.lock"
        if not lock_file.exists():
            continue
        fd = None
        try:
            fd = os.open(str(lock_file), os.O_RDWR)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
        except BlockingIOError:
            active += 1
        except OSError:
            pass
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
    return active


def _acquire_slot(
    lock_dir: Path,
    slots: int,
    label: str,
    cmd: list[str],
    poll_interval: float,
    notify_interval: float = 5.0,
) -> tuple[int, int, Path]:
    lock_dir.mkdir(parents=True, exist_ok=True)
    last_notice = 0.0
    while True:
        for idx in range(1, slots + 1):
            lock_file = lock_dir / f"slot-{idx}.lock"
            fd = os.open(str(lock_file), os.O_CREAT | os.O_RDWR, 0o644)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(fd)
                continue
            except OSError:
                os.close(fd)
                continue

            owner = {
                "pid": os.getpid(),
                "label": label,
                "started_at": time.time(),
                "cmd": " ".join(cmd)[:200],
            }
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, json.dumps(owner, ensure_ascii=False).encode("utf-8"))
            os.fsync(fd)
            return idx, fd, lock_file

        now = time.monotonic()
        if now - last_notice >= notify_interval:
            holders = []
            for idx in range(1, slots + 1):
                o = _read_owner(lock_dir / f"slot-{idx}.lock")
                if o:
                    holders.append(f"slot-{idx}:{o.get('label', '?')}(pid={o.get('pid', '?')})")
            print(
                f"[test-slot-gate] waiting for free slot (0/{slots} free; active: {', '.join(holders) or 'busy'})",
                file=sys.stderr,
                flush=True,
            )
            last_notice = now
        time.sleep(poll_interval)


def _terminate_process_group(proc: subprocess.Popen[bytes], signum: int, grace: float = 3.0) -> None:
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signum)
    except ProcessLookupError:
        return
    except OSError:
        try:
            proc.terminate()
        except OSError:
            pass
    try:
        proc.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            pass


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    if "--" in raw:
        sep = raw.index("--")
        gate_args, cmd = raw[:sep], raw[sep + 1 :]
    else:
        gate_args, cmd = raw, []

    parser = argparse.ArgumentParser(
        description="Concurrency slot gate for heavy test commands across worktrees."
    )
    parser.add_argument(
        "--lock-dir",
        default=str(Path(tempfile.gettempdir()) / "local-env-test-slots" / "default"),
        help="Shared directory for OS-level slot lock files.",
    )
    parser.add_argument("--slots", type=int, default=2, help="Max concurrent heavy test runs (0 disables gating).")
    parser.add_argument("--label", default=Path.cwd().name, help="Human-readable label for this caller/worktree.")
    parser.add_argument("--poll-interval", type=float, default=0.5, help="Polling interval in seconds.")
    parser.add_argument("--force-slot", action="store_true", help="Always acquire a slot even for targeted commands.")
    parser.add_argument("--fast", action="store_true", help="Explicitly bypass slot gating.")
    args = parser.parse_args(gate_args)

    if not cmd:
        print("error: missing command after '--'", file=sys.stderr)
        return 2

    env = os.environ.copy()
    if args.slots <= 0 or args.fast or (not args.force_slot and _is_fast_targeted_command(cmd)):
        env["TEST_SLOT_BYPASSED"] = "1"
        proc = subprocess.run(cmd, env=env, check=False)
        return proc.returncode

    lock_dir = Path(args.lock_dir)
    slot_index, fd, _lock_file = _acquire_slot(lock_dir, args.slots, args.label, cmd, max(0.05, args.poll_interval))

    child: subprocess.Popen[bytes] | None = None
    received_signal: int | None = None

    def handle_signal(signum: int, _frame: object) -> None:
        nonlocal received_signal
        received_signal = signum
        if child is not None:
            _terminate_process_group(child, signum)

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    try:
        env["TEST_SLOT_INDEX"] = str(slot_index)
        env["TEST_ACTIVE_SLOTS"] = str(_count_active_slots(lock_dir, args.slots, slot_index))
        env["TEST_SLOT_MAX"] = str(args.slots)
        child = subprocess.Popen(cmd, env=env, start_new_session=True)
        while True:
            rc = child.poll()
            if rc is not None:
                break
            if received_signal is not None:
                _terminate_process_group(child, received_signal)
                break
            try:
                child.wait(timeout=0.2)
            except subprocess.TimeoutExpired:
                continue
        if received_signal is not None:
            return 128 + received_signal
        return int(child.returncode or 0)
    finally:
        # Release lock ONLY after child process group has exited
        if child is not None and child.poll() is None:
            _terminate_process_group(child, signal.SIGKILL)
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
