import os

from playwright.sync_api import expect


def test_chisel_host_loopback_tunnel(page, expected_text, artifacts):
    "Load a host 127.0.0.1-only HTTP server through chisel reverse tunnel and localias HTTPS"

    response = page.goto(os.environ["TEST_CHISEL_URL"])
    assert response is not None and response.status == 200
    expect(page.locator("body")).to_contain_text(expected_text)
    page.screenshot(path=artifacts / "service.png")
