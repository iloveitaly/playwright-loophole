"Configure localias and supervise the selected proxy and container command"

import http.client
import ipaddress
import json
import logging
import os
import re
import signal
import socket
import ssl
import subprocess
import sys
import time
from collections.abc import Callable, Collection, Sequence
from http import HTTPStatus
from pathlib import Path
from tempfile import TemporaryDirectory

import click
import yaml

STARTUP_TIMEOUT = 30
SHUTDOWN_TIMEOUT = 5
POLL_INTERVAL = 0.1
PROBE_TIMEOUT = 1
HTTP_PORT = 80
HTTPS_PORT = 443
DEFAULT_PLAYWRIGHT_PORT = 3000
DEFAULT_CHISEL_PORT = 3001
LOOPBACK_HOST = "127.0.0.1"
CHISEL_BIND_HOST = "0.0.0.0"
MAX_DOMAIN_LENGTH = 253
MAX_TCP_PORT = 65_535
SIGNAL_EXIT_OFFSET = 128
CA_TRUST_COMMAND_PATH = Path("/usr/local/bin/loophole-trust-ca")
YAML_STRING_TAG = "tag:yaml.org,2002:str"
DOMAIN_LABEL = re.compile(
    r"""
    # begin with a letter or digit
    [a-z0-9]
    (?:
        # optional remainder permits internal hyphens, up to 63 characters total
        [a-z0-9-]{0,61}
        # the last character must also be a letter or digit
        [a-z0-9]
    )?
    """,
    re.IGNORECASE | re.VERBOSE,
)
"Match one DNS label while excluding punctuation that could alter Caddy configuration"

ENDPOINT = re.compile(
    r"""
    # capture either bracketed IPv6 or a hostname/IPv4 address
    (?P<host> \[ [0-9a-f:.]+ \] | [a-z0-9._-]+ )
    :
    # capture the port for range validation and loop detection
    (?P<port> [0-9]+ )
    """,
    re.IGNORECASE | re.VERBOSE,
)
"Separate the upstream host and port without resolving service names through DNS"

log = logging.getLogger(__name__)


def read_routes() -> dict[str, str]:
    "Read a string-to-string YAML map without silently accepting duplicate keys"

    inline = os.environ.get("LOOPHOLE_MAP")
    filename = os.environ.get("LOOPHOLE_MAP_FILE")
    if inline and filename:
        raise ValueError("Supply only one of LOOPHOLE_MAP and LOOPHOLE_MAP_FILE.")

    source = Path(filename).read_text() if filename else inline
    document = yaml.compose(source, Loader=yaml.SafeLoader)
    if not isinstance(document, yaml.MappingNode) or not document.value:
        raise ValueError("Route map must be a nonempty YAML mapping.")

    endpoints = set()
    routes = {}
    for key, value in document.value:
        if (
            not isinstance(key, yaml.ScalarNode)
            or not isinstance(value, yaml.ScalarNode)
            or key.tag != YAML_STRING_TAG
            or value.tag != YAML_STRING_TAG
        ):
            raise ValueError("Upstream endpoints and domains must be strings.")

        endpoint, domain = key.value, value.value.lower()
        if endpoint in endpoints or domain in routes:
            raise ValueError("Duplicate upstream endpoint or domain.")

        if len(domain) > MAX_DOMAIN_LENGTH or not all(
            DOMAIN_LABEL.fullmatch(part) for part in domain.split(".")
        ):
            raise ValueError(f"Invalid domain: {domain}")

        endpoints.add(endpoint)
        routes[domain] = endpoint
    assert_valid_endpoints(routes)
    return routes


