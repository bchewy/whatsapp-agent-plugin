#!/usr/bin/env python3
"""Run the WhatsApp Agent Plugin checks against disposable local state."""

import asyncio
from contextlib import closing, contextmanager
from http.client import HTTPConnection
from importlib.metadata import version
import json
import os
from pathlib import Path
import secrets
import shlex
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import tomllib


SKILL = Path(__file__).resolve().parent
REPO = SKILL.parents[2]
VENDOR = REPO / "whatsapp/build/vendor/whatsapp-mcp"
BRIDGE = VENDOR / "whatsapp-bridge"
MCP = VENDOR / "whatsapp-mcp-server"
WATCHDOG = REPO / "whatsapp/scripts/watchdog.sh"
RUNTIME_PREFIX = "wa-verify-run-"
CHAT = "verification@g.us"
MEDIA_MESSAGE = "fixture-media"
MEDIA = "verification.txt"
MEDIA_BYTES = b"synthetic cached media\n"


def require(condition, detail):
    if not condition:
        raise RuntimeError(detail)


class Checks:
    def __init__(self, emit):
        self.emit = emit
        self.results = {}

    def fail(self, name, error):
        self.results[name] = False
        self.emit(f"FAIL {name} ({type(error).__name__}): {error}")

    @contextmanager
    def check(self, name):
        try:
            yield
        except (Exception, KeyboardInterrupt, asyncio.CancelledError) as error:
            self.fail(name, error)
            if not isinstance(error, Exception):
                raise
        else:
            self.results[name] = True
            self.emit(f"PASS {name}")

    def summarize(self):
        failures = [name for name, passed in self.results.items() if not passed]
        self.emit(f"SUMMARY: {len(self.results) - len(failures)} pass / {len(failures)} fail")
        if failures:
            self.emit(f"FAILED: {', '.join(failures)}")
        return int(bool(failures))


def run(emit, args, *, cwd, stdin=None, expected=(0,)):
    emit(f"$ (cd {shlex.quote(str(cwd))} && {shlex.join(args)})")
    result = subprocess.run(
        args, cwd=cwd, input=stdin, text=True, capture_output=True, check=False
    )
    for output in (result.stdout, result.stderr):
        if output.strip():
            emit(output.rstrip())
    emit(f"exit {result.returncode}")
    require(result.returncode in expected, f"Expected exit {' or '.join(map(str, expected))}")
    return result


@contextmanager
def bridge_process(emit, args, log_path, cwd):
    emit(f"$ {shlex.join(args)}")
    with log_path.open("w") as log:
        process = subprocess.Popen(args, cwd=cwd, stdout=log, stderr=subprocess.STDOUT)
        try:
            emit(f"Started PID {process.pid}")
            yield process
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            emit(f"Reaped PID {process.pid} (exit {process.returncode})")


def request(emit, path, expected, *, method="GET", auth="token", payload=None):
    headers = {"Content-Type": "application/json"}
    token = os.environ["WHATSAPP_BRIDGE_TOKEN"]
    if auth == "token":
        headers["X-WhatsApp-Bridge-Token"] = token
    elif auth == "bearer":
        headers["Authorization"] = f"Bearer {token}"
    with closing(HTTPConnection("127.0.0.1", int(os.environ["WHATSAPP_BRIDGE_PORT"]), timeout=3)) as conn:
        conn.request(method, path, body=payload, headers=headers)
        response = conn.getresponse()
        body = response.read().decode().strip()
    emit(f"{method} {path} ({auth}, body={payload}) -> HTTP {response.status} {body}")
    require(response.status == expected, f"{method} {path} expected HTTP {expected}")
    return body


def doctor(emit, process, port):
    for _ in range(50):
        require(process.poll() is None, "Offline REST harness exited before listening")
        listeners = subprocess.check_output(
            ["ss", "-H", "-ltnp", f"sport = :{port}"], text=True
        )
        if listeners:
            break
        time.sleep(0.1)
    require(f"127.0.0.1:{port} " in listeners and f"pid={process.pid}," in listeners,
            f"ss did not identify PID {process.pid} on the disposable loopback port")
    emit(f"$ ss -H -ltnp 'sport = :{port}'\n{listeners.rstrip()}")
    body = request(emit, "/api/health", 503)
    health = json.loads(body)
    require(all(health.get(key) is False for key in ("success", "connected", "logged_in")),
            "Offline health must report an unpaired client")


