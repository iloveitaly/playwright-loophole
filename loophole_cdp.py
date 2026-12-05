#!/usr/bin/python3
"Run persistent headless Chromium behind a Host-rewriting CDP reverse proxy"

import asyncio
import http.client
import logging
import os
import signal
import subprocess
import sys
import time
from http import HTTPStatus
from pathlib import Path
from tempfile import TemporaryDirectory

HTTP_PORT = 80
HTTPS_PORT = 443
DEFAULT_CHISEL_PORT = 3001
DEFAULT_CDP_PORT = 9222
MAX_TCP_PORT = 65_535
LOOPBACK_HOST = "127.0.0.1"
BIND_ALL_HOST = "0.0.0.0"

STARTUP_TIMEOUT_SECONDS = 30
SHUTDOWN_TIMEOUT_SECONDS = 5
POLL_INTERVAL_SECONDS = 0.1
PROBE_TIMEOUT_SECONDS = 1
SPLICE_DRAIN_TIMEOUT_SECONDS = 1

HEADER_LIMIT_BYTES = 64 * 1024
COPY_BUFFER_BYTES = 64 * 1024
HEADER_TERMINATOR = b"\r\n\r\n"
LINE_TERMINATOR = b"\r\n"

PROFILE_DIR_NAME = "cdp-profile"
ACTIVE_PORT_FILENAME = "DevToolsActivePort"
TEMP_DIR_PREFIX = "loophole-cdp."
JSON_PATH_PREFIX = "/json"
PLAYWRIGHT_EXECUTABLE_SCRIPT = (
    'process.stdout.write(require("playwright").chromium.executablePath())'
)

HOP_BY_HOP_REQUEST_HEADERS = frozenset({"host", "connection", "keep-alive", "transfer-encoding"})
HOP_BY_HOP_RESPONSE_HEADERS = frozenset(
    {"connection", "keep-alive", "transfer-encoding", "content-length"}
)
NO_BODY_STATUSES = frozenset({HTTPStatus.NO_CONTENT, HTTPStatus.NOT_MODIFIED})
METHODS_WITH_BODY = frozenset({"POST", "PUT", "PATCH"})

log = logging.getLogger(__name__)


def read_cdp_port() -> int:
    "Read and validate LOOPHOLE_CDP_PORT against range and reserved ports"

    raw = os.environ.get("LOOPHOLE_CDP_PORT")
    if raw is None or raw == "":
        port = DEFAULT_CDP_PORT
    else:
        if not (raw.isascii() and raw.isdigit()):
            raise ValueError(f"Invalid LOOPHOLE_CDP_PORT: {raw}")
        port = int(raw)
        if not 1 <= port <= MAX_TCP_PORT:
            raise ValueError(f"Invalid LOOPHOLE_CDP_PORT: {raw}")

    reserved = {HTTP_PORT, HTTPS_PORT}
    raw_chisel_port = os.environ.get("LOOPHOLE_CHISEL_PORT")
    if raw_chisel_port is None or raw_chisel_port == "":
        reserved.add(DEFAULT_CHISEL_PORT)
    elif raw_chisel_port.isascii() and raw_chisel_port.isdigit():
        chisel_port = int(raw_chisel_port)
        if chisel_port > 0:
            reserved.add(chisel_port)

    if port in reserved:
        raise ValueError(f"LOOPHOLE_CDP_PORT conflicts with reserved port: {port}")

    return port


def discover_chromium_executable() -> Path:
    "Resolve full Chromium dynamically from the image's Playwright Node driver"

    output = subprocess.check_output(
        ["node", "-e", PLAYWRIGHT_EXECUTABLE_SCRIPT],
        text=True,
    ).strip()
    executable = Path(output)
    if not executable.is_file():
        raise FileNotFoundError(f"Chromium executable not found: {executable}")

    return executable


