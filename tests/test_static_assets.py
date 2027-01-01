"""Static frontend asset integrity checks (no FastAPI/browser required)."""

from __future__ import annotations

import re
from importlib import resources
from pathlib import Path

import pytest

STATIC_PAGES = ("index.html", "lab.html", "design.html", "admin.html", "app.html")

EXPECTED_ENDPOINTS: dict[str, tuple[str, ...]] = {
    "index.html": (
        "/api/v1/meta",
        "/api/v1/simulate",
        "/healthz",
    ),
    "design.html": ("/api/v1/simulate",),
    "admin.html": (
        "/api/v1/admin/dashboard",
        "/api/v1/admin/venue",
        "/api/v1/admin/policies",
        "/api/v1/admin/policies/activate",
        "/api/v1/admin/seats",
        "/api/v1/admin/reservations",
        "/api/v1/admin/close",
        "/auth/config",
        "/auth/me",
        "/auth/logout",
    ),
    "app.html": (
        "/api/v1/app/venue",
        "/api/v1/app/availability",
        "/api/v1/app/seats",
        "/api/v1/app/me",
        "/api/v1/app/reservations",
        "/api/v1/app/waitlist",
        "/api/v1/app/reports",
        "/auth/config",
        "/auth/me",
        "/auth/logout",
    ),
    "lab.html": (),
}

ROOT = Path(__file__).resolve().parents[1]


def _read_page(name: str) -> str:
    asset = resources.files("seatlab") / "static" / name
    assert asset.is_file(), f"missing static page: {name}"
    raw = asset.read_bytes()
    assert len(raw) > 0, f"static page is empty: {name}"
    return raw.decode("utf-8")


@pytest.mark.parametrize("page", STATIC_PAGES)
def test_static_page_is_valid_utf8_html(page: str) -> None:
    html = _read_page(page)
    lowered = html.lstrip().lower()
    assert lowered.startswith("<!doctype html>"), f"{page} must start with <!doctype html>"
    assert "<html" in lowered and "</html>" in lowered


@pytest.mark.parametrize("page", STATIC_PAGES)
def test_static_page_has_balanced_script_and_style_tags(page: str) -> None:
    html = _read_page(page)
    script_open = len(re.findall(r"<script\b[^>]*>", html, flags=re.IGNORECASE))
    script_close = len(re.findall(r"</script>", html, flags=re.IGNORECASE))
    script_msg = f"{page}: unbalanced <script> tags ({script_open} open vs {script_close} close)"
    assert script_open > 0 and script_open == script_close, script_msg

    style_open = len(re.findall(r"<style\b[^>]*>", html, flags=re.IGNORECASE))
    style_close = len(re.findall(r"</style>", html, flags=re.IGNORECASE))
    style_msg = f"{page}: unbalanced <style> tags ({style_open} open vs {style_close} close)"
    assert style_open > 0 and style_open == style_close, style_msg


@pytest.mark.parametrize("page", STATIC_PAGES)
def test_static_page_has_no_owner_placeholder(page: str) -> None:
    html = _read_page(page)
    assert "OWNER/seatlab" not in html
    assert "github.com/OWNER" not in html


@pytest.mark.parametrize(("page", "endpoints"), list(EXPECTED_ENDPOINTS.items()))
def test_static_page_references_expected_api_endpoints(
    page: str, endpoints: tuple[str, ...]
) -> None:
    html = _read_page(page)
    for endpoint in endpoints:
        assert endpoint in html, f"{page} is missing expected endpoint {endpoint}"


def test_readme_local_images_exist() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "OWNER/seatlab" not in readme
    for rel_path in re.findall(r"!\[[^\]]*\]\(([^)]+)\)", readme):
        if rel_path.startswith(("http://", "https://")):
            continue
        assert (ROOT / rel_path).is_file(), f"broken README image link: {rel_path}"