def assert_valid_endpoints(routes: dict[str, str]) -> None:
    "Reject malformed targets and loops without resolving upstream DNS names"

    interfaces = json.loads(subprocess.check_output(["ip", "-j", "address"]))
    local_addresses = {info["local"] for iface in interfaces for info in iface["addr_info"]}
    for endpoint in routes.values():
        match = ENDPOINT.fullmatch(endpoint)
        if not match or not 1 <= int(match["port"]) <= MAX_TCP_PORT:
            raise ValueError(f"Invalid upstream: {endpoint}")

        host = match["host"].strip("[]").lower()
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            if match["host"].startswith("["):
                raise ValueError(f"Invalid IPv6 upstream: {endpoint}") from None
            address = None
        mapped = getattr(address, "ipv4_mapped", None)
        local = (
            host in local_addresses
            or host in routes
            or host == "localhost"
            or host.endswith(".localhost")
        )
        local = local or (address and (address.is_loopback or address.is_unspecified))
        if int(match["port"]) in (HTTP_PORT, HTTPS_PORT) and (
            local or (mapped and mapped.is_loopback)
        ):
            raise ValueError(f"Upstream would loop back to localias: {endpoint}")


def read_chisel_port() -> int | None:
    "Read and validate LOOPHOLE_CHISEL_PORT, returning None when disabled"

    raw = os.environ.get("LOOPHOLE_CHISEL_PORT")
    if raw is None or raw == "":
        port = DEFAULT_CHISEL_PORT
    else:
        if not (raw.isascii() and raw.isdigit()):
            raise ValueError(f"Invalid LOOPHOLE_CHISEL_PORT: {raw}")
        port = int(raw)
        if port > MAX_TCP_PORT:
            raise ValueError(f"Invalid LOOPHOLE_CHISEL_PORT: {raw}")
        if port == 0:
            return None

    reserved = {HTTP_PORT, HTTPS_PORT}
    raw_playwright_port = os.environ.get("PLAYWRIGHT_PORT")
    if raw_playwright_port is None or raw_playwright_port == "":
        reserved.add(DEFAULT_PLAYWRIGHT_PORT)
    elif raw_playwright_port.isascii() and raw_playwright_port.isdigit():
        reserved.add(int(raw_playwright_port))

    if port in reserved:
        raise ValueError(f"LOOPHOLE_CHISEL_PORT conflicts with reserved port: {port}")
    return port


def wait_ready(config: Path, domains: Collection[str], proxy: subprocess.Popen[bytes]) -> Path:
    "Warm on-demand certificates with TLS handshakes, without contacting upstreams"

    ca_path = Path(
        subprocess.check_output(
            ["localias", "--configfile", config, "debug", "cert"],
            text=True,
        ).strip()
    )
    deadline = time.monotonic() + STARTUP_TIMEOUT
    while time.monotonic() < deadline:
        if proxy.poll() is not None:
            raise RuntimeError("Localias exited before readiness.")
        try:
            context = ssl.create_default_context(cafile=ca_path)
            with socket.create_connection((LOOPBACK_HOST, HTTP_PORT), timeout=PROBE_TIMEOUT):
                pass
            for domain in domains:
                with socket.create_connection(
                    (LOOPBACK_HOST, HTTPS_PORT), timeout=PROBE_TIMEOUT
                ) as connection:
                    with context.wrap_socket(connection, server_hostname=domain):
                        pass
            return ca_path
        except OSError:
            time.sleep(POLL_INTERVAL)
    raise RuntimeError(f"Localias did not become ready within {STARTUP_TIMEOUT}s.")


def wait_chisel_ready(port: int, chisel: subprocess.Popen[bytes]) -> None:
    "Wait until the chisel server answers /health on loopback"

    deadline = time.monotonic() + STARTUP_TIMEOUT
    while time.monotonic() < deadline:
        if chisel.poll() is not None:
            raise RuntimeError("Chisel exited before readiness.")
        try:
            connection = http.client.HTTPConnection(LOOPBACK_HOST, port, timeout=PROBE_TIMEOUT)
            try:
                connection.request("GET", "/health")
                response = connection.getresponse()
                body = response.read().strip()
            finally:
                connection.close()
            if response.status == HTTPStatus.OK and body == b"OK" and chisel.poll() is None:
                return
        except (OSError, http.client.HTTPException):
            pass
        time.sleep(POLL_INTERVAL)
    raise RuntimeError(f"Chisel did not become ready within {STARTUP_TIMEOUT}s.")


def signal_group(process: subprocess.Popen[bytes], signum: int) -> None:
    try:
        os.killpg(process.pid, signum)
    except ProcessLookupError:
        pass