def drive_rest(checks):
    emit = checks.emit
    with checks.check("REST health missing token"):
        request(emit, "/api/health", 401, auth="none")
    with checks.check("REST health bearer token refusal"):
        request(emit, "/api/health", 401, auth="bearer")
    with checks.check("REST health method refusal"):
        request(emit, "/api/health", 405, method="POST")
    for route in (
        "send", "download", "events/backfill", "groups/info", "groups/invite-link",
        "groups/create", "groups/leave", "groups/participants/add", "groups/participants/remove",
    ):
        with checks.check(f"REST {route} missing token"):
            request(emit, f"/api/{route}", 401, method="POST", auth="none", payload="{}")
        with checks.check(f"REST {route} required fields"):
            request(emit, f"/api/{route}", 400, method="POST", payload="{}")

    for route, field, detail in (
        ("events/backfill", "chat_jid", "Client is not connected to WhatsApp"),
        ("groups/info", "group_jid", "Not connected to WhatsApp"),
    ):
        with checks.check(f"REST {route} disconnected refusal"):
            body = request(emit, f"/api/{route}", 500, method="POST",
                           payload=json.dumps({field: CHAT}))
            result = json.loads(body)
            require(result.get("success") is False and result.get("message") == detail,
                    f"Unexpected disconnected response from {route}")


def seed_store(store):
    when = "2025-01-01 12:00:00"
    with closing(sqlite3.connect(store / "messages.db")) as db, db:
        db.execute("INSERT INTO chats VALUES (?, ?, ?)", (CHAT, "Verification chat", when))
        db.execute(
            """INSERT INTO messages
               (id, chat_jid, sender, content, timestamp, is_from_me, media_type, filename)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (MEDIA_MESSAGE, CHAT, "fixture@s.whatsapp.net", "Verification caption", when, 0, "document", MEDIA),
        )
        db.execute(
            """INSERT INTO events (id, chat_jid, sender, timestamp, is_from_me, name, is_canceled)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            ("fixture-event", CHAT, "fixture@s.whatsapp.net", when, 0, "Verification event", 0),
        )
    cached_file = store / CHAT / MEDIA
    cached_file.parent.mkdir()
    cached_file.write_bytes(MEDIA_BYTES)
    return cached_file


def mcp_probe():
    # The SDK constructs the stdio child environment from an allowlist.
    keys = (
        "WHATSAPP_MCP_STORE_DIR", "WHATSAPP_BRIDGE_PORT", "WHATSAPP_BRIDGE_BIN",
        "WHATSAPP_BRIDGE_TOKEN", "WHATSAPP_BRIDGE_SUPPRESS_QR", "XDG_DATA_HOME",
        "XDG_STATE_HOME", "TMPDIR", "PYTHONDONTWRITEBYTECODE", "NO_PROXY", "no_proxy",
    )
    env = {key: os.environ[key] for key in keys}
    scratch = Path(env["TMPDIR"])
    require(scratch.parent == Path("/tmp") and scratch.name.startswith(RUNTIME_PREFIX)
            and scratch.resolve() == scratch
            and env["WHATSAPP_BRIDGE_SUPPRESS_QR"] == "1"
            and 0 < int(env["WHATSAPP_BRIDGE_PORT"]) < 65536 and env["WHATSAPP_BRIDGE_PORT"] != "8080",
            "MCP probe requires the isolated verification environment")
    for key, name in (
        ("WHATSAPP_MCP_STORE_DIR", "store"), ("WHATSAPP_BRIDGE_BIN", "whatsapp-bridge"),
        ("XDG_DATA_HOME", "data"), ("XDG_STATE_HOME", "state"),
    ):
        require(Path(env[key]).resolve() == scratch / name, f"Unexpected verification path for {key}")

    checks = Checks(print)
    with checks.check("MCP stdio session"):
        asyncio.run(drive_mcp(checks, env))
    (scratch / "mcp-results.json").write_text(json.dumps(checks.results))
    return int(not all(checks.results.values()))


