"""Shutdown checks: no sample/capture child may outlive stop().

Run with:  python -I -m unittest discover -s tests -p 'test_*.py' -v
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import ops_controller as ops  # noqa: E402


def alive(proc: subprocess.Popen) -> bool:
    return proc.poll() is None


def spawn_sleeper() -> subprocess.Popen:
    return subprocess.Popen(
        ["sleep", "30"],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


class ShutdownTests(unittest.TestCase):
    def setUp(self) -> None:
        self.config = ops.Config(
            worker_script="sample_worker.py",
            port=1,                       # nothing listens: probes fail fast
            probe_timeout=0.05,
            probe_interval=0.01,
            incident_probe_interval=0.01,
            collection_timeout=30.0,
            restart_cooldown=0.0,
            startup_timeout=30.0,
        )
        self.ctl = ops.OpsController(self.config)
        self._procs: list[subprocess.Popen] = []

    def tearDown(self) -> None:
        for proc in self._procs:
            if proc.poll() is None:
                # Never killpg here: the default sleeper shares our process
                # group, so that would kill the test runner itself.
                proc.kill()
            try:
                proc.wait(timeout=3)
            except Exception:
                pass

    def _sleeper(self) -> subprocess.Popen:
        proc = spawn_sleeper()
        self._procs.append(proc)
        return proc

    def test_stop_during_capture_kills_capture_group_and_does_not_restart(self) -> None:
        sample = self._sleeper()
        instance = ops.WorkerInstance(
            generation=1, pid=sample.pid, port=self.config.port,
            started_at=time.time(), proc=sample,
        )
        self.ctl._instance = instance
        self.ctl._generation = 1
        # A wrapper that spawns a child, so "the whole group" is meaningful.
        self.config.dump_command = ["/bin/sh", "-c", "sleep 30 & sleep 30"]

        incident = threading.Thread(
            target=self.ctl._run_incident, args=(instance, "探测超时"), daemon=True
        )
        incident.start()
        deadline = time.monotonic() + 5
        while not self.ctl._captures and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(self.ctl._captures, "capture never started")
        capture = next(iter(self.ctl._captures))
        pgid = os.getpgid(capture.pid)

        started = time.monotonic()
        self.ctl.stop()
        elapsed = time.monotonic() - started

        self.assertLess(elapsed, 8.0, "stop waited for the whole collection timeout")
        incident.join(timeout=5)
        self.assertFalse(incident.is_alive(), "incident thread still running")
        self.assertFalse(alive(capture), "capture process alive after stop")
        self.assertFalse(alive(sample), "sample process alive after stop")
        self.assertIsNone(self.ctl._instance)
        self.assertEqual(self.ctl._phase, "stopped")
        with self.assertRaises(ProcessLookupError):
            os.killpg(pgid, 0)
        # The incident must not have restarted anything.
        episode = self.ctl._episodes[0]
        self.assertNotIn(episode.disposition, {"restarted", "kept", "restart_failed"})
        self.assertEqual(episode.disposition, "aborted")
        self.assertIn("停止", episode.reason)

    def test_stop_while_replacement_waits_for_readiness_reaps_it(self) -> None:
        blocked = threading.Event()
        spawned: list[subprocess.Popen] = []

        def fake_spawn(generation: int) -> ops.WorkerInstance:
            proc = self._sleeper()
            spawned.append(proc)
            with self.ctl._lock:
                self.ctl._procs.add(proc)
            # Simulate a slow readiness wait: it only notices shutdown at the
            # very end and then still reports "ready" (the late readiness).
            blocked.wait(10)
            return ops.WorkerInstance(
                generation=generation, pid=proc.pid, port=self.config.port,
                started_at=time.time(), proc=proc,
            )

        self.ctl._spawn_worker = fake_spawn  # type: ignore[method-assign]
        errors: list[BaseException] = []

        def ensure() -> None:
            try:
                self.ctl._ensure_worker()
            except BaseException as exc:  # noqa: BLE001 - recorded for the assertion
                errors.append(exc)

        worker = threading.Thread(target=ensure, daemon=True)
        worker.start()
        deadline = time.monotonic() + 5
        while not spawned and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(spawned, "replacement was never spawned")

        self.ctl.stop()
        blocked.set()
        worker.join(timeout=5)

        self.assertFalse(worker.is_alive(), "readiness wait was not interrupted")
        self.assertFalse(alive(spawned[0]), "unready replacement outlived stop")
        self.assertIsNone(self.ctl._instance)
        self.assertNotIn(self.ctl._phase, {"healthy", "starting", "restarting"})
        self.assertTrue(errors and isinstance(errors[0], ops.OpsError))

    def test_late_readiness_cannot_publish_healthy_after_stop(self) -> None:
        proc = self._sleeper()

        def fake_spawn(generation: int) -> ops.WorkerInstance:
            with self.ctl._lock:
                self.ctl._procs.add(proc)
            # Shutdown starts while the readiness check is still running; the
            # check then "succeeds".  That late success must not win.
            self.ctl._stop.set()
            return ops.WorkerInstance(
                generation=generation, pid=proc.pid, port=self.config.port,
                started_at=time.time(), proc=proc,
            )

        self.ctl._spawn_worker = fake_spawn  # type: ignore[method-assign]
        with self.assertRaises(ops.OpsError):
            self.ctl._ensure_worker()

        self.assertIsNone(self.ctl._instance)
        self.assertNotEqual(self.ctl._phase, "healthy")
        self.assertFalse(alive(proc), "late replacement process was not reaped")

    def test_stop_requested_before_restart_keeps_process_and_skips_spawn(self) -> None:
        sample = self._sleeper()
        instance = ops.WorkerInstance(
            generation=1, pid=sample.pid, port=self.config.port,
            started_at=time.time(), proc=sample,
        )
        self.ctl._instance = instance
        self.ctl._generation = 1
        episode = self._episode(instance)
        episode.probes.append(
            {"started_at": episode.triggered_at + 0.1, "ok": False, "error": "探测超时", "stale": False}
        )
        self.ctl._stop.set()

        with mock.patch.object(self.ctl, "_spawn_worker") as spawn:
            self.ctl._decide(instance, episode)

        spawn.assert_not_called()
        self.assertIs(self.ctl._instance, instance, "process must be left to stop()")
        self.assertEqual(episode.disposition, "aborted")
        self.assertIn("停止", episode.reason)

    def _episode(self, inst: ops.WorkerInstance) -> ops.Episode:
        now = time.time()
        return ops.Episode(
            id=1, generation=inst.generation, pid=inst.pid, port=inst.port,
            cause="探测超时", triggered_at=now, triggered_mono=time.monotonic(),
            deadline_at=now + 1, deadline_mono=time.monotonic() + 1,
            collection_timeout=1.0,
        )

    def test_stop_is_idempotent(self) -> None:
        self.ctl.stop()
        self.ctl.stop()
        self.assertEqual(self.ctl._phase, "stopped")
        self.assertEqual(self.ctl._procs, set())
        self.assertEqual(self.ctl._captures, set())

    def test_start_after_stop_does_not_revive_supervisor(self) -> None:
        # A request arriving after stop() must not restart a supervisor (and
        # spawn a new sample) while the service is going away.
        self.ctl.stop()
        with mock.patch.object(threading.Thread, "start") as start:
            self.ctl.start()
        start.assert_not_called()
        self.assertTrue(self.ctl._stop.is_set())
        self.assertEqual(self.ctl._phase, "stopped")


if __name__ == "__main__":
    unittest.main()
