import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "test_slot_gate.py"


def run_gate(*args: str, timeout: float = 10.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


class TestSlotGateTest(unittest.TestCase):
    def test_fast_targeted_command_bypasses_busy_slot_while_empty_selector_does_not(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            ready = Path(tmp) / "holder.ready"
            # Hold slot-1 with a real background gate process
            holder = subprocess.Popen(
                [
                    sys.executable,
                    str(SCRIPT),
                    "--lock-dir",
                    str(lock_dir),
                    "--slots",
                    "1",
                    "--",
                    sys.executable,
                    "-c",
                    f"import pathlib, time; pathlib.Path({str(ready)!r}).write_text('ok'); time.sleep(5)",
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                deadline = time.monotonic() + 5.0
                while not ready.exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(ready.exists())

                fast = run_gate(
                    "--lock-dir",
                    str(lock_dir),
                    "--slots",
                    "1",
                    "--",
                    sys.executable,
                    "-c",
                    "import os; print('FAST', os.environ.get('TEST_SLOT_BYPASSED', ''))",
                    "-Dtest=FooTest",
                )
                self.assertEqual(fast.returncode, 0, fast.stderr)
                self.assertIn("FAST 1", fast.stdout)

                # Empty -Dtest= must NOT bypass the lock (times out waiting on busy slot)
                with self.assertRaises(subprocess.TimeoutExpired):
                    run_gate(
                        "--lock-dir",
                        str(lock_dir),
                        "--slots",
                        "1",
                        "--poll-interval",
                        "0.05",
                        "--",
                        sys.executable,
                        "-c",
                        "print('SHOULD_WAIT')",
                        "-Dtest=",
                        timeout=0.4,
                    )
            finally:
                holder.terminate()
                holder.wait(timeout=5)

    def test_heavy_command_serializes_with_single_slot_and_propagates_exit_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            timeline = Path(tmp) / "timeline.log"

            def worker(tag: str, exit_code: int) -> subprocess.CompletedProcess[str]:
                code = (
                    "import pathlib, time\n"
                    f"p = pathlib.Path({str(timeline)!r})\n"
                    f"with p.open('a') as f: f.write('{tag}:start\\n')\n"
                    "time.sleep(0.2)\n"
                    f"with p.open('a') as f: f.write('{tag}:end\\n')\n"
                    f"raise SystemExit({exit_code})\n"
                )
                return run_gate(
                    "--lock-dir",
                    str(lock_dir),
                    "--slots",
                    "1",
                    "--poll-interval",
                    "0.05",
                    "--label",
                    tag,
                    "--",
                    sys.executable,
                    "-c",
                    code,
                )

            results: dict[str, subprocess.CompletedProcess[str]] = {}
            t1 = threading.Thread(target=lambda: results.__setitem__("A", worker("A", 0)))
            t2 = threading.Thread(target=lambda: results.__setitem__("B", worker("B", 7)))
            t1.start()
            time.sleep(0.05)
            t2.start()
            t1.join()
            t2.join()

            self.assertEqual(results["A"].returncode, 0, results["A"].stderr)
            self.assertEqual(results["B"].returncode, 7, results["B"].stderr)
            events = timeline.read_text(encoding="utf-8").splitlines()
            self.assertIn(events, [["A:start", "A:end", "B:start", "B:end"], ["B:start", "B:end", "A:start", "A:end"]])

    def test_kernel_releases_slot_immediately_after_holder_sigkill_and_writes_new_owner(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            ready = Path(tmp) / "ready"
            holder = subprocess.Popen(
                [
                    sys.executable,
                    str(SCRIPT),
                    "--lock-dir",
                    str(lock_dir),
                    "--slots",
                    "1",
                    "--label",
                    "doomed",
                    "--",
                    sys.executable,
                    "-c",
                    f"import pathlib, time; pathlib.Path({str(ready)!r}).write_text('ok'); time.sleep(30)",
                ],
                stdin=subprocess.DEVNULL,
            )
            deadline = time.monotonic() + 5.0
            while not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(ready.exists())
            dead_pid = holder.pid
            holder.kill()
            holder.wait(timeout=5)

            proc = run_gate(
                "--lock-dir",
                str(lock_dir),
                "--slots",
                "1",
                "--label",
                "successor",
                "--poll-interval",
                "0.05",
                "--",
                sys.executable,
                "-c",
                f"import json, os, pathlib; o = json.loads(pathlib.Path({str(lock_dir / 'slot-1.lock')!r}).read_text()); "
                "print('RECLAIMED', o['label'], o['pid'], os.environ['TEST_SLOT_INDEX'], os.environ['TEST_ACTIVE_SLOTS'])",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("RECLAIMED successor", proc.stdout)
            self.assertNotIn(str(dead_pid), proc.stdout)
            self.assertIn(" 1 1", proc.stdout)

    def test_sigterm_kills_child_process_group_without_orphans_before_releasing_slot(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            grandchild_pid_file = Path(tmp) / "grandchild.pid"
            child_script = (
                "import pathlib, subprocess, sys, time\n"
                "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
                f"pathlib.Path({str(grandchild_pid_file)!r}).write_text(str(gc.pid))\n"
                "time.sleep(30)\n"
            )
            gate = subprocess.Popen(
                [
                    sys.executable,
                    str(SCRIPT),
                    "--lock-dir",
                    str(lock_dir),
                    "--slots",
                    "1",
                    "--",
                    sys.executable,
                    "-c",
                    child_script,
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            deadline = time.monotonic() + 5.0
            while not grandchild_pid_file.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(grandchild_pid_file.exists())
            gc_pid = int(grandchild_pid_file.read_text().strip())

            gate.send_signal(signal.SIGTERM)
            rc = gate.wait(timeout=5)
            self.assertEqual(rc, 128 + signal.SIGTERM)

            # Grandchild must not survive as an orphan
            time.sleep(0.1)
            with self.assertRaises(ProcessLookupError):
                os.kill(gc_pid, 0)

            # Slot must now be free
            next_run = run_gate(
                "--lock-dir",
                str(lock_dir),
                "--slots",
                "1",
                "--",
                sys.executable,
                "-c",
                "print('FREE_AGAIN')",
            )
            self.assertEqual(next_run.returncode, 0, next_run.stderr)
            self.assertIn("FREE_AGAIN", next_run.stdout)


if __name__ == "__main__":
    unittest.main()