async def drive_mcp(checks, env):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    emit = checks.emit
    params = StdioServerParameters(
        command=sys.executable, args=["-u", "main.py"], cwd=str(MCP),
        env=env,
    )
    async with asyncio.timeout(30), stdio_client(params) as (read, write), ClientSession(read, write) as session:
        with checks.check("MCP tool discovery"):
            info = await session.initialize()
            require(info.serverInfo.name == "whatsapp", "Unexpected MCP server")
            tools = await session.list_tools()
            emit(f"MCP {version('mcp')} server {info.serverInfo.name} tools/list -> "
                 + ", ".join(tool.name for tool in tools.tools))
        if not checks.results["MCP tool discovery"]:
            return

        async def call(name, **args):
            result = await session.call_tool(name, args)
            if result.isError:
                error = "\n".join(item.text for item in result.content if item.type == "text")
                raise RuntimeError(f"{name} {args} -> {error or 'MCP tool error'}")
            data = result.structuredContent
            require(data is not None, f"{name} returned no structured content")
            emit(f"MCP {name} {args} -> {json.dumps(data)}")
            return data.get("result", data)

        with checks.check("MCP list_chats empty index"):
            require(await call("list_chats") == [], "Expected an empty chat index")
        for tool, args, empty in (
            ("list_messages", {"include_context": False}, "No messages to display."),
            ("list_events", {}, "No events to display."),
        ):
            with checks.check(f"MCP {tool} empty index"):
                result = await call(tool, **args)
                require(result == [] or isinstance(result, str) and result.startswith(empty),
                        f"Expected an empty index from {tool}")

        with checks.check("Seed synthetic local index and cached file"):
            cached = seed_store(Path(env["WHATSAPP_MCP_STORE_DIR"]))
        if not checks.results["Seed synthetic local index and cached file"]:
            return

        with checks.check("MCP list_chats seeded index"):
            chats = await call("list_chats", query="Verification chat")
            require(len(chats) == 1 and chats[0]["jid"] == CHAT, "Fixture chat did not match")
        for tool, args, markers in (
            ("list_messages", {"query": "Verification caption", "include_context": False},
             (MEDIA_MESSAGE, "document", "Verification caption")),
            ("list_events", {"query": "Verification event"}, ("fixture-event", "Verification event")),
        ):
            with checks.check(f"MCP {tool} seeded index"):
                result = await call(tool, chat_jid=CHAT, **args)
                require(all(marker in json.dumps(result) for marker in markers),
                        f"Fixture did not match for {tool}")
        with checks.check("MCP backfill_events disconnected refusal"):
            backfill = await call("backfill_events", chat_jid=CHAT)
            require(backfill["success"] is False and "HTTP 503" in backfill["message"],
                    "Expected MCP backfill health refusal")

        fixture = {"message_id": MEDIA_MESSAGE, "chat_jid": CHAT}
        with checks.check("REST cached media"):
            body = request(emit, "/api/download", 200, method="POST", payload=json.dumps(fixture))
            result = json.loads(body)
            require(result["success"] is True and result["filename"] == MEDIA and Path(result["path"]) == cached
                    and cached.read_bytes() == MEDIA_BYTES, "REST did not return the existing cached fixture")
        with checks.check("MCP download_media cached fixture"):
            download = await call("download_media", **fixture)
            require(checks.results["REST cached media"], "The REST cached-media baseline failed")
            require(download.get("success") is True,
                    f"REST returned HTTP 200 and matching bytes; MCP returned {json.dumps(download)}")
            mcp_file = Path(download["file_path"])
            require(mcp_file == cached and mcp_file.read_bytes() == MEDIA_BYTES,
                    "MCP did not return the same cached path and bytes as REST")
    emit("MCP stdio session closed")


