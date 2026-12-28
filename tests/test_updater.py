"""Tests for release checking, mirror fallback, archive staging, and update API routes."""

from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path
from typing import Any

import pytest

from avoc.updater import (
    DEFAULT_MIRRORS,
    ReleaseInfo,
    UpdateManager,
    _candidate_urls,
    detect_install_mode,
    download_archive,
    fetch_latest_release,
    is_newer,
    is_prerelease_version,
    parse_version,
    sha256_file,
    stage_archive,
)


def test_version_parsing_and_ordering() -> None:
    ordered = [
        "0.2.2",
        "0.3.0dev1",
        "0.3.0a1",
        "0.3.0-alpha.2",
        "0.3.0b1",
        "0.3.0rc1",
        "v0.3.0-rc.2",
        "0.3.0",
        "0.3.1",
        "1.0.0",
    ]
    parsed = [parse_version(v) for v in ordered]
    assert parsed == sorted(parsed)
    assert is_newer("0.3.0rc1", "0.2.2")
    assert is_newer("0.3.0", "0.3.0rc1")
    assert not is_newer("0.2.2", "0.2.2")
    assert is_prerelease_version("0.3.0rc1")
    assert is_prerelease_version("0.3.0-beta.1")
    assert not is_prerelease_version("0.3.0")


def test_detect_install_mode(tmp_path: Path) -> None:
    git_dir = tmp_path / "git_repo"
    (git_dir / ".git").mkdir(parents=True)
    assert detect_install_mode(git_dir) == "git"

    portable_dir = tmp_path / "portable"
    env_bat = portable_dir / "scripts" / "release" / "env.bat"
    env_bat.parent.mkdir(parents=True)
    env_bat.write_text("@echo off\n", encoding="utf-8")
    assert detect_install_mode(portable_dir) == "portable"

    other_dir = tmp_path / "other"
    other_dir.mkdir()
    assert detect_install_mode(other_dir) == "other"


def test_candidate_urls_mirror_modes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AVOC_UPDATE_MIRROR", raising=False)
    gh = "https://github.com/RainZL0/anime-voice-collector/releases/latest/download/latest.json"

    auto_urls = [u for u, _ in _candidate_urls(gh, "auto")]
    assert auto_urls[0] == gh
    assert auto_urls[1:] == [f"{m}{gh}" for m in DEFAULT_MIRRORS]

    direct_urls = [u for u, _ in _candidate_urls(gh, "direct")]
    assert direct_urls == [gh]

    custom_urls = [u for u, _ in _candidate_urls(gh, "https://mirror.example.com/")]
    assert custom_urls == [f"https://mirror.example.com/{gh}", gh]

    api = "https://api.github.com/repos/RainZL0/anime-voice-collector/releases"
    assert [u for u, _ in _candidate_urls(api, "auto")] == [api]


