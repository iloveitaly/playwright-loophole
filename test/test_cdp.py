import base64
import http.client
import json
import os
import signal
import socket
import struct
import subprocess
import time
from pathlib import Path

import pytest
from playwright.sync_api import expect

ENTRYPOINT = "/usr/local/bin/docker-entrypoint.sh"
LOOPHOLE_CDP = "/usr/local/bin/loophole-cdp"

DEFAULT_CDP_PORT = 9222
REMOTE_CDP_HOST = "chrome-dev.loophole.internal"
REMOTE_CDP_URL = f"http://{REMOTE_CDP_HOST}:{DEFAULT_CDP_PORT}"
MAPPED_HTTPS_URL = "https://one.loophole.test"
CUSTOM_ORIGIN = "https://devtools-client.example"
PNG_HEADER = b"\x89PNG\r\n\x1a\n"


def cdp_environment(tmp_path: Path, **overrides: str) -> dict[str, str]:
    return {
        **os.environ,
        "HOME": str(tmp_path),
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "LOOPHOLE_ENABLED": "1",
        "LOOPHOLE_CA_CERT": "",
        "LOOPHOLE_MAP": "",
        "LOOPHOLE_MAP_FILE": "",
        "LOOPHOLE_CHISEL_PORT": "3001",
        "LOOPHOLE_CDP_PORT": str(DEFAULT_CDP_PORT),
        **overrides,
    }