def build_chromium_command(executable: Path, profile_dir: Path) -> list[str]:
    return [
        str(executable),
        "--headless",
        "--no-sandbox",
        "--disable-gpu",
        "--hide-scrollbars",
        "--remote-allow-origins=*",
        f"--remote-debugging-address={LOOPBACK_HOST}",
        "--remote-debugging-port=0",
        f"--user-data-dir={profile_dir}",
        "about:blank",
    ]


def read_active_port(port_file: Path) -> int | None:
    if not port_file.is_file():
        return None

    lines = port_file.read_text().splitlines()
    if not lines:
        return None

    first_line = lines[0].strip()
    if not (first_line.isascii() and first_line.isdigit()):
        return None

    port = int(first_line)
    if not 1 <= port <= MAX_TCP_PORT:
        return None

    return port


def probe_cdp_version(port: int) -> bool:
    connection = http.client.HTTPConnection(LOOPBACK_HOST, port, timeout=PROBE_TIMEOUT_SECONDS)
    try:
        connection.request("GET", "/json/version")
        response = connection.getresponse()
        response.read()
        return response.status == HTTPStatus.OK
    except (OSError, http.client.HTTPException):
        return False
    finally:
        connection.close()


async def wait_chromium_ready(
    profile_dir: Path,
    chromium: asyncio.subprocess.Process,
    stop_event: asyncio.Event,
) -> int | None:
    "Poll DevToolsActivePort and /json/version until Chromium is ready or shutdown is requested"

    port_file = profile_dir / ACTIVE_PORT_FILENAME
    deadline = time.monotonic() + STARTUP_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        if stop_event.is_set():
            return None
        if chromium.returncode is not None:
            raise RuntimeError(f"Chromium exited before readiness (code {chromium.returncode}).")

        port = read_active_port(port_file)
        if port is not None:
            ready = await asyncio.to_thread(probe_cdp_version, port)
            if ready and chromium.returncode is None:
                return port

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=POLL_INTERVAL_SECONDS)
            return None
        except asyncio.TimeoutError:
            pass

    raise RuntimeError(f"Chromium CDP did not become ready within {STARTUP_TIMEOUT_SECONDS}s.")


def signal_group(pid: int, signum: int) -> None:
    try:
        os.killpg(pid, signum)
    except ProcessLookupError:
        pass