def drive_watchdog(checks, scratch):
    emit = checks.emit
    before = set(scratch.rglob("*"))
    suspect = "[Client WARN] Keepalive timed out\n"
    with checks.check("Watchdog scan-log keepalive warning"):
        emit(f"scan-log stdin: {suspect.strip()}")
        run(emit, ["bash", str(WATCHDOG), "scan-log"], cwd=scratch, stdin=suspect)
    with checks.check("Watchdog scan-log restart marker"):
        emit("scan-log stdin: the same warning followed by a restart marker")
        run(emit, ["bash", str(WATCHDOG), "scan-log"], cwd=scratch,
            stdin=suspect + "RESTART: fixture\n", expected=(1,))
    for log_suspect, action in (("1", "restart"), ("0", "ok")):
        with checks.check(f"Watchdog decide {action}"):
            decision = run(emit, [
                "env", "WHATSAPP_WATCHDOG_SIGNAL_STALE_SEC=1200", "WHATSAPP_WATCHDOG_STALE_SEC=3600",
                "WD_HEALTH_CODE=503", "WD_HEALTH_OK=0", "WD_ALIVE=1", "WD_STALE=1201",
                "WD_SINCE_RESTART=0", "WD_HAS_MARKER=0", f"WD_LOG_SUSPECT={log_suspect}",
                "WD_OUTDATED=0", "WD_OUTDATED_RECENT=0", "bash", str(WATCHDOG), "decide",
            ], cwd=scratch).stdout
            require(decision.startswith(action + "\t"), f"Expected watchdog action {action}")
    with checks.check("Watchdog pure modes filesystem"):
        require(set(scratch.rglob("*")) == before, "Watchdog left files in the disposable environment")


def configure_runtime(scratch):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    require(port != 8080, "Random port must differ from 8080")
    binary = scratch / "whatsapp-bridge"
    store = scratch / "store"
    os.environ.update(
        WHATSAPP_MCP_STORE_DIR=str(store), WHATSAPP_BRIDGE_PORT=str(port),
        WHATSAPP_BRIDGE_BIN=str(binary), XDG_DATA_HOME=str(scratch / "data"),
        XDG_STATE_HOME=str(scratch / "state"), TMPDIR=str(scratch),
        WHATSAPP_BRIDGE_SUPPRESS_QR="1", WHATSAPP_MCP_DEBUG_CONTENT="0",
        PYTHONDONTWRITEBYTECODE="1", NO_PROXY="127.0.0.1", no_proxy="127.0.0.1",
    )
    for key, path in (
        ("GOCACHE", "go-cache"), ("GOPATH", "go"), ("GOMODCACHE", "go/pkg/mod"),
        ("UV_CACHE_DIR", "uv-cache"), ("XDG_CACHE_HOME", "cache"),
    ):
        os.environ.setdefault(key, str(scratch / path))
    return port


def drive_bridge(checks, scratch, port, requirements):
    emit = checks.emit
    binary = scratch / "whatsapp-bridge"
    with checks.check("Production bridge build"):
        run(emit, ["go", "build", "-o", str(binary), "."], cwd=BRIDGE)
    if checks.results["Production bridge build"]:
        with checks.check("Production bridge unpaired startup"):
            startup_log = scratch / "startup.log"
            with bridge_process(emit, [str(binary)], startup_log, scratch) as process:
                require(process.wait(timeout=10) == 0, "Production bridge exited with an error")
            require("WhatsApp is not paired" in startup_log.read_bytes().decode(errors="replace"),
                    "Production bridge did not report the expected unpaired state")
            require((scratch / "store" / "messages.db").is_file(),
                    "Production bridge did not initialize its message store")
            require(not run(emit, ["ss", "-H", "-ltn", f"sport = :{port}"], cwd=REPO).stdout,
                    "Unexpected listener after the unpaired startup")
            emit("Production bridge initialized its store and exited without opening REST (WhatsApp is not paired)")

    harness = scratch / "offline-rest.test"
    with checks.check("Offline REST harness build"):
        overlay = scratch / "overlay.json"
        overlay.write_text(json.dumps({"Replace": {
            str(BRIDGE / "offline_rest_test.go"): str(SKILL / "offline_rest_test.go"),
        }}))
        run(emit, ["go", "test", "-c", "-overlay", str(overlay), "-o", str(harness), "."], cwd=BRIDGE)
    if not checks.results["Offline REST harness build"]:
        return

    rest_log = scratch / "offline-rest.log"
    with checks.check("Offline REST harness lifecycle"):
        try:
            with bridge_process(emit, [str(harness), "-test.run=^TestServeOfflineREST$"],
                                rest_log, scratch) as process:
                with checks.check("Offline REST doctor"):
                    doctor(emit, process, port)
                if checks.results["Offline REST doctor"]:
                    drive_rest(checks)
                    if checks.results["MCP dependencies"]:
                        run_mcp_probe(checks, scratch, requirements)
            require(process.returncode == 0, f"Offline REST harness exited with {process.returncode}")
        finally:
            if rest_log.is_file():
                for line in rest_log.read_text().splitlines():
                    emit(f"Offline REST harness log | {line}")


