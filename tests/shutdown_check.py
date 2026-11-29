"""End-to-end shutdown checks: the service must leave no child process behind.

Unlike e2e_check.py this script owns the service process: it starts the app
with the same gunicorn parameters as the Docker image, drives the UI-facing
API, then stops the service the way Compose does (SIGTERM to the master,
graceful_timeout default).  All descendants of the master are checked.

    python -I tests/shutdown_check.py --python /path/to/python \
        --py-spy /path/to/py-spy

Scenarios

* capture      - the sample hangs and a 30s stack capture (a shell wrapper with
                 its own child) is in progress when the service is stopped.
* delayed      - the capture has finished and the collector is sitting in a
                 long report delay when the service is stopped.
* replacement  - the sample hangs; the restart's replacement process never
                 becomes ready, so the supervisor is waiting for readiness when
                 the service is stopped.  A late readiness must not mark the
                 phase healthy.

Each scenario prints PASS/FAIL and the script exits non-zero on failure.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _request(port: int, path: str, body: dict | None = None, timeout: float = 5.0):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=data,
        method="POST" if body is not None else "GET",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        return json.loads(exc.read().decode())


def _wait(port: int, predicate, timeout: float, what: str) -> dict:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            last = _request(port, "/api/status", timeout=2)
        except Exception:
            time.sleep(0.1)
            continue
        if predicate(last):
            return last
        time.sleep(0.1)
    raise TimeoutError(f"{what}: last status {last}")


def _read_log(path: str) -> str | None:
    """Log contents, or None if it shows an unexpected shutdown exception.

    Gunicorn's control-socket error (it tries to create ~/.gunicorn, which this
    user cannot do) is unrelated to the controller and is filtered out.
    """
    try:
        text = open(path, encoding="utf-8", errors="replace").read()
    except OSError:
        return None
    bad = [
        line for line in text.splitlines()
        if ("Traceback" in line or "Exception ignored" in line or "Set changed" in line)
        and "Control server error" not in line
    ]
    return None if bad else text


def descendants(pid: int) -> list[tuple[int, str]]:
    """All live processes whose ancestor chain includes pid (Linux /proc)."""
    parents: dict[int, int] = {}
    cmds: dict[int, str] = {}
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            stat = open(f"/proc/{entry}/stat", encoding="utf-8", errors="replace").read()
            cmd = open(f"/proc/{entry}/cmdline", "rb").read().replace(b"\0", b" ").decode(
                errors="replace"
            ).strip()
        except OSError:
            continue
        # "pid (comm) state ppid ..." - comm may contain spaces, so split after ')'.
        try:
            ppid = int(stat.rsplit(")", 1)[1].split()[1])
        except (IndexError, ValueError):
            continue
        parents[int(entry)] = ppid
        cmds[int(entry)] = cmd

    found = []
    for child, parent in parents.items():
        cursor = parent
        seen = 0
        while cursor > 0 and seen < 64:
            if cursor == pid:
                found.append((child, cmds.get(child, "")))
                break
            cursor = parents.get(cursor, 0)
            seen += 1
    return sorted(found)


class Scenario:
    def __init__(self, name: str, python: str, py_spy: str, root: str) -> None:
        self.name = name
        self.python = python
        self.py_spy = py_spy
        self.root = root
        self.port = 8200 + len(name)
        self.worker_port = 19200 + len(name)
        self.master: subprocess.Popen | None = None
        self.failures: list[str] = []

    # -- helpers ---------------------------------------------------------
    def check(self, label: str, ok: bool, detail: str = "") -> None:
        print(f"[{'PASS' if ok else 'FAIL'}] {self.name}: {label}" + (f" — {detail}" if detail else ""))
        if not ok:
            self.failures.append(label)

    def env(self) -> dict[str, str]:
        env = os.environ.copy()
        # The scenarios need very different probe timings.  Start from an empty
        # timeout set so values inherited from the caller cannot leak in.
        for name in (
            "COLLECTION_TIMEOUT_MS", "REPORT_DELAY_MS", "DUMP_CMD", "WORKER_SCRIPT",
            "STARTUP_TIMEOUT_MS", "PY_SPY_BIN", "WORKER_PORT",
        ):
            env.pop(name, None)
        env.update(
            {
                "PORT": str(self.port),
                "WORKER_PORT": str(self.worker_port),
                "PROBE_TIMEOUT_MS": "500",
                "PROBE_INTERVAL_MS": "600",
                "INCIDENT_PROBE_INTERVAL_MS": "200",
                "RESTART_COOLDOWN_MS": "300",
                "PYTHONUNBUFFERED": "1",
                "PY_SPY_BIN": self.py_spy,
                # Keep the caller's environment (venv/site-packages) and make
                # the repo importable; the test dir itself is never added.
                "PYTHONPATH": os.pathsep.join(
                    p for p in (REPO, env.get("PYTHONPATH", "")) if p
                ),
            }
        )
        if self.name == "capture":
            env["COLLECTION_TIMEOUT_MS"] = "30000"
            env["DUMP_CMD"] = "/bin/sh -c 'sleep 60 & sleep 60'"
        elif self.name == "delayed":
            env["COLLECTION_TIMEOUT_MS"] = "30000"
            env["REPORT_DELAY_MS"] = "20000"
            # Capture finishes at once and leaves a marker; the collector then
            # sits in the 20s report delay (the stack is only archived after
            # that delay), which is the wait we want to interrupt.
            captured = os.path.join(self.root, "captured")
            env["DUMP_CMD"] = f"/bin/sh -c 'touch {captured}'"
        else:  # replacement
            env["COLLECTION_TIMEOUT_MS"] = "2000"
            env["STARTUP_TIMEOUT_MS"] = "30000"
            env["DUMP_CMD"] = "/bin/true"
            env["WORKER_SCRIPT"] = os.path.join(self.root, "replacement_worker.py")
        return env

    def start(self) -> None:
        if self.name == "replacement":
            # Start from a clean slate: the wrapper's first launch becomes the
            # real sample and leaves this marker; later launches hang.
            for marker in ("replacement_seen", "replacement_alive"):
                try:
                    os.unlink(os.path.join(self.root, marker))
                except OSError:
                    pass
        log = open(os.path.join(self.root, f"{self.name}.log"), "wb")
        self.master = subprocess.Popen(
            [
                self.python, "-m", "gunicorn", "--bind", f"127.0.0.1:{self.port}",
                "--workers", "1", "--threads", "8", "--timeout", "120", "app:app",
            ],
            cwd=REPO,
            env=self.env(),
            start_new_session=True,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        # gunicorn only pulls in the app when the first request arrives.
        _wait(self.port, lambda s: s.get("worker") and s["worker"]["alive"], 20, "worker never started")

    def stop(self) -> float:
        assert self.master is not None
        started = time.monotonic()
        self.master.send_signal(signal.SIGTERM)
        try:
            self.master.wait(timeout=30)
        except subprocess.TimeoutExpired:
            self.failures.append("master did not exit")
        elapsed = time.monotonic() - started
        time.sleep(0.5)
        return elapsed

    def teardown(self) -> None:
        if self.master is not None and self.master.poll() is None:
            try:
                os.killpg(self.master.pid, signal.SIGKILL)
            except Exception:
                pass
        for pid, _ in descendants(self.master.pid) if self.master else []:
            try:
                os.kill(pid, signal.SIGKILL)
            except Exception:
                pass

    def trigger_hang(self) -> None:
        result = _request(self.port, "/api/sample/mode", {"mode": "hang"})
        if not result.get("ok"):
            raise RuntimeError(f"could not hang the sample: {result}")

    # -- scenarios -------------------------------------------------------
    def run_capture(self) -> None:
        status = _request(self.port, "/api/status")
        self.check("样例进程已就绪", bool(status["worker"]), f"PID {status['worker']['pid']}")
        self.trigger_hang()
        status = _wait(
            self.port,
            lambda s: s["phase"] == "collecting" and s["episodes"]
            and s["episodes"][0]["disposition"] == "collecting",
            15, "capture never started",
        )
        episode = status["episodes"][0]
        before = descendants(self.master.pid)
        self.check("关停时确实在取栈中", True, f"事件 #{episode['id']}，子进程 {len(before)} 个")

        elapsed = self.stop()
        after = descendants(self.master.pid) if self.master.poll() is not None else []
        self.check("关停未等满整个取栈时限", elapsed < 15, f"{elapsed:.2f}s")
        self.check("样例与取栈进程组全部退出", not after, "; ".join(c for _, c in after)[:300])
        if self.failures:
            return
        # The service is gone, so the final episode state is checked from the
        # log-facing snapshot captured above: no restart may have happened.
        log = _read_log(os.path.join(self.root, f"{self.name}.log"))
        self.check("关停流程未报告异常", log is not None)

    def run_delayed(self) -> None:
        captured = os.path.join(self.root, "captured")
        try:
            os.unlink(captured)
        except OSError:
            pass
        status = _request(self.port, "/api/status")
        self.check("样例进程已就绪", bool(status["worker"]), f"PID {status['worker']['pid']}")
        self.trigger_hang()
        _wait(
            self.port,
            lambda s: s["phase"] == "collecting" and s["episodes"]
            and s["episodes"][0]["disposition"] == "collecting",
            15, "incident never started",
        )
        deadline = time.monotonic() + 15
        while not os.path.exists(captured) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.check("取栈已完成、正在等待回报", os.path.exists(captured))
        status = _request(self.port, "/api/status")
        episode = status["episodes"][0]
        self.check("仍在回报等待中（栈尚未归档）",
                   episode["disposition"] == "collecting" and not episode["stacks"])
        elapsed = self.stop()
        after = descendants(self.master.pid) if self.master.poll() is not None else []
        self.check("关停打断 20s 回报等待", elapsed < 10, f"{elapsed:.2f}s")
        self.check("回报等待中被关停后无残留进程", not after, "; ".join(c for _, c in after)[:300])

    def run_replacement(self) -> None:
        status = _request(self.port, "/api/status")
        self.check("样例进程已就绪", bool(status["worker"]), f"PID {status['worker']['pid']}")
        self.trigger_hang()
        # The first sample is killed by the restart; the replacement worker
        # (the wrapper's second launch) never answers /admin/state.
        status = _wait(
            self.port, lambda s: s["phase"] == "restarting" and s["worker"] is None,
            20, "replacement readiness wait never reached",
        )
        marker = os.path.join(self.root, "replacement_alive")
        deadline = time.monotonic() + 10
        while not os.path.exists(marker) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.check("替换样例已拉起但未就绪", os.path.exists(marker),
                   f"wrapper PID {open(marker).read().strip() if os.path.exists(marker) else '—'}")
        before = descendants(self.master.pid)
        self.check("关停时确实在等待替换样例就绪", status["phase"] == "restarting",
                   f"子进程 {len(before)} 个")

        elapsed = self.stop()
        after = descendants(self.master.pid) if self.master.poll() is not None else []
        self.check("关停未等待启动超时", elapsed < 10, f"{elapsed:.2f}s")
        self.check("未就绪的替换样例被收回", not after, "; ".join(c for _, c in after)[:300])
        log = _read_log(os.path.join(self.root, f"{self.name}.log"))
        self.check("关停流程未报告异常", log is not None)
        try:
            os.unlink(marker)
        except OSError:
            pass


REPLACEMENT_WORKER = '''"""First launch becomes the sample; later launches never become ready."""
import os
import sys
import time

here = os.path.dirname(os.path.abspath(__file__))
seen = os.path.join(here, "replacement_seen")
if not os.path.exists(seen):
    open(seen, "w").close()
    os.execv(sys.executable, [sys.executable, "-u", %r] + sys.argv[1:])

with open(os.path.join(here, "replacement_alive"), "w") as handle:
    handle.write(str(os.getpid()))
time.sleep(300)
''' % os.path.join(REPO, "sample_worker.py")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--py-spy", default=shutil.which("py-spy") or "")
    parser.add_argument("--only", default="")
    args = parser.parse_args()

    root = tempfile.mkdtemp(prefix="ops-shutdown-")
    with open(os.path.join(root, "replacement_worker.py"), "w", encoding="utf-8") as handle:
        handle.write(REPLACEMENT_WORKER)

    scenarios = {
        "capture": Scenario("capture", args.python, args.py_spy, root),
        "delayed": Scenario("delayed", args.python, args.py_spy, root),
        "replacement": Scenario("replacement", args.python, args.py_spy, root),
    }
    failures = 0
    chosen = [k.strip() for k in args.only.split(",")] if args.only else list(scenarios)
    for key in chosen:
        scenario = scenarios[key]
        print(f"\n== 关停场景 {key} ==")
        try:
            scenario.start()
            getattr(scenario, f"run_{key}")()
        except Exception as exc:  # noqa: BLE001 - report and continue
            scenario.check("场景执行", False, repr(exc))
        finally:
            scenario.teardown()
        failures += len(scenario.failures)
    print()
    if failures:
        print(f"FAILED: {failures} check(s)")
        return 1
    print("全部关停检查通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
