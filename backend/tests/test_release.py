import json
import re
from pathlib import Path

from app.main import APP_VERSION

ROOT = Path(__file__).resolve().parents[2]


def test_versions_and_release_boundaries():
    assert json.loads((ROOT / "browser_extension/manifest.json").read_text())["version"] == APP_VERSION
    assert f"version: {APP_VERSION}+" in (ROOT / "client_flutter/pubspec.yaml").read_text()
    for name in ("web/index.html", "web/sw.js"):
        assert f"/app.js?v={APP_VERSION}" in (ROOT / "backend" / name).read_text()
    gradle = (ROOT / "client_flutter/android/app/build.gradle.kts").read_text()
    assert 'getByName("debug")' not in gradle
    workflow = (ROOT / ".github/workflows/release-all-platforms.yml").read_text()
    assert "OMNIDOWN_ANDROID_CERT_SHA256" in workflow
    assert "apksigner" in workflow
    assert "needs: [backend-tests, build-android, build-macos, build-windows]" not in workflow


def test_compose_passes_key_to_service():
    compose = (ROOT / "docker-compose.yml").read_text()
    assert re.search(r"(?m)^\s+- OMNIDOWN_API_KEY=\$\{OMNIDOWN_API_KEY:-\}\s*$", compose)