def test_fetch_latest_release_stable_and_prerelease(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_get(url: str, mirror: str = "auto") -> Any:
        if url.endswith("/latest.json"):
            return {
                "version": "0.3.0",
                "tag": "v0.3.0",
                "prerelease": False,
                "published_at": "2026-12-11T00:00:00Z",
                "zip_url": "https://github.com/RainZL0/anime-voice-collector/releases/download/v0.3.0/anime-voice-collector-v0.3.0-windows.zip",
                "zip_sha256": "abc123",
                "zip_size": 1000,
                "release_url": "https://github.com/RainZL0/anime-voice-collector/releases/tag/v0.3.0",
                "notes_zh": "中文日志",
                "notes_en": "English notes",
            }
        if "/releases?per_page=" in url:
            return [
                {
                    "tag_name": "v0.3.1rc1",
                    "prerelease": True,
                    "draft": False,
                    "published_at": "2026-12-12T00:00:00Z",
                    "html_url": "https://github.com/RainZL0/anime-voice-collector/releases/tag/v0.3.1rc1",
                    "body": "Pre-release notes",
                    "assets": [
                        {
                            "name": "anime-voice-collector-v0.3.1rc1-windows.zip",
                            "browser_download_url": "https://github.com/RainZL0/anime-voice-collector/releases/download/v0.3.1rc1/anime-voice-collector-v0.3.1rc1-windows.zip",
                            "size": 2000,
                            "digest": "sha256:deadbeef",
                        }
                    ],
                },
                {
                    "tag_name": "v0.3.0",
                    "prerelease": False,
                    "draft": False,
                    "assets": [],
                },
            ]
        raise OSError(f"unexpected url: {url}")

    monkeypatch.setattr("avoc.updater._http_get_json", fake_get)

    stable = fetch_latest_release(channel="stable")
    assert stable is not None
    assert stable.version == "0.3.0"
    assert not stable.prerelease
    assert stable.notes_zh == "中文日志"

    pre = fetch_latest_release(channel="prerelease")
    assert pre is not None
    assert pre.version == "0.3.1rc1"
    assert pre.prerelease
    assert pre.zip_sha256 == "deadbeef"


def test_stage_archive_and_checksum(tmp_path: Path) -> None:
    archive = tmp_path / "update.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("anime-voice-collector/pyproject.toml", 'version = "0.3.0"\n')
        zf.writestr("anime-voice-collector/src/avoc/__init__.py", '__version__ = "0.3.0"\n')

    digest = sha256_file(archive)
    assert len(digest) == 64

    root = tmp_path / "app"
    root.mkdir()
    pending = stage_archive(archive, root, "0.3.0")
    data = json.loads(pending.read_text(encoding="utf-8"))
    assert data["target_version"] == "0.3.0"
    assert (Path(data["staging_dir"]) / "pyproject.toml").is_file()

    # Zip slip path traversal must be rejected.
    bad_zip = tmp_path / "bad.zip"
    with zipfile.ZipFile(bad_zip, "w") as zf:
        zf.writestr("../escape.txt", "nope")
    with pytest.raises(ValueError, match="Unsafe path"):
        stage_archive(bad_zip, root, "0.3.0")


def test_download_archive_verifies_sha256(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    payload = b"hello-zip-bytes"
    good_sha = hashlib.sha256(payload).hexdigest()

    class DummyResponse:
        def __init__(self, body: bytes) -> None:
            self._body = body
            self._pos = 0
            self.headers = {"Content-Length": str(len(body))}

        def read(self, n: int = -1) -> bytes:
            if self._pos >= len(self._body):
                return b""
            end = len(self._body) if n < 0 else self._pos + n
            chunk = self._body[self._pos : end]
            self._pos = end
            return chunk

        def __enter__(self) -> DummyResponse:
            return self

        def __exit__(self, *args: Any) -> None:
            return None

    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=None: DummyResponse(payload))

    out = tmp_path / "good.zip"
    download_archive("https://example.com/a.zip", out, mirror="direct", expected_sha256=good_sha)
    assert out.read_bytes() == payload

    bad_out = tmp_path / "bad.zip"
    with pytest.raises(OSError, match="SHA-256"):
        download_archive(
            "https://example.com/a.zip", bad_out, mirror="direct", expected_sha256="0" * 64
        )
    assert not bad_out.exists()


def test_update_manager_settings_and_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    portable = tmp_path / "portable"
    env_bat = portable / "scripts" / "release" / "env.bat"
    env_bat.parent.mkdir(parents=True)
    env_bat.write_text("@echo off\n", encoding="utf-8")

    fake_release = ReleaseInfo(
        version="0.9.0",
        tag="v0.9.0",
        prerelease=False,
        published_at="2026-12-12T00:00:00Z",
        zip_url="https://github.com/RainZL0/anime-voice-collector/releases/download/v0.9.0/a.zip",
        zip_sha256="0" * 64,
        zip_size=1234,
        release_url="https://github.com/RainZL0/anime-voice-collector/releases/tag/v0.9.0",
        notes_zh="更新说明",
        notes_en="Release notes",
    )
    monkeypatch.setattr("avoc.updater.fetch_latest_release", lambda **kwargs: fake_release)

    busy = [True]
    manager = UpdateManager(
        root=portable,
        current_version="0.2.2",
        busy_check=lambda: "busy now" if busy[0] else None,
    )
    checked = manager.check(force=True)
    assert checked["available"] is True
    assert checked["install_mode"] == "portable"
    assert checked["busy_reason"] == "busy now"

    with pytest.raises(ValueError, match="busy now"):
        manager.start_install()

    updated = manager.update_settings(
        channel="prerelease", mirror="direct", auto_check=False, skipped_version="0.9.0"
    )
    assert updated["channel"] == "prerelease"
    assert updated["mirror"] == "direct"
    assert updated["auto_check"] is False
    assert updated["skipped_version"] == "0.9.0"

    # Settings persist across manager instances.
    reloaded = UpdateManager(root=portable, current_version="0.2.2")
    st = reloaded.status()
    assert st["channel"] == "prerelease"
    assert st["mirror"] == "direct"
    assert st["auto_check"] is False
    assert st["skipped_version"] == "0.9.0"


def test_update_api_routes_and_demo_guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi.testclient import TestClient

    from avoc.app.server import create_app
    from avoc.service import WorkspaceService

    ws = tmp_path / "ws"
    ws.mkdir()
    portable = tmp_path / "portable"
    env_bat = portable / "scripts" / "release" / "env.bat"
    env_bat.parent.mkdir(parents=True)
    env_bat.write_text("@echo off\n", encoding="utf-8")

    fake_release = ReleaseInfo(
        version="0.9.0",
        tag="v0.9.0",
        prerelease=True,
        published_at="2026-12-12T00:00:00Z",
        zip_url="https://github.com/RainZL0/anime-voice-collector/releases/download/v0.9.0/a.zip",
        zip_sha256="0" * 64,
        zip_size=1234,
        release_url="https://github.com/RainZL0/anime-voice-collector/releases/tag/v0.9.0",
        notes_zh="预发布",
        notes_en="Pre-release",
    )
    monkeypatch.setattr("avoc.updater.fetch_latest_release", lambda **kwargs: fake_release)

    state = WorkspaceService(ws, ("redimnet2-b6",), grouping="redimnet2-b6")
    manager = UpdateManager(root=portable, current_version="0.2.2")
    client = TestClient(create_app(state, updater=manager))

    r = client.get("/api/update")
    assert r.status_code == 200
    assert r.json()["current_version"] == "0.2.2"

    r = client.post("/api/update/check")
    assert r.status_code == 200
    assert r.json()["available"] is True
    assert r.json()["latest"]["prerelease"] is True

    r = client.post("/api/update/settings", json={"channel": "prerelease", "mirror": "direct"})
    assert r.status_code == 200
    assert r.json()["channel"] == "prerelease"
    assert r.json()["mirror"] == "direct"
    state.close()

    demo_state = WorkspaceService(ws, ("redimnet2-b6",), grouping="redimnet2-b6")
    demo_state.demo = True
    demo_client = TestClient(create_app(demo_state, updater=manager))
    assert demo_client.get("/api/update").status_code == 403
    assert demo_client.post("/api/update/check").status_code == 403
    demo_state.close()