def wait_for_tcp_port(host: str, port: int, process: subprocess.Popen[str], timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise AssertionError(f"process exited early ({process.returncode})")
        try:
            with socket.create_connection((host, port), timeout=0.5):
                return
        except OSError:
            time.sleep(0.1)
    raise AssertionError(f"timed out waiting for {host}:{port}")


def http_request(
    host: str,
    port: int,
    method: str,
    path: str,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    connection = http.client.HTTPConnection(host, port, timeout=10)
    try:
        connection.request(method, path, headers=headers or {})
        response = connection.getresponse()
        body = response.read()
        response_headers = {key.lower(): value for key, value in response.getheaders()}
        return response.status, response_headers, body
    finally:
        connection.close()


def send_masked_ws_text(sock: socket.socket, payload: str) -> None:
    data = payload.encode("utf-8")
    mask_key = b"\x12\x34\x56\x78"
    header = bytearray([0x81])
    length = len(data)
    if length < 126:
        header.append(0x80 | length)
    elif length < 65_536:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", length))
    header.extend(mask_key)
    masked = bytes(byte ^ mask_key[idx % 4] for idx, byte in enumerate(data))
    sock.sendall(bytes(header) + masked)


def recv_exact(sock: socket.socket, count: int) -> bytes:
    buffer = bytearray()
    while len(buffer) < count:
        chunk = sock.recv(count - len(buffer))
        if not chunk:
            raise EOFError("unexpected EOF on websocket")
        buffer.extend(chunk)
    return bytes(buffer)


def recv_ws_text(sock: socket.socket) -> str:
    first, second = recv_exact(sock, 2)
    assert (first & 0x0F) == 1
    length = second & 0x7F
    if length == 126:
        length = struct.unpack("!H", recv_exact(sock, 2))[0]
    elif length == 127:
        length = struct.unpack("!Q", recv_exact(sock, 8))[0]
    return recv_exact(sock, length).decode("utf-8")


def temp_cdp_dirs() -> set[Path]:
    return set(Path("/tmp").glob("loophole-cdp.*"))


def test_remote_cdp_json_endpoints_and_host_rewriting():
    # bare tcp healthcheck connect/close should not disrupt the proxy
    with socket.create_connection((REMOTE_CDP_HOST, DEFAULT_CDP_PORT), timeout=5):
        pass

    expected_host = f"{REMOTE_CDP_HOST}:{DEFAULT_CDP_PORT}"
    expected_ws_prefix = f"ws://{expected_host}/devtools/"

    status, headers, body = http_request(
        REMOTE_CDP_HOST,
        DEFAULT_CDP_PORT,
        "GET",
        "/json/version",
        headers={"Host": expected_host, "Accept-Encoding": "gzip, deflate"},
    )
    assert status == 200
    assert int(headers["content-length"]) == len(body)
    version = json.loads(body)
    assert version["webSocketDebuggerUrl"].startswith(f"{expected_ws_prefix}browser/")
    assert "HeadlessChrome" in version["Browser"] or "Chrome" in version["Browser"]

    for endpoint in ("/json", "/json/list"):
        status, headers, body = http_request(
            REMOTE_CDP_HOST,
            DEFAULT_CDP_PORT,
            "GET",
            endpoint,
            headers={"Host": expected_host},
        )
        assert status == 200
        assert int(headers["content-length"]) == len(body)
        targets = json.loads(body)
        assert targets
        assert all(
            target["webSocketDebuggerUrl"].startswith(expected_ws_prefix)
            for target in targets
            if "webSocketDebuggerUrl" in target
        )

    status, headers, body = http_request(
        REMOTE_CDP_HOST,
        DEFAULT_CDP_PORT,
        "PUT",
        "/json/new?about:blank",
        headers={"Host": expected_host},
    )
    assert status == 200
    assert int(headers["content-length"]) == len(body)
    created = json.loads(body)
    assert created["webSocketDebuggerUrl"].startswith(f"{expected_ws_prefix}page/")

    close_status, _, _ = http_request(
        REMOTE_CDP_HOST,
        DEFAULT_CDP_PORT,
        "GET",
        f"/json/close/{created['id']}",
        headers={"Host": expected_host},
    )
    assert close_status == 200


def test_remote_cdp_websocket_upgrade_and_splice():
    expected_host = f"{REMOTE_CDP_HOST}:{DEFAULT_CDP_PORT}"
    status, _, body = http_request(
        REMOTE_CDP_HOST,
        DEFAULT_CDP_PORT,
        "GET",
        "/json/version",
        headers={"Host": expected_host},
    )
    assert status == 200
    ws_url = json.loads(body)["webSocketDebuggerUrl"]
    ws_path = ws_url.split(expected_host, 1)[1]

    ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
    handshake = (
        f"GET {ws_path} HTTP/1.1\r\n"
        f"Host: {expected_host}\r\n"
        f"Origin: {CUSTOM_ORIGIN}\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {ws_key}\r\n"
        "Sec-WebSocket-Version: 13\r\n\r\n"
    ).encode("ascii")

    with socket.create_connection((REMOTE_CDP_HOST, DEFAULT_CDP_PORT), timeout=10) as sock:
        sock.settimeout(10)
        sock.sendall(handshake)
        response_head = bytearray()
        while b"\r\n\r\n" not in response_head:
            chunk = sock.recv(4096)
            assert chunk
            response_head.extend(chunk)
        assert response_head.startswith(b"HTTP/1.1 101 ")

        send_masked_ws_text(sock, json.dumps({"id": 1, "method": "Browser.getVersion"}))
        reply = json.loads(recv_ws_text(sock))
        assert reply["id"] == 1
        assert "product" in reply["result"]


def test_remote_cdp_playwright_trusts_localias_and_runs_full_chromium(playwright, artifacts):
    browser = playwright.chromium.connect_over_cdp(REMOTE_CDP_URL)
    try:
        context = browser.new_context()
        try:
            page = context.new_page()
            response = page.goto(MAPPED_HTTPS_URL)
            assert response is not None and response.status == 200
            assert response.json() == {"upstream": "one", "host": "one.loophole.test"}
            screenshot = artifacts / "service.png"
            page.screenshot(path=screenshot)
            assert screenshot.is_file() and screenshot.read_bytes().startswith(PNG_HEADER)

            # chrome://policy is only present in full Chromium, not chrome-headless-shell
            page.goto("chrome://policy")
            row = page.locator("policy-table").locator("policy-row").filter(has_text="QuicAllowed")
            expect(row).to_contain_text("false")
            expect(row).to_contain_text("OK")
        finally:
            context.close()
    finally:
        browser.close()


@pytest.mark.parametrize(
    ("cdp_port", "extra_env"),
    [
        ("0", {}),
        ("-1", {}),
        ("65536", {}),
        ("not-a-port", {}),
        ("9222\nmalicious", {}),
        ("80", {}),
        ("443", {}),
        ("3001", {}),
        ("9333", {"LOOPHOLE_CHISEL_PORT": "9333"}),
        ("", {"LOOPHOLE_CHISEL_PORT": "9222"}),
    ],
)
def test_invalid_cdp_ports_fail_immediately(tmp_path, cdp_port, extra_env):
    before_dirs = temp_cdp_dirs()
    result = subprocess.run(
        [LOOPHOLE_CDP],
        env=cdp_environment(tmp_path, LOOPHOLE_CDP_PORT=cdp_port, **extra_env),
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "ValueError" in result.stderr
    assert temp_cdp_dirs() == before_dirs


def test_custom_port_fallback_host_and_sigterm_cleanup(tmp_path):
    before_dirs = temp_cdp_dirs()
    custom_port = 9234
    process = subprocess.Popen(
        [LOOPHOLE_CDP],
        env=cdp_environment(
            tmp_path,
            LOOPHOLE_CDP_PORT=str(custom_port),
            LOOPHOLE_CHISEL_PORT="0",
        ),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        wait_for_tcp_port("127.0.0.1", custom_port, process, timeout=30)

        # HTTP/1.0 without a Host header falls back to 127.0.0.1:${LOOPHOLE_CDP_PORT}
        with socket.create_connection(("127.0.0.1", custom_port), timeout=5) as sock:
            sock.sendall(b"GET /json/version HTTP/1.0\r\n\r\n")
            raw_response = bytearray()
            while chunk := sock.recv(4096):
                raw_response.extend(chunk)
        _, raw_body = bytes(raw_response).split(b"\r\n\r\n", 1)
        version = json.loads(raw_body)
        assert version["webSocketDebuggerUrl"].startswith(f"ws://127.0.0.1:{custom_port}/devtools/")

        # default port should not be bound when overridden
        with socket.socket() as probe:
            assert probe.connect_ex(("127.0.0.1", DEFAULT_CDP_PORT)) != 0

        process.send_signal(signal.SIGTERM)
        assert process.wait(timeout=10) == 0
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()

    assert temp_cdp_dirs() == before_dirs
    assert not subprocess.run(["pgrep", "-f", "cdp-profile"], capture_output=True).stdout


def test_cdp_port_3001_allowed_when_chisel_disabled(tmp_path):
    process = subprocess.Popen(
        [LOOPHOLE_CDP],
        env=cdp_environment(
            tmp_path,
            LOOPHOLE_CDP_PORT="3001",
            LOOPHOLE_CHISEL_PORT="0",
        ),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        wait_for_tcp_port("127.0.0.1", 3001, process, timeout=30)
        process.send_signal(signal.SIGTERM)
        assert process.wait(timeout=10) == 0
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def test_listener_conflict_exits_nonzero_and_cleans_up(tmp_path):
    before_dirs = temp_cdp_dirs()
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        result = subprocess.run(
            [LOOPHOLE_CDP],
            env=cdp_environment(tmp_path, LOOPHOLE_CDP_PORT=str(port)),
            capture_output=True,
            text=True,
            timeout=30,
        )
    assert result.returncode != 0
    assert temp_cdp_dirs() == before_dirs
    assert not subprocess.run(["pgrep", "-f", "cdp-profile"], capture_output=True).stdout


def main_chromium_pid() -> int:
    pids = subprocess.check_output(["pgrep", "-f", "cdp-profile"], text=True).split()
    for raw_pid in pids:
        cmdline = Path(f"/proc/{raw_pid}/cmdline").read_bytes()
        # browser process has no --type= flag; renderer/gpu/zygote helpers do
        if b"--type=" not in cmdline:
            return int(raw_pid)
    raise AssertionError(f"main chromium process not found among {pids}")


def test_chromium_crash_tears_down_managed_entrypoint(tmp_path):
    before_dirs = temp_cdp_dirs()
    cdp_port = 9235
    process = subprocess.Popen(
        [ENTRYPOINT, LOOPHOLE_CDP],
        env=cdp_environment(
            tmp_path,
            LOOPHOLE_MAP='"managed-one:8000": crash.loophole.test',
            LOOPHOLE_CDP_PORT=str(cdp_port),
        ),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        wait_for_tcp_port("127.0.0.1", cdp_port, process, timeout=40)
        os.kill(main_chromium_pid(), signal.SIGKILL)
        returncode = process.wait(timeout=15)
        assert returncode != 0
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=10)

    assert temp_cdp_dirs() == before_dirs
    assert not subprocess.run(["pgrep", "-x", "localias"], capture_output=True).stdout
    assert not subprocess.run(["pgrep", "-x", "chisel"], capture_output=True).stdout
    assert not subprocess.run(["pgrep", "-f", "cdp-profile"], capture_output=True).stdout
