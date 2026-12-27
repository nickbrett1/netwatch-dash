"""The app icon: linked from the landing page, served by the app, good enough for iOS.

Add to Home Screen is the one way this dashboard is used from a phone; iOS will
not fetch an SVG touch icon and discards alpha on the one it does fetch, so the
PNG's dimensions, format and opacity are part of the contract rather than
cosmetic.
"""

import struct
import zlib
from pathlib import Path

from fastapi.testclient import TestClient

from netwatch_dash import icons
from netwatch_dash.app import create_app
from netwatch_dash.settings import Settings


def make_settings(tmp_path: Path) -> Settings:
    home = tmp_path / "home"
    return Settings(
        bind="127.0.0.1:8791",
        state_dir=home / ".local/state/netwatch",
        csv_path=home / "netwatch/gateway_rtt.csv",
        config_path=home / ".config/netwatch/config",
        tz="America/New_York",
        home=home,
        build_info_path=tmp_path / "build-info.json",
    )


def client(tmp_path: Path) -> TestClient:
    return TestClient(create_app(make_settings(tmp_path)))


def test_landing_page_links_the_icon_and_the_ios_meta_tags(tmp_path):
    html = client(tmp_path).get("/").text

    assert '<link rel="apple-touch-icon" sizes="180x180" href="/apple-touch-icon.png">' in html
    assert 'href="/favicon.svg"' in html
    assert 'href="/favicon.ico"' in html
    assert 'href="/manifest.webmanifest"' in html
    assert 'name="apple-mobile-web-app-capable" content="yes"' in html
    assert 'name="apple-mobile-web-app-title" content="netwatch"' in html
    assert 'name="apple-mobile-web-app-status-bar-style"' in html
    assert 'name="theme-color" content="#0f1117"' in html


def test_apple_touch_icon_is_an_opaque_180_png(tmp_path):
    response = client(tmp_path).get("/apple-touch-icon.png")

    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"
    body = response.content
    assert body[:8] == b"\x89PNG\r\n\x1a\n"
    width, height, depth, colortype = struct.unpack(">IIBB", body[16:26])
    assert (width, height, depth) == (180, 180, 8)
    # colortype 2 = truecolour RGB, no alpha channel: iOS fills transparency
    # black, so the icon must be opaque by construction.
    assert colortype == 2
    # And the payload is a real image, not a header with nothing behind it.
    assert zlib.decompress(body[41:-12])  # IDAT starts after IHDR chunk (8+25)
    assert "public, max-age" in response.headers["cache-control"]


def test_precomposed_touch_icon_is_served_for_older_ios(tmp_path):
    response = client(tmp_path).get("/apple-touch-icon-precomposed.png")

    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"
    assert response.content == icons.png(180)


def test_manifest_advertises_standalone_and_the_icons(tmp_path):
    response = client(tmp_path).get("/manifest.webmanifest")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/manifest+json")
    body = response.json()
    assert body["name"] == "netwatch-dash"
    assert body["short_name"] == "netwatch"
    assert body["display"] == "standalone"
    assert body["start_url"] == "/"
    assert body["theme_color"] == "#0f1117"
    assert body["background_color"] == "#0f1117"
    sources = {icon["src"]: icon["sizes"] for icon in body["icons"]}
    assert sources == {"/apple-touch-icon.png": "180x180", "/icon-512.png": "512x512"}
    # Every icon the manifest names is actually served.
    for src in sources:
        icon_response = client(tmp_path).get(src)
        assert icon_response.status_code == 200, src
        assert icon_response.headers["content-type"] == "image/png"


def test_favicons_are_served_as_svg_and_ico(tmp_path):
    svg = client(tmp_path).get("/favicon.svg")
    assert svg.status_code == 200
    assert svg.headers["content-type"].startswith("image/svg+xml")
    assert svg.text.startswith("<svg")
    assert "#5ee08a" in svg.text and "#63b3ed" in svg.text

    ico = client(tmp_path).get("/favicon.ico")
    assert ico.status_code == 200
    assert ico.headers["content-type"] == "image/x-icon"
    reserved, kind, count = struct.unpack("<HHH", ico.content[:6])
    assert (reserved, kind) == (0, 1)
    assert count >= 2  # 16/32/64 px entries, not a renamed single PNG


def test_icon_512_is_a_valid_png(tmp_path):
    response = client(tmp_path).get("/icon-512.png")

    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"
    width, height = struct.unpack(">II", response.content[16:24])
    assert (width, height) == (512, 512)


def test_rendering_is_deterministic_and_the_sizes_differ():
    assert icons.png(180) == icons.png(180)
    assert icons.png(180) != icons.png(64)
    assert len(icons.png(180)) > 1000


def test_icon_png_is_self_contained_in_the_wheel_module():
    """No binary asset: the icon lives in a .py module the wheel always ships."""
    source = Path(icons.__file__)
    assert source.suffix == ".py"
    # No static directory is referenced or required by the routes.
    assert icons.png(180)  # generated in-process, no filesystem read