def run_mcp_probe(checks, scratch, requirements):
    with checks.check("MCP probe results"):
        probe = run(checks.emit, [
            "uv", "run", "--no-project", "--with", "mcp<2", "--with-requirements", str(requirements),
            "python", "-u", str(SKILL / "verify.py"), "--mcp-probe",
        ], cwd=MCP, expected=(0, 1))
        results = json.loads((scratch / "mcp-results.json").read_text())
        require(isinstance(results, dict) and results and all(type(value) is bool for value in results.values())
                and not checks.results.keys() & results.keys(), "Invalid MCP check results")
        checks.results.update(results)
        require(probe.returncode == int(not all(results.values())), "MCP probe exit did not match its check results")


def verify(checks, scratch):
    emit = checks.emit
    with checks.check("Configure disposable runtime"):
        port = configure_runtime(scratch)
    if not checks.results["Configure disposable runtime"]:
        return

    live_before = None
    live_command = ["ss", "-H", "-ltn", "sport = :8080"]
    with checks.check("Port 8080 baseline"):
        live_before = run(emit, live_command, cwd=REPO).stdout

    try:
        requirements = scratch / "mcp-requirements.txt"
        with checks.check("MCP dependencies"):
            project = tomllib.loads((MCP / "pyproject.toml").read_text())["project"]
            requirements.write_text("\n".join(project["dependencies"]) + "\n")

        drive_bridge(checks, scratch, port, requirements)
        drive_watchdog(checks, scratch)
        with checks.check("Go test suite"):
            run(emit, ["go", "test", "./..."], cwd=BRIDGE)
        if checks.results["MCP dependencies"]:
            with checks.check("Python test suites"):
                run(emit, [
                    "uv", "run", "--no-project", "--with", "pytest", "--with", "jsonschema",
                    "--with", "mcp<2", "--with-requirements", str(requirements),
                    "pytest", "-q", "-p", "no:cacheprovider", "tests", str(MCP / "tests"),
                ], cwd=REPO)
    finally:
        with checks.check("Disposable port released"):
            listener = run(emit, ["ss", "-H", "-ltn", f"sport = :{port}"], cwd=REPO).stdout
            require(not listener, "A listener remains on the disposable port")
        with checks.check("Port 8080 listeners unchanged"):
            live_after = run(emit, live_command, cwd=REPO).stdout
            require(live_before is not None, "Port 8080 baseline failed")
            before = sorted(line.split()[3:] for line in live_before.splitlines())
            after = sorted(line.split()[3:] for line in live_after.splitlines())
            require(before == after, "Port 8080 listeners changed during verification")


def main():
    token = secrets.token_hex(32)
    os.environ["WHATSAPP_BRIDGE_TOKEN"] = token
    try:
        evidence = tempfile.NamedTemporaryFile(
            mode="w", prefix="wa-verify-evidence-", suffix=".txt", dir="/tmp", delete=False
        )
    except OSError as error:
        checks = Checks(print)
        checks.fail("Open evidence transcript", error)
        return checks.summarize()

    with evidence:
        def emit(message):
            message = message.replace(token, "[redacted]")
            print(message, flush=True)
            print(message, file=evidence, flush=True)

        checks = Checks(emit)
        emit(f"Evidence file {evidence.name}")
        scratch = None
        try:
            with checks.check("Create disposable runtime"):
                scratch = Path(run(emit, ["mktemp", "-d", f"/tmp/{RUNTIME_PREFIX}XXXXXXXX"],
                                   cwd=REPO).stdout.strip())
            if scratch is not None:
                verify(checks, scratch)
        except (Exception, KeyboardInterrupt) as error:
            checks.fail("Verification runner", error)
        finally:
            if scratch is not None:
                with checks.check("Remove disposable runtime"):
                    shutil.rmtree(scratch)
                    require(not scratch.exists(), "Disposable runtime remains")
                    emit(f"Removed disposable runtime {scratch}")
        return checks.summarize()


if __name__ == "__main__":
    if sys.argv[1:] == ["--mcp-probe"]:
        sys.exit(mcp_probe())
    elif not sys.argv[1:]:
        def interrupt(_signum, _frame):
            raise KeyboardInterrupt

        signal.signal(signal.SIGTERM, interrupt)
        sys.exit(main())
    else:
        sys.exit("Usage: verify.py")
