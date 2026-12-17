# Route Playwright Container Loopback to Host Services

I run my web app and `pytest` suite on the host, but I want headless Chromium in Docker so macOS, Linux, and CI all render with the same Chromium build and Ubuntu fonts (essential for visual snapshot tests). I also want coding agents using `chrome-devtools-mcp` to drive a persistent headless browser against my local dev servers without interfering with test runs.

Once Chromium is inside Docker, reaching local dev servers is a pain. Requests to `localhost` or `.test` domains hit the container's own loopback interface instead of your host. Getting traffic back to the host usually means binding dev servers to `0.0.0.0`, poking holes in your Linux firewall (`ufw`, `firewalld`, etc), and keeping host `/etc/hosts` + root CA certs synced into the container.

This image wraps the official Playwright Docker image so containerized Chromium can hit your local `https://*.test` domains:

* **Container-managed mode (`LOOPHOLE_MAP`).** Runs `localias` inside the container (generating and trusting its own root CA in Chromium's NSS database) + a `chisel` reverse-tunnel server on `:3001`. Your host test runner or dev script connects outbound to forward host `127.0.0.1:<port>` into the container, so your servers stay bound to `127.0.0.1` with no host firewall rules or host `localias` setup.
* **Persistent CDP (`loophole-cdp`).** Run the same image with `command: ["loophole-cdp"]` for a persistent headless Chromium CDP endpoint on `:9222` (for `chrome-devtools-mcp` or `connect_over_cdp`), keeping your default `:3000` Playwright test container separate.
* **Host-relay mode.** If you already run `localias`, Caddy, or Nginx on the host, HAProxy forwards container `127.0.0.1` and `::1` ports 80/443 to your host with TLS passthrough (keeping SNI and `Host` headers intact), imports a mounted root CA into `$HOME/.pki/nssdb`, and disables QUIC by policy so requests stay on TCP.

You can see this wired up in [python-starter-template](https://github.com/iloveitaly/python-starter-template) (a `chrome` service for `pytest` and a separate `chrome-dev` service running `loophole-cdp` for `chrome-devtools-mcp`).

## Installation

Pull the multi-platform image directly from GitHub Container Registry:

```sh
docker pull ghcr.io/iloveitaly/playwright-loophole:v1.50.0-noble
```

Or build the image locally:

```sh
docker build -t playwright-loophole:local .
```

## Usage

Run the container directly and expose the Playwright WebSocket server:

```sh
docker run --rm --add-host=host.docker.internal:host-gateway \
  -p 127.0.0.1:3000:3000 ghcr.io/iloveitaly/playwright-loophole:v1.50.0-noble
```

Connect your Playwright test client to the browser endpoint:

```python
from playwright.sync_api import sync_playwright

with sync_playwright() as p:
    browser = p.chromium.connect("ws://127.0.0.1:3000")
    page = browser.new_page()
    page.goto("https://my-app.test")
```

For Docker Compose, save this as `compose.yaml` in a checkout of this repository:

```yaml
services:
  chrome:
    build:
      context: .
      args:
        PLAYWRIGHT_VERSION: ${PLAYWRIGHT_VERSION:-v1.50.0-noble}
    image: playwright-loophole:local
    extra_hosts:
      - "host.docker.internal:host-gateway"
    volumes:
      - ${LOCALIAS_CA_PATH}:/usr/local/share/ca-certificates/localias.crt:ro
    ports:
      - "127.0.0.1:3000:3000"
    shm_size: 1gb
```

After starting localias, point `LOCALIAS_CA_PATH` at its root CA file and start the browser service:

```sh
export LOCALIAS_CA_PATH="$(sudo localias debug cert)"
docker compose up --build -d chrome
```

See [`compose.example.yaml`](compose.example.yaml) for full host-relay and container-managed options. Other services on the same network can connect to the browser server with `chromium.connect('ws://chrome:3000')` as long as your client Playwright version matches the image version. The image installs the matching npm driver and test runner at build time, so container startup does not download anything from npm.

You can override the container command as usual, such as `docker run ... IMAGE node --version`. The image runs as root by default to match the upstream Playwright image. Host relay mode also supports `--user pwuser` because the HAProxy binary has the `bind-service` capability. Container-managed localias requires root.

### Container-managed localias

Pass a YAML map of upstream endpoints to domains to generate and trust certificates entirely inside the container. This mode uses [iloveitaly/localias v3.1.0](https://github.com/iloveitaly/localias/releases/tag/v3.1.0), whose embedded Caddy connects directly to each upstream. Localias manages the container's `/etc/hosts`; no host localias, host CA export, or host domain entries are needed.

The fork-specific binary downloads and architecture checksum pins in `Dockerfile` are a temporary workaround. Once the Caddy upgrade, JSON CLI output, and direct upstream support are all merged into upstream localias's master/main branch and published in a release, switch to a pinned upstream release and revisit that download block. Docker's `TARGETARCH` selects the matching binary; architecture selection itself is standard Docker behavior.

```yaml
services:
  chrome:
    image: ghcr.io/iloveitaly/playwright-loophole:v1.50.0-noble
    environment:
      LOOPHOLE_MAP: |
        "web:8000": app.test
        "frontend:5173": frontend.test
    ports:
      - "127.0.0.1:3000:3000"
    shm_size: 1gb
```

Join `chrome` and your application services to the same Compose network. Your Playwright browser can then navigate to `https://app.test` and `https://frontend.test`. HTTP requests redirect to HTTPS. Upstream connections use HTTP; endpoints have no scheme or path. Literal IPs and bracketed IPv6 endpoints such as `"[fd00::5]:8000"` are also supported. `127.0.0.1` refers to the browser container, which pairs with the built-in chisel reverse tunnel below to reach host loopback servers without binding them to `0.0.0.0`.

#### Reverse-tunneling host `127.0.0.1` services with chisel

In managed mode, the container also runs a [chisel](https://github.com/jpillora/chisel) reverse-tunnel server on `LOOPHOLE_CHISEL_PORT` (default `3001`, exposed alongside port `3000`). Host test runners can connect outbound to the container and forward traffic back to a host `127.0.0.1:<port>` server, avoiding `0.0.0.0` test-server binds, `host.docker.internal`, and host inbound firewall (`ufw`/`firewalld`) rules:

```yaml
services:
  chrome:
    image: ghcr.io/iloveitaly/playwright-loophole:v1.50.0-noble
    environment:
      LOOPHOLE_MAP: |
        "127.0.0.1:8000": app.test
    ports:
      - "127.0.0.1:3000:3000"
      - "127.0.0.1:3001:3001"
    shm_size: 1gb
```

From the host, attach a chisel client to forward container `127.0.0.1:8000` back to your host `127.0.0.1:8000` server:

```sh
chisel client http://127.0.0.1:3001 R:127.0.0.1:8000:127.0.0.1:8000
```

Chromium inside the container can then load `https://app.test/` with a trusted certificate while the host server stays bound strictly to `127.0.0.1:8000`. Set `LOOPHOLE_CHISEL_PORT=0` to disable the chisel server. `LOOPHOLE_CHISEL_PORT` must be `0` or a TCP port in `1..65535` that does not collide with `80`, `443`, or `PLAYWRIGHT_PORT`.

For a mounted configuration, put the same endpoint-to-domain mapping in `routes.yaml`:

```yaml
environment:
  LOOPHOLE_MAP_FILE: /config/routes.yaml
volumes:
  - ./routes.yaml:/config/routes.yaml:ro
```

Supply only one map source. The container validates the map and writes a private localias configuration without modifying the source file. Empty or invalid maps fail startup. Domain names must be unique, including case differences. HAProxy does not start in this mode.

| Configuration | Startup mode |
| --- | --- |
| `LOOPHOLE_ENABLED=0` | Import any supplied CA; start neither proxy. |
| External CA through `LOOPHOLE_CA_CERT` or a file at the default CA path | Host relay; map inputs are ignored. |
| Map supplied, no external CA | Container-managed localias. |
| Neither map nor external CA | Host relay. |

An explicitly supplied missing or invalid CA fails startup. Managed mode uses ports 80/443 and ignores the host relay address/port overrides.

Startup waits up to 30 seconds for localias and verifies TLS for every domain before trusting the generated CA, starting the chisel reverse-tunnel server (when `LOOPHOLE_CHISEL_PORT` is non-zero), and launching Playwright. This generates on-demand certificates and imports the CA into the active user's NSS database; upstream applications and chisel clients can become available later. The main command's exit stops both localias and chisel, and unexpected exit of either service stops the command with a failure.

Localias state defaults to `$HOME/.local/state/localias`. To retain the generated CA across container recreation, set `XDG_STATE_HOME=/var/lib/loophole` and mount a writable volume there. Treat that volume as private: it contains the CA signing keys. Generated CA state is separate from the external CA mount path and does not change the selected mode on restart.

### Persistent headless Chromium CDP (`loophole-cdp`)

To expose a persistent headless Chromium instance over Chrome DevTools Protocol (for tools like `chrome-devtools-mcp` or `playwright.chromium.connect_over_cdp`) without altering the default `playwright run-server` container, override the service command with `loophole-cdp`:

```yaml
services:
  chrome-cdp:
    image: ghcr.io/iloveitaly/playwright-loophole:v1.50.0-noble
    command: ["loophole-cdp"]
    environment:
      LOOPHOLE_MAP: |
        "web:8000": app.test
    ports:
      - "127.0.0.1:9222:9222"
    shm_size: 1gb
```

`loophole-cdp` launches full Chromium (preserving `HOME` so `$HOME/.pki/nssdb` CA trust applies) on an ephemeral loopback port and binds a CDP reverse proxy on `0.0.0.0:${LOOPHOLE_CDP_PORT}` (default `9222`) only after Chromium is ready. The proxy rewrites inbound `Host` headers to loopback to satisfy Chromium's DNS-rebinding check, rewrites `/json*` `webSocketDebuggerUrl` entries back to the client's `Host` header, and splices WebSocket upgrades (`/devtools/...`) bidirectionally.

### Environment variables

| Environment variable | Default | Purpose |
| --- | --- | --- |
| `LOOPHOLE_ENABLED` | `1` | Set `0` to bypass both proxy modes, including under host networking. |
| `LOOPHOLE_MAP` | | Inline YAML mapping upstream `host:port` endpoints to domain names; selects managed mode when no external CA is supplied. |
| `LOOPHOLE_MAP_FILE` | | Path to a YAML map file; mutually exclusive with `LOOPHOLE_MAP`. |
| `LOOPHOLE_CHISEL_PORT` | `3001` | Managed-mode `chisel` reverse-tunnel server port. Set `0` to disable. Cannot collide with `80`, `443`, or `PLAYWRIGHT_PORT`. |
| `LOOPHOLE_CDP_PORT` | `9222` | Listen port for the opt-in `loophole-cdp` reverse proxy. Must be in `1..65535` and cannot collide with `80`, `443`, or `LOOPHOLE_CHISEL_PORT`. |
| `LOOPHOLE_TARGET_IP` | auto | Literal IPv4/IPv6 host address override. |
| `LOOPHOLE_HTTP_PORT` | `80` | Host relay HTTP listener and target port. |
| `LOOPHOLE_HTTPS_PORT` | `443` | Host relay HTTPS listener and target port. |
| `LOOPHOLE_CA_CERT` | `/usr/local/share/ca-certificates/localias.crt` | Optional root CA to import into the current user's NSS database. |
| `PLAYWRIGHT_PORT` | `3000` | Default server port. Update Docker port publishing if you change it. |

### Host discovery and certificates

Host discovery checks `host.docker.internal` first and falls back to the IPv4 default gateway. Docker Desktop and OrbStack define `host.docker.internal` automatically, while native Linux needs `--add-host=host.docker.internal:host-gateway`. The host service must listen on an address the container can reach. On native Linux, a service bound only to host loopback is unreachable across the bridge gateway; either run the container with host networking and `LOOPHOLE_ENABLED=0`, or configure localias to listen on the bridge address. Setting `LOOPHOLE_TARGET_IP` to a loopback address automatically bypasses the relay.

Mount the localias root CA read-only at `/usr/local/share/ca-certificates/localias.crt` (as shown in `compose.example.yaml`). The entrypoint imports that certificate into `$HOME/.pki/nssdb` even when forwarding is disabled, and stops startup if the import fails. Make sure `HOME` points to a writable directory for the active user. Chromium trusts certificates in `$HOME/.pki/nssdb`, while curl still requires `--cacert`.

Managed policies in `/etc/chromium/policies/managed`, `/etc/opt/chrome/policies/managed`, and `/etc/opt/chrome_for_testing/policies/managed` set `QuicAllowed` to `false`, so tests do not need `--disable-quic`. Check that your chosen browser and channel load these policies; the policy test runs full Chromium (`channel: 'chromium'`) so `chrome://policy` is available. Firefox and WebKit ignore both these policies and Chromium's NSS database.

During host relay startup, the HAProxy daemon waits until its listeners are bound before returning, and any port conflict stops the container before your command runs. A Python supervisor stops the command if the proxy dies and preserves the command's exit status during normal operation. The entrypoint stops HAProxy when the command exits, while `tini` reaps adopted child processes and forwards signals. HAProxy writes its runtime configuration to a private temporary directory.

## Features

* **Transparent loopback relay**: Forwards container `127.0.0.1` and `::1` traffic on ports 80 and 443 to the host gateway via HAProxy.
* **TLS passthrough**: Relays layer-4 TCP without terminating TLS, preserving SNI and HTTP `Host` headers intact.
* **Automatic root CA trust**: Imports mounted root CA certificates into `$HOME/.pki/nssdb` at startup so Chromium trusts host development certs without security warnings.
* **QUIC disabled by policy**: Preconfigures Chromium managed policies (`QuicAllowed: false`) so browser requests do not bypass the TCP relay.
* **Non-root user support**: HAProxy binary includes `cap_net_bind_service`, allowing the container to run as `root` or as `--user pwuser`.
* **Zero runtime downloads**: Preinstalls matching Playwright npm drivers and test runners at build time for fast, offline startups.
* **Multi-arch images**: Weekly automated builds for `linux/amd64` and `linux/arm64`.

## Tests and tooling

Install [mise](https://mise.jdx.dev/) and a local Docker Engine. `mise.toml` pins Python 3.12, uv, Just, GitHub CLI, and jq. Python dependencies are declared in `pyproject.toml` and locked in `uv.lock`, and uv manages the virtual environment.

```sh
mise install
mise exec -- just setup
mise exec -- just lint
mise exec -- just test
# Optional: choose another upstream release.
PLAYWRIGHT_VERSION=v1.64.1-noble mise exec -- just test
```

`just test` runs the pytest suite on a Linux Docker host, and GitHub Actions uses `jdx/mise-action` to run linting, formatting checks, and the test suite. Browser tests run inside containers instead of on the host. The shipping image uses Node and npm for Playwright and distribution-packaged Python, PyYAML, and Click for container startup. Test dependencies remain in the derived test image.

The test runner builds the shipping image first and then builds a derived test image with uv-managed Python and the locked test dependencies. Inside the test image, it pins the Python Playwright client to the server's major and minor version because the Python package does not always publish every Node patch release. Resolving that version inside the test image leaves the repository's `uv.lock` untouched. Python 3.12 remains compatible with the older Playwright client releases needed when backfilling earlier upstream image tags.

Tests that launch Chromium directly get its executable path from the image's matching Node Playwright driver. Python and Node patch releases can reference different browser revisions even when their major/minor protocol versions match; this keeps the tests using the browser installed in the shipping image.

On the host, the runner starts separate HTTP and HTTPS test servers backed by a temporary root CA and signed server certificate. Both servers check the HTTP `Host` header, and the HTTPS server also checks TLS SNI. Inside the container, the entrypoint imports the temporary CA and forwards loopback traffic to the host servers through the discovered gateway, so running the suite does not require localias, an existing CA, or edits to the host's `/etc/hosts`.

The full suite runs once as `root` and once as `pwuser`:

- `test/test_entrypoint.py`: bypass behavior, exit codes, malformed addresses and ports, CA import and failure handling, listener conflicts, and synchronous readiness on ports 80 and 443.
- `test/test_relay.py`: HTTP and HTTPS connections over IPv4 and IPv6 loopback with `Host` header and TLS SNI checks.
- `test/test_browser.py`: custom-host HTTP navigation, a nonempty PNG screenshot, expected page text, HTTPS navigation using NSS trust, and the loaded QUIC policy.

An additional managed-mode suite (`test/test_managed.py`) runs as root on an isolated Docker network with two sibling HTTP services. It exercises map validation, inline/file inputs, external CA precedence, generated CA trust in Chromium, distinct upstream routing with preserved Host headers, IPv6, WebSockets, HTTP redirects, persisted state, listener conflicts, chisel port validation/disabling, and proxy/chisel shutdown. It supplies no external CA or host localias and does not use the hosts-file test helper. A separate host-tunnel suite (`test/test_chisel.py`) binds an HTTP server strictly to `127.0.0.1` on the host, connects `chisel client` to the container's published port `3001`, and verifies Chromium loads the mapped `https://` domain without TLS errors. A CDP suite (`test/test_cdp.py`) runs `command: ["loophole-cdp"]` in managed mode behind a non-IP network alias and verifies `/json*` `webSocketDebuggerUrl` rewriting, WebSocket upgrade splicing, Playwright `connect_over_cdp` over localias HTTPS, full Chromium policy support, port validation, crash propagation, and `SIGTERM` cleanup.

`test/hosts.py` uses `python-hosts` to add `service.loophole.test` to the container's `/etc/hosts` file and remove it during cleanup, checking both steps. When testing as `pwuser`, only that hosts-file helper runs as root; pytest and the browsers run as `pwuser`. HTTPS browser tests navigate to `fixture.localhost`, which goes through Chromium's built-in localhost resolver without a hosts-file entry or ignored certificate errors. The suite requires IPv6 loopback and fails if `::1` is unavailable instead of skipping those checks.

The runner writes screenshots, JUnit reports, and container logs to `test-results/end-to-end/<run-id>/<user>/`, and GitHub Actions uploads them even when a test run fails. After each run, the runner stops the host servers and removes test containers while leaving the derived test images in place for debugging.

## Published images and automatic builds

Multi-platform images for `linux/amd64` and `linux/arm64` are published to `ghcr.io/iloveitaly/playwright-loophole`. Swap out the upstream registry and repository while keeping the same tag:

```yaml
image: ghcr.io/iloveitaly/playwright-loophole:v1.64.1-noble
```

The `Build and Publish Images` workflow runs on every push to `main` or `master`, daily at 06:23 UTC, and on manual dispatch. It queries MCR for the latest stable Playwright release and builds all available supported variants (`vX.Y.Z`, `vX.Y.Z-noble`, `vX.Y.Z-jammy`, and `vX.Y.Z-resolute`), skipping prereleases and unsupported distribution tags. Tuesday through Sunday scheduled runs skip building when all variants for that release are already published in GHCR, while Monday scheduled runs rebuild unconditionally. Push and scheduled runs build only the newest stable release, while older published releases stay in GHCR.

Each variant builds on native AMD64 and ARM64 GitHub runners. Before publishing any version tags, the workflow runs the Python browser test suite (as both `root` and `pwuser`) against the exact uploaded image digest on each architecture and uploads the resulting screenshots and logs. Once every build and test passes, the workflow publishes the multi-platform version tags along with matching upstream-style `-amd64` and `-arm64` tags. If a test fails, the untagged build digest may remain in GHCR, but public version tags are left unchanged.

Weekly builds update OS packages for the current Playwright release even when upstream has not cut a new version, so version tags move on rebuild. The workflow also publishes floating `latest` and `noble` aliases tracking the newest stable release; pin an image digest or version tag if you need immutable deployments. Keep your Playwright client on the same major and minor version as the image ([protocol compatibility](https://playwright.dev/python/docs/api/class-browsertype#browser-type-connect)), since the Python package does not publish every patch version released for Node.

To publish immediately or backfill another supported stable release:

```sh
gh workflow run publish.yml                       # newest stable upstream release
gh workflow run publish.yml -f version=v1.50.0    # all available variants of this release
```

Publishing uses the repository's `GITHUB_TOKEN` with job-scoped `packages: write` permissions and needs no extra registry secret. GHCR package visibility is configured separately from repository visibility, so if the initial package is created as private, switch it to public in the package settings to allow anonymous pulls.

To build and push multi-platform images manually from a local machine:

```sh
docker buildx build --platform linux/amd64,linux/arm64 \
  --build-arg PLAYWRIGHT_VERSION=v1.50.0-noble \
  -t ghcr.io/iloveitaly/playwright-loophole:v1.50.0-noble --push .
```

On native Linux hosts running ufw or firewalld, allow traffic from the Docker bridge to the localias TCP ports. For the default `docker0` bridge, run `ufw allow in on docker0 to any port 443 proto tcp` (and port 80 if needed). Docker Compose networks create their own bridge interfaces, so scope firewall rules to the matching interface or subnet.

References: [upstream image contents/version matching](https://playwright.dev/docs/docker) and [Chromium Linux managed policies](https://www.chromium.org/administrators/linux-quick-start/).

## Related

- [pytest-playwright-visual-snapshot](https://github.com/iloveitaly/pytest-playwright-visual-snapshot): Pytest plugin for visual regression testing and snapshot assertions with Playwright.
- [python-starter-template](https://github.com/iloveitaly/python-starter-template): Full-stack application template (FastAPI + React Router) demonstrating containerized Playwright testing and local dev networking.
- [pytest-playwright-artifacts](https://github.com/iloveitaly/pytest-playwright-artifacts): Automatically capture screenshots, rendered HTML, and console logs on Playwright test failures.
- [localias](https://github.com/peterldowns/localias): Custom local domain aliases with automated HTTPS certificates for local dev servers.
- [github-action-localias](https://github.com/iloveitaly/github-action-localias): Setup and run Localias domains with browser/NSS certificate handling on GitHub Actions.
- [docker-hosts](https://github.com/iloveitaly/docker-hosts): Automatically manage Docker container hostnames in `/etc/hosts` for local development and CI.

## [MIT License](LICENSE.md)
