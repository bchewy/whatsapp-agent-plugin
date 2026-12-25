"""Auto-start behaviour of scripts/ensure-bridge.sh, with a stub bridge.

Run from the repository root with:

    uv run --no-project --with pytest --with jsonschema pytest tests
"""

from __future__ import annotations

import os
import shutil
import signal
import socket
import subprocess
import time
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "whatsapp" / "scripts"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
def sandbox(tmp_path: Path):
    """The real scripts, except that start-bridge.sh only records its PID and waits."""
    scripts = tmp_path / "scripts"
    shutil.copytree(SCRIPTS, scripts)
    started = tmp_path / "started"
    (scripts / "start-bridge.sh").write_text(
        f'#!/usr/bin/env bash\necho "$$" >> "{started}"\nsleep 60 & wait\n'
    )
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "WHATSAPP_BRIDGE_PORT": str(_free_port()),
    }
    yield scripts / "ensure-bridge.sh", started, env
    if started.exists():
        for pid in started.read_text().split():
            try:
                os.killpg(int(pid), signal.SIGKILL)
            except ProcessLookupError:
                pass


def _start_and_wait(script: Path, started: Path, env: dict) -> subprocess.Popen:
    process = subprocess.Popen(
        ["bash", str(script)], env=env, start_new_session=True, stderr=subprocess.DEVNULL
    )
    deadline = time.monotonic() + 20
    while not started.exists() or not started.read_text().strip():
        assert time.monotonic() < deadline, "the stub bridge never started"
        time.sleep(0.05)
    return process


def test_bridge_survives_the_client_killing_its_process_group(sandbox) -> None:
    script, started, env = sandbox
    process = _start_and_wait(script, started, env)
    os.killpg(process.pid, signal.SIGTERM)
    process.wait(timeout=10)
    os.kill(int(started.read_text()), 0)  # raises if the bridge died too


def test_second_client_does_not_start_a_second_bridge(sandbox) -> None:
    script, started, env = sandbox
    process = _start_and_wait(script, started, env)
    os.killpg(process.pid, signal.SIGTERM)
    process.wait(timeout=10)

    result = subprocess.run(
        ["bash", str(script)], env=env, capture_output=True, text=True, timeout=30
    )
    assert result.returncode == 0
    assert "still starting" in result.stderr
    assert len(started.read_text().split()) == 1


def test_stale_lock_does_not_block_auto_start(sandbox) -> None:
    script, started, env = sandbox
    lock = Path(env["HOME"]) / ".cache" / "codex-whatsapp-plugin" / "bridge-start.lock"
    lock.mkdir(parents=True)
    old = time.time() - 3600
    os.utime(lock, (old, old))
    process = _start_and_wait(script, started, env)
    os.killpg(process.pid, signal.SIGTERM)
    process.wait(timeout=10)