async def stop_chromium(chromium: asyncio.subprocess.Process) -> None:
    "Terminate Chromium's process group, escalating to SIGKILL after the shutdown timeout"

    if chromium.returncode is None:
        signal_group(chromium.pid, signal.SIGTERM)
        try:
            await asyncio.wait_for(chromium.wait(), timeout=SHUTDOWN_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            pass

    # also stop descendants when the parent Chromium process has already exited
    signal_group(chromium.pid, signal.SIGKILL)
    if chromium.returncode is None:
        await chromium.wait()


async def close_writer(writer: asyncio.StreamWriter) -> None:
    try:
        writer.close()
        await writer.wait_closed()
    except OSError:
        pass


def first_header(headers: list[tuple[str, str]], target_name: str) -> str | None:
    lowered = target_name.lower()
    for name, value in headers:
        if name.lower() == lowered:
            return value
    return None


def parse_header_lines(lines: list[str]) -> list[tuple[str, str]]:
    headers: list[tuple[str, str]] = []
    for line in lines:
        if ":" not in line:
            raise ValueError(f"Malformed HTTP header line: {line!r}")
        name, value = line.split(":", 1)
        headers.append((name.strip(), value.strip()))
    return headers


async def read_http_head(
    reader: asyncio.StreamReader,
) -> tuple[str, list[tuple[str, str]]] | None:
    "Read an HTTP start-line and header block, returning None on clean EOF"

    try:
        raw_head = await reader.readuntil(HEADER_TERMINATOR)
    except asyncio.IncompleteReadError as exc:
        if not exc.partial:
            return None
        raise

    lines = raw_head[: -len(HEADER_TERMINATOR)].decode("latin-1").split("\r\n")
    return lines[0], parse_header_lines(lines[1:])


async def read_chunked_body(reader: asyncio.StreamReader) -> bytes:
    "Decode an HTTP/1.1 chunked transfer-encoded body into raw bytes"

    chunks = bytearray()
    while True:
        size_line = await reader.readuntil(LINE_TERMINATOR)
        size = int(size_line.split(b";", 1)[0].strip(), 16)
        if size == 0:
            while True:
                trailer = await reader.readuntil(LINE_TERMINATOR)
                if trailer == LINE_TERMINATOR:
                    return bytes(chunks)
        chunks.extend(await reader.readexactly(size))
        await reader.readexactly(len(LINE_TERMINATOR))


def is_websocket_upgrade(headers: list[tuple[str, str]]) -> bool:
    upgrade = first_header(headers, "upgrade")
    if not upgrade:
        return False
    tokens = {token.strip().lower() for token in upgrade.split(",")}
    return "websocket" in tokens


def is_chunked(headers: list[tuple[str, str]]) -> bool:
    encoding = first_header(headers, "transfer-encoding")
    if not encoding:
        return False
    tokens = {token.strip().lower() for token in encoding.split(",")}
    return "chunked" in tokens


def should_close_connection(version: str, headers: list[tuple[str, str]]) -> bool:
    connection = first_header(headers, "connection")
    tokens = {token.strip().lower() for token in connection.split(",")} if connection else set()
    if "close" in tokens:
        return True
    return version == "HTTP/1.0" and "keep-alive" not in tokens


def should_rewrite_body(target: str) -> bool:
    path = target.split("?", 1)[0]
    return path.startswith(JSON_PATH_PREFIX)


def rewrite_json_body(body: bytes, internal_port: int, external_host: str) -> bytes:
    "Replace Chromium's loopback DevTools address with the client's Host header"

    replacement = external_host.encode("latin-1")
    rewritten = body.replace(f"{LOOPBACK_HOST}:{internal_port}".encode("ascii"), replacement)
    return rewritten.replace(f"localhost:{internal_port}".encode("ascii"), replacement)


async def pipe_stream(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while chunk := await reader.read(COPY_BUFFER_BYTES):
            writer.write(chunk)
            await writer.drain()
    except (ConnectionError, OSError, asyncio.CancelledError):
        pass
    finally:
        if writer.can_write_eof():
            try:
                writer.write_eof()
            except OSError:
                pass


async def forward_websocket_upgrade(
    start_line: str,
    headers: list[tuple[str, str]],
    internal_port: int,
    client_reader: asyncio.StreamReader,
    client_writer: asyncio.StreamWriter,
) -> None:
    "Forward a WebSocket upgrade handshake with rewritten Host and splice TCP bytes on 101"

    upstream_lines = [start_line, f"Host: {LOOPBACK_HOST}:{internal_port}"]
    for name, value in headers:
        if name.lower() == "host":
            continue
        upstream_lines.append(f"{name}: {value}")

    upstream_reader, upstream_writer = await asyncio.open_connection(
        LOOPBACK_HOST, internal_port, limit=HEADER_LIMIT_BYTES
    )
    try:
        upstream_writer.write(("\r\n".join(upstream_lines) + "\r\n\r\n").encode("latin-1"))
        await upstream_writer.drain()

        raw_response_head = await upstream_reader.readuntil(HEADER_TERMINATOR)
        client_writer.write(raw_response_head)
        await client_writer.drain()

        status_line = raw_response_head.split(LINE_TERMINATOR, 1)[0]
        status_parts = status_line.split(b" ", 2)
        if len(status_parts) < 2 or status_parts[1] != b"101":
            header_lines = (
                raw_response_head[: -len(HEADER_TERMINATOR)].decode("latin-1").split("\r\n")[1:]
            )
            response_headers = parse_header_lines(header_lines)
            content_length = first_header(response_headers, "content-length")
            if content_length is not None:
                error_body = await upstream_reader.readexactly(int(content_length))
                if error_body:
                    client_writer.write(error_body)
                    await client_writer.drain()
            return

        client_to_upstream = asyncio.create_task(pipe_stream(client_reader, upstream_writer))
        upstream_to_client = asyncio.create_task(pipe_stream(upstream_reader, client_writer))
        try:
            _, pending = await asyncio.wait(
                {client_to_upstream, upstream_to_client},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if pending:
                _, still_pending = await asyncio.wait(pending, timeout=SPLICE_DRAIN_TIMEOUT_SECONDS)
                for task in still_pending:
                    task.cancel()
                if still_pending:
                    await asyncio.gather(*still_pending, return_exceptions=True)
        finally:
            for task in (client_to_upstream, upstream_to_client):
                if not task.done():
                    task.cancel()
            await asyncio.gather(client_to_upstream, upstream_to_client, return_exceptions=True)
    finally:
        await close_writer(upstream_writer)


async def forward_http_request(
    method: str,
    target: str,
    headers: list[tuple[str, str]],
    body: bytes,
    internal_port: int,
    cdp_port: int,
    client_writer: asyncio.StreamWriter,
    close_client: bool,
) -> None:
    "Forward one HTTP request to Chromium, rewriting Host inbound and /json* bodies outbound"

    external_host = first_header(headers, "host") or f"{LOOPBACK_HOST}:{cdp_port}"
    rewrite = should_rewrite_body(target)

    upstream_headers: list[tuple[str, str]] = [
        ("Host", f"{LOOPBACK_HOST}:{internal_port}"),
    ]
    for name, value in headers:
        lowered = name.lower()
        if lowered in HOP_BY_HOP_REQUEST_HEADERS or lowered == "content-length":
            continue
        # avoid compressed /json* responses so byte-level URL replacement always matches
        if rewrite and lowered == "accept-encoding":
            continue
        upstream_headers.append((name, value))

    if body or method.upper() in METHODS_WITH_BODY:
        upstream_headers.append(("Content-Length", str(len(body))))
    upstream_headers.append(("Connection", "close"))

    upstream_reader, upstream_writer = await asyncio.open_connection(
        LOOPBACK_HOST, internal_port, limit=HEADER_LIMIT_BYTES
    )
    try:
        # chromium's embedded http server rejects HTTP/1.0 requests
        request_lines = [f"{method} {target} HTTP/1.1"]
        request_lines.extend(f"{name}: {value}" for name, value in upstream_headers)
        upstream_writer.write(("\r\n".join(request_lines) + "\r\n\r\n").encode("latin-1") + body)
        await upstream_writer.drain()

        response_head = await read_http_head(upstream_reader)
        if response_head is None:
            raise ConnectionError("Chromium closed connection before sending response headers.")
        status_line, response_headers = response_head
        status_code = int(status_line.split(" ", 2)[1])

        no_body = (
            method.upper() == "HEAD" or status_code in NO_BODY_STATUSES or 100 <= status_code < 200
        )
        if no_body:
            response_body = b""
        elif is_chunked(response_headers):
            response_body = await read_chunked_body(upstream_reader)
        else:
            content_length = first_header(response_headers, "content-length")
            if content_length is not None:
                response_body = await upstream_reader.readexactly(int(content_length))
            else:
                response_body = await upstream_reader.read()
    finally:
        await close_writer(upstream_writer)

    if rewrite and response_body:
        response_body = rewrite_json_body(response_body, internal_port, external_host)

    out_headers: list[tuple[str, str]] = []
    for name, value in response_headers:
        lowered = name.lower()
        if lowered in HOP_BY_HOP_RESPONSE_HEADERS:
            if method.upper() == "HEAD" and lowered == "content-length":
                out_headers.append((name, value))
            continue
        out_headers.append((name, value))

    if not no_body:
        out_headers.append(("Content-Length", str(len(response_body))))
    out_headers.append(("Connection", "close" if close_client else "keep-alive"))

    response_lines = [status_line]
    response_lines.extend(f"{name}: {value}" for name, value in out_headers)
    client_writer.write(
        ("\r\n".join(response_lines) + "\r\n\r\n").encode("latin-1") + response_body
    )
    await client_writer.drain()


async def handle_client(
    client_reader: asyncio.StreamReader,
    client_writer: asyncio.StreamWriter,
    internal_port: int,
    cdp_port: int,
) -> None:
    "Serve HTTP/1.1 requests and WebSocket upgrades on one accepted client connection"

    try:
        while True:
            head = await read_http_head(client_reader)
            if head is None:
                return

            start_line, headers = head
            parts = start_line.split(" ", 2)
            if len(parts) != 3:
                return
            method, target, version = parts

            if is_websocket_upgrade(headers):
                await forward_websocket_upgrade(
                    start_line, headers, internal_port, client_reader, client_writer
                )
                return

            if is_chunked(headers):
                body = await read_chunked_body(client_reader)
            else:
                content_length = first_header(headers, "content-length")
                body = (
                    await client_reader.readexactly(int(content_length))
                    if content_length is not None
                    else b""
                )

            close_client = should_close_connection(version, headers)
            await forward_http_request(
                method=method,
                target=target,
                headers=headers,
                body=body,
                internal_port=internal_port,
                cdp_port=cdp_port,
                client_writer=client_writer,
                close_client=close_client,
            )
            if close_client:
                return
    except (
        ConnectionError,
        OSError,
        asyncio.IncompleteReadError,
        asyncio.LimitOverrunError,
        ValueError,
        asyncio.CancelledError,
    ):
        pass
    finally:
        await close_writer(client_writer)


async def run_cdp_proxy(cdp_port: int) -> int:
    "Launch Chromium, wait for CDP readiness, and run the reverse proxy until exit or signal"

    executable = discover_chromium_executable()
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop_event.set)

    with TemporaryDirectory(prefix=TEMP_DIR_PREFIX) as directory:
        profile_dir = Path(directory) / PROFILE_DIR_NAME
        command = build_chromium_command(executable, profile_dir)
        chromium = await asyncio.create_subprocess_exec(*command, start_new_session=True)
        server: asyncio.AbstractServer | None = None
        active_clients: set[asyncio.Task[None]] = set()
        try:
            internal_port = await wait_chromium_ready(profile_dir, chromium, stop_event)
            if internal_port is None:
                return 0

            def accept_client(
                client_reader: asyncio.StreamReader,
                client_writer: asyncio.StreamWriter,
            ) -> None:
                task = asyncio.create_task(
                    handle_client(client_reader, client_writer, internal_port, cdp_port)
                )
                active_clients.add(task)
                task.add_done_callback(active_clients.discard)

            server = await asyncio.start_server(
                accept_client,
                host=BIND_ALL_HOST,
                port=cdp_port,
                reuse_address=True,
                limit=HEADER_LIMIT_BYTES,
            )
            log.info(
                "cdp proxy listening on %s:%d -> %s:%d",
                BIND_ALL_HOST,
                cdp_port,
                LOOPBACK_HOST,
                internal_port,
            )

            chromium_wait_task = asyncio.create_task(chromium.wait())
            stop_wait_task = asyncio.create_task(stop_event.wait())
            _, pending = await asyncio.wait(
                {chromium_wait_task, stop_wait_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

            if stop_event.is_set():
                return 0

            exit_code = chromium.returncode
            log.error("chromium exited unexpectedly (code %s)", exit_code)
            return exit_code if exit_code is not None and exit_code > 0 else 1
        finally:
            if server is not None:
                server.close()
            for task in list(active_clients):
                task.cancel()
            if active_clients:
                await asyncio.gather(*active_clients, return_exceptions=True)
            if server is not None:
                await server.wait_closed()
            await stop_chromium(chromium)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="[playwright-loophole] %(message)s")
    cdp_port = read_cdp_port()
    sys.exit(asyncio.run(run_cdp_proxy(cdp_port)))


if __name__ == "__main__":
    main()