def stop(process: subprocess.Popen[bytes]) -> None:
    "Terminate a process group, escalating after the shutdown timeout"

    signal_group(process, signal.SIGTERM)
    try:
        process.wait(timeout=SHUTDOWN_TIMEOUT)
    except subprocess.TimeoutExpired:
        pass
    # also stop descendants when their parent has already exited
    signal_group(process, signal.SIGKILL)
    process.wait()


def supervise(
    command: Sequence[str],
    services: Sequence[tuple[str, Callable[[], bool]]],
) -> int:
    "Stop the command when any supervised service exits, and clean up descendants"

    with subprocess.Popen(command, start_new_session=True) as process:
        try:
            while (return_code := process.poll()) is None:
                for name, is_alive in services:
                    if not is_alive():
                        raise RuntimeError(f"{name} exited unexpectedly; stopping command.")
                time.sleep(POLL_INTERVAL)
            return return_code if return_code >= 0 else SIGNAL_EXIT_OFFSET - return_code
        finally:
            stop(process)


def run_managed(command: Sequence[str]) -> int:
    "Trust localias certificates and run optional chisel server before the container command"

    routes = read_routes()
    chisel_port = read_chisel_port()
    with TemporaryDirectory(prefix="loophole.") as directory:
        config = Path(directory) / "localias.yaml"
        config.write_text(yaml.safe_dump(routes, sort_keys=False))
        config.chmod(0o600)
        localias = ["localias", "--configfile", config]
        subprocess.run([*localias, "list", "--json"], check=True, stdout=subprocess.DEVNULL)
        chisel: subprocess.Popen[bytes] | None = None
        with subprocess.Popen([*localias, "run"], start_new_session=True) as proxy:
            try:
                ca_path = wait_ready(config, routes, proxy)
                subprocess.run([CA_TRUST_COMMAND_PATH, ca_path], check=True)
                log.info("localias https ready; generated ca trusted")
                services: list[tuple[str, Callable[[], bool]]] = [
                    ("Localias", lambda: proxy.poll() is None),
                ]
                if chisel_port is not None:
                    chisel = subprocess.Popen(
                        [
                            "chisel",
                            "server",
                            "--host",
                            CHISEL_BIND_HOST,
                            "--port",
                            str(chisel_port),
                            "--reverse",
                        ],
                        start_new_session=True,
                    )
                    wait_chisel_ready(chisel_port, chisel)
                    log.info("chisel reverse tunnel server ready on port %d", chisel_port)
                    chisel_process = chisel
                    services.append(("Chisel", lambda: chisel_process.poll() is None))
                else:
                    log.info("chisel reverse tunnel disabled (LOOPHOLE_CHISEL_PORT=0)")
                return supervise(command, services)
            finally:
                if chisel is not None:
                    stop(chisel)
                stop(proxy)


def is_relay_alive(pid: int) -> bool:
    "Check that HAProxy exists and is not a zombie"

    try:
        # daemonized HAProxy can be a zombie until tini reaps it
        status = Path(f"/proc/{pid}/status").read_text()
    except FileNotFoundError:
        return False

    state = next(line for line in status.splitlines() if line.startswith("State:"))
    return state.split()[1] != "Z"


def interrupted(signum: int, _frame) -> None:
    raise SystemExit(SIGNAL_EXIT_OFFSET + signum)


@click.command(context_settings={"allow_interspersed_args": False})
@click.argument("mode", type=click.Choice(["managed", "relay"]))
@click.argument("arguments", nargs=-1, type=click.UNPROCESSED, required=True)
def main(mode: str, arguments: tuple[str, ...]) -> None:
    "Run a managed proxy or monitor the existing host relay"

    logging.basicConfig(level=logging.INFO, format="[playwright-loophole] %(message)s")
    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGINT, interrupted)
    if mode == "managed":
        sys.exit(run_managed(arguments))

    pid, *command = arguments
    sys.exit(supervise(command, [("Proxy", lambda: is_relay_alive(int(pid)))]))


if __name__ == "__main__":
    main()
