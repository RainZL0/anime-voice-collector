"""Check for new releases, download updates, and hand off installation on Windows.

Release metadata comes from GitHub Releases:
- Stable channel reads `latest.json` from `/releases/latest/download/latest.json` (served by
  GitHub's CDN without hitting the anonymous API rate limit), falling back to the Releases API.
- Pre-release channel reads the recent releases list from the GitHub API and picks the highest
  version among non-draft releases (including pre-releases).

When the mirror setting is `"auto"`, requests try GitHub directly first with a short timeout and
fall back to built-in mirror prefixes if direct access fails. Every downloaded zip is checked
against its SHA-256 digest before anything is unpacked.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from avoc import __version__
from avoc.language import say

REPO = "RainZL0/anime-voice-collector"
EXIT_UPDATE = 42
"""Exit code returned by `avoc app` to tell `start.bat` to apply a staged update and restart."""

CHECK_INTERVAL = 24 * 3600
"""Seconds between automatic background update checks."""

DIRECT_TIMEOUT = 5.0
MIRROR_TIMEOUT = 8.0
DOWNLOAD_TIMEOUT = 30.0
USER_AGENT = f"anime-voice-collector/{__version__}"

DEFAULT_MIRRORS: tuple[str, ...] = (
    "https://ghfast.top/",
    "https://gh-proxy.com/",
)
"""Public GitHub acceleration prefixes tried in order when `mirror` is `"auto"` and direct access
fails. Downloaded archives are always verified against their SHA-256 checksum."""

Channel = Literal["stable", "prerelease"]
InstallMode = Literal["portable", "git", "other"]
Phase = Literal["idle", "checking", "downloading", "verifying", "ready", "applying", "error"]

_VERSION_RE = re.compile(
    r"^v?(?P<major>\d+)(?:\.(?P<minor>\d+))?(?:\.(?P<patch>\d+))?"
    r"(?:[-.]?(?P<pre_type>a|alpha|b|beta|rc|pre|dev)[.-]?(?P<pre_num>\d*))?$",
    re.IGNORECASE,
)
_PRE_RANK = {
    "dev": 0,
    "a": 1,
    "alpha": 1,
    "b": 2,
    "beta": 2,
    "pre": 3,
    "rc": 4,
}


def parse_version(text: str) -> tuple[int, int, int, int, int]:
    """Turn a version string such as `0.2.2`, `v0.3.0rc1`, or `0.3.0-beta.2` into a sortable tuple.

    Final releases sort above any pre-release with the same `(major, minor, patch)`.
    """
    cleaned = text.strip()
    match = _VERSION_RE.match(cleaned)
    if not match:
        raise ValueError(f"Unsupported version string: {text!r}")
    major = int(match.group("major"))
    minor = int(match.group("minor") or 0)
    patch = int(match.group("patch") or 0)
    pre_type = match.group("pre_type")
    if pre_type is None:
        return (major, minor, patch, 99, 0)
    pre_num = int(match.group("pre_num") or 0)
    return (major, minor, patch, _PRE_RANK[pre_type.lower()], pre_num)


def is_newer(candidate: str, current: str = __version__) -> bool:
    """Return True when `candidate` is strictly newer than `current`."""
    try:
        return parse_version(candidate) > parse_version(current)
    except ValueError:
        return False


def is_prerelease_version(text: str) -> bool:
    """Return True when the version string carries a pre-release suffix."""
    try:
        return parse_version(text)[3] < 99
    except ValueError:
        return False


def project_root() -> Path:
    """Find the folder holding `pyproject.toml`, or `AVOC_ROOT` when launched from the zip."""
    env_root = os.environ.get("AVOC_ROOT")
    if env_root:
        candidate = Path(env_root)
        if candidate.is_dir():
            return candidate.resolve()
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "pyproject.toml").is_file():
            return parent
    return Path.cwd().resolve()


def detect_install_mode(root: Path | None = None) -> InstallMode:
    """Tell whether avoc runs from a git checkout, the Windows zip download, or elsewhere."""
    base = (root or project_root()).resolve()
    if (base / ".git").exists():
        return "git"
    if (base / "scripts" / "release" / "env.bat").is_file():
        return "portable"
    return "other"


def state_path(root: Path | None = None, mode: InstallMode | None = None) -> Path:
    """Where update preferences and the last check result are saved."""
    base = (root or project_root()).resolve()
    kind = mode or detect_install_mode(base)
    if kind == "portable":
        return base / ".runtime" / "update-state.json"
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA")
        cache = Path(local) / "avoc" if local else Path.home() / ".cache" / "avoc"
    else:
        xdg = os.environ.get("XDG_CACHE_HOME")
        cache = Path(xdg) / "avoc" if xdg else Path.home() / ".cache" / "avoc"
    return cache / "update-state.json"


def _normalize_mirror(value: str) -> str:
    text = value.strip()
    if not text or text == "direct":
        return "direct"
    if text == "auto":
        return "auto"
    if not text.startswith(("http://", "https://")):
        raise ValueError(
            say(
                "镜像地址必须以 http:// 或 https:// 开头",
                "Mirror URL must start with http:// or https://",
            )
        )
    return text if text.endswith("/") else text + "/"


def _candidate_urls(url: str, mirror: str) -> list[tuple[str, float]]:
    """Build ordered `(url, timeout)` attempts according to the mirror setting."""
    env_mirror = os.environ.get("AVOC_UPDATE_MIRROR", "").strip()
    effective = env_mirror if env_mirror else mirror
    if effective == "direct" or not url.startswith("https://github.com/"):
        return [(url, DIRECT_TIMEOUT)]
    if effective == "auto":
        attempts: list[tuple[str, float]] = [(url, DIRECT_TIMEOUT)]
        for prefix in DEFAULT_MIRRORS:
            attempts.append((f"{prefix}{url}", MIRROR_TIMEOUT))
        return attempts
    prefix = effective if effective.endswith("/") else effective + "/"
    return [(f"{prefix}{url}", MIRROR_TIMEOUT), (url, DIRECT_TIMEOUT)]


def _http_get_json(url: str, mirror: str = "auto") -> Any:
    """Fetch JSON from `url`, applying mirror fallback for `github.com` URLs."""
    last_error: Exception | None = None
    for target, timeout in _candidate_urls(url, mirror):
        req = urllib.request.Request(
            target,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "application/vnd.github+json, application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            last_error = exc
    assert last_error is not None
    raise OSError(str(last_error)) from last_error


@dataclass(frozen=True)
class ReleaseInfo:
    version: str
    tag: str
    prerelease: bool
    published_at: str
    zip_url: str
    zip_sha256: str
    zip_size: int
    release_url: str
    notes_zh: str
    notes_en: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "tag": self.tag,
            "prerelease": self.prerelease,
            "published_at": self.published_at,
            "zip_url": self.zip_url,
            "zip_sha256": self.zip_sha256,
            "zip_size": self.zip_size,
            "release_url": self.release_url,
            "notes_zh": self.notes_zh,
            "notes_en": self.notes_en,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ReleaseInfo:
        return cls(
            version=str(data.get("version", "")).lstrip("v"),
            tag=str(data.get("tag", "")),
            prerelease=bool(data.get("prerelease", False)),
            published_at=str(data.get("published_at", "")),
            zip_url=str(data.get("zip_url", "")),
            zip_sha256=str(data.get("zip_sha256", "")).lower(),
            zip_size=int(data.get("zip_size", 0) or 0),
            release_url=str(data.get("release_url", "")),
            notes_zh=str(data.get("notes_zh", "")),
            notes_en=str(data.get("notes_en", "")),
        )


def _release_from_github_api(item: dict[str, Any], mirror: str) -> ReleaseInfo | None:
    """Convert one GitHub Releases API object into a `ReleaseInfo`."""
    tag = str(item.get("tag_name", "")).strip()
    if not tag:
        return None
    version = tag.lstrip("v")
    try:
        parse_version(version)
    except ValueError:
        return None

    assets = item.get("assets") or []
    # Prefer the release's own latest.json when present: it carries bilingual notes and sha256.
    for asset in assets:
        if asset.get("name") == "latest.json" and asset.get("browser_download_url"):
            try:
                meta = _http_get_json(str(asset["browser_download_url"]), mirror=mirror)
                if isinstance(meta, dict) and meta.get("version"):
                    return ReleaseInfo.from_dict(meta)
            except OSError:
                break

    zip_url = ""
    zip_size = 0
    zip_sha256 = ""
    for asset in assets:
        name = str(asset.get("name", ""))
        if name.endswith("-windows.zip") and asset.get("browser_download_url"):
            zip_url = str(asset["browser_download_url"])
            zip_size = int(asset.get("size", 0) or 0)
            digest = str(asset.get("digest", ""))
            if digest.startswith("sha256:"):
                zip_sha256 = digest.removeprefix("sha256:").lower()
            break

    body = str(item.get("body") or "").strip()
    return ReleaseInfo(
        version=version,
        tag=tag,
        prerelease=bool(item.get("prerelease", False)) or is_prerelease_version(version),
        published_at=str(item.get("published_at") or ""),
        zip_url=zip_url,
        zip_sha256=zip_sha256,
        zip_size=zip_size,
        release_url=str(item.get("html_url") or f"https://github.com/{REPO}/releases/tag/{tag}"),
        notes_zh=body,
        notes_en=body,
    )


def fetch_latest_release(
    channel: Channel = "stable",
    mirror: str = "auto",
    repo: str = REPO,
) -> ReleaseInfo | None:
    """Fetch the newest release for `channel` (`"stable"` or `"prerelease"`)."""
    if channel == "stable":
        manifest_url = f"https://github.com/{repo}/releases/latest/download/latest.json"
        try:
            data = _http_get_json(manifest_url, mirror=mirror)
            if isinstance(data, dict) and data.get("version"):
                return ReleaseInfo.from_dict(data)
        except OSError:
            pass
        api_url = f"https://api.github.com/repos/{repo}/releases/latest"
        data = _http_get_json(api_url, mirror="direct")
        if isinstance(data, dict):
            return _release_from_github_api(data, mirror=mirror)
        return None

    # Pre-release channel: inspect recent non-draft releases and pick the highest version.
    api_url = f"https://api.github.com/repos/{repo}/releases?per_page=15"
    items = _http_get_json(api_url, mirror="direct")
    if not isinstance(items, list):
        return None
    best: ReleaseInfo | None = None
    for item in items:
        if not isinstance(item, dict) or item.get("draft"):
            continue
        info = _release_from_github_api(item, mirror=mirror)
        if info is None:
            continue
        if best is None or parse_version(info.version) > parse_version(best.version):
            best = info
    return best


def sha256_file(path: Path) -> str:
    """Return the lowercase SHA-256 hex digest of a file."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().lower()


def download_archive(
    url: str,
    dest: Path,
    *,
    mirror: str = "auto",
    expected_sha256: str = "",
    on_progress: Callable[[int, int], None] | None = None,
) -> Path:
    """Download `url` to `dest`, trying mirrors when configured, and verify SHA-256 if provided."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_suffix(dest.suffix + ".part")
    last_error: Exception | None = None

    for target, _ in _candidate_urls(url, mirror):
        req = urllib.request.Request(target, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=DOWNLOAD_TIMEOUT) as resp:
                total = int(resp.headers.get("Content-Length") or 0)
                downloaded = 0
                with part.open("wb") as out:
                    while True:
                        chunk = resp.read(256 * 1024)
                        if not chunk:
                            break
                        out.write(chunk)
                        downloaded += len(chunk)
                        if on_progress is not None:
                            on_progress(downloaded, total)
            if expected_sha256:
                actual = sha256_file(part)
                if actual != expected_sha256.lower():
                    part.unlink(missing_ok=True)
                    raise ValueError(
                        say(
                            "下载的安装包校验失败（SHA-256 不匹配）",
                            "Downloaded archive checksum mismatch (SHA-256)",
                        )
                    )
            if dest.exists():
                dest.unlink()
            part.replace(dest)
            return dest
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            part.unlink(missing_ok=True)
            last_error = exc
    assert last_error is not None
    raise OSError(str(last_error)) from last_error


def stage_archive(zip_path: Path, root: Path, target_version: str) -> Path:
    """Unpack `zip_path` into `.runtime/updates/staging` and write `pending.json`."""
    updates_dir = root / ".runtime" / "updates"
    staging_root = updates_dir / "staging"
    if staging_root.exists():
        shutil.rmtree(staging_root)
    staging_root.mkdir(parents=True, exist_ok=True)

    with zipfile.ZipFile(zip_path, "r") as zf:
        for member in zf.infolist():
            member_path = Path(member.filename)
            if member_path.is_absolute() or ".." in member_path.parts:
                raise ValueError(f"Unsafe path in archive: {member.filename}")
        zf.extractall(staging_root)

    # The release zip puts everything under a single `anime-voice-collector/` folder.
    entries = list(staging_root.iterdir())
    content_dir = entries[0] if len(entries) == 1 and entries[0].is_dir() else staging_root

    if not (content_dir / "pyproject.toml").is_file():
        raise ValueError(
            say(
                "更新包缺少 pyproject.toml，无法应用",
                "Update archive is missing pyproject.toml and cannot be applied",
            )
        )

    pending = updates_dir / "pending.json"
    pending.write_text(
        json.dumps(
            {
                "target_version": target_version,
                "staging_dir": str(content_dir.resolve()),
                "zip_path": str(zip_path.resolve()),
                "created_at": time.time(),
            },
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return pending


def spawn_detached_updater(
    root: Path, pending: Path, *, wait_pid: int | None = None, restart_args: list[str] | None = None
) -> None:
    """Copy `apply_update.ps1` to a temp path and launch it in a separate Windows process."""
    script_src = root / "scripts" / "release" / "apply_update.ps1"
    if not script_src.is_file():
        raise FileNotFoundError(f"Missing updater script: {script_src}")
    script_copy = Path(tempfile.gettempdir()) / f"avoc-apply-update-{os.getpid()}.ps1"
    shutil.copy2(script_src, script_copy)
    cmd = [
        "powershell",
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(script_copy),
        "-Root",
        str(root),
        "-Pending",
        str(pending),
    ]
    if wait_pid is not None:
        cmd += ["-WaitPid", str(wait_pid)]
    if restart_args is None:
        cmd.append("-NoRestart")
    creationflags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
    subprocess.Popen(cmd, cwd=str(root), creationflags=creationflags)


@dataclass
class UpdateManager:
    """Tracks update state for a running server or CLI session."""

    root: Path = field(default_factory=project_root)
    current_version: str = __version__
    repo: str = REPO
    busy_check: Callable[[], str | None] | None = None
    on_apply_exit: Callable[[], None] | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    _mode: InstallMode = field(init=False)
    _state_file: Path = field(init=False)
    _channel: Channel = field(default="stable", init=False)
    _mirror: str = field(default="auto", init=False)
    _auto_check: bool = field(default=True, init=False)
    _skipped_version: str | None = field(default=None, init=False)
    _checked_at: float | None = field(default=None, init=False)
    _latest: ReleaseInfo | None = field(default=None, init=False)
    _phase: Phase = field(default="idle", init=False)
    _progress: float = field(default=0.0, init=False)
    _downloaded_bytes: int = field(default=0, init=False)
    _total_bytes: int = field(default=0, init=False)
    _message: str = field(default="", init=False)
    _error: str | None = field(default=None, init=False)
    _restart_requested: bool = field(default=False, init=False)

    def __post_init__(self) -> None:
        self._mode = detect_install_mode(self.root)
        self._state_file = state_path(self.root, self._mode)
        self._load()
        if os.environ.get("AVOC_NO_UPDATE_CHECK") == "1":
            self._auto_check = False

    @property
    def restart_requested(self) -> bool:
        with self._lock:
            return self._restart_requested

    def _load(self) -> None:
        if not self._state_file.is_file():
            return
        try:
            raw = json.loads(self._state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        ch = raw.get("channel")
        if ch in ("stable", "prerelease"):
            self._channel = ch
        mirror = raw.get("mirror")
        if isinstance(mirror, str):
            try:
                self._mirror = _normalize_mirror(mirror)
            except ValueError:
                self._mirror = "auto"
        if isinstance(raw.get("auto_check"), bool):
            self._auto_check = raw["auto_check"]
        skipped = raw.get("skipped_version")
        if isinstance(skipped, str) and skipped.strip():
            self._skipped_version = skipped.strip()
        checked = raw.get("checked_at")
        if isinstance(checked, (int, float)):
            self._checked_at = float(checked)
        latest = raw.get("latest")
        if isinstance(latest, dict) and latest.get("version"):
            self._latest = ReleaseInfo.from_dict(latest)

    def _save(self) -> None:
        payload = {
            "channel": self._channel,
            "mirror": self._mirror,
            "auto_check": self._auto_check,
            "skipped_version": self._skipped_version,
            "checked_at": self._checked_at,
            "latest": self._latest.to_dict() if self._latest else None,
        }
        try:
            self._state_file.parent.mkdir(parents=True, exist_ok=True)
            self._state_file.write_text(
                json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8"
            )
        except OSError:
            pass

    def status(self) -> dict[str, Any]:
        busy_reason = self.busy_check() if self.busy_check else None
        with self._lock:
            latest = self._latest
            available = latest is not None and is_newer(latest.version, self.current_version)
            return {
                "current_version": self.current_version,
                "install_mode": self._mode,
                "channel": self._channel,
                "mirror": self._mirror,
                "auto_check": self._auto_check,
                "skipped_version": self._skipped_version,
                "checked_at": self._checked_at,
                "available": available,
                "latest": latest.to_dict() if latest else None,
                "phase": self._phase,
                "progress": round(self._progress, 4),
                "downloaded_bytes": self._downloaded_bytes,
                "total_bytes": self._total_bytes,
                "message": self._message,
                "error": self._error,
                "busy_reason": busy_reason,
            }

    def check(self, *, force: bool = False) -> dict[str, Any]:
        """Check GitHub Releases synchronously unless the cached check is still fresh."""
        with self._lock:
            if self._phase in ("downloading", "verifying", "applying"):
                return self.status()
            if (
                not force
                and self._checked_at is not None
                and (time.time() - self._checked_at) < CHECK_INTERVAL
            ):
                return self.status()
            channel = self._channel
            mirror = self._mirror
            self._phase = "checking"
            self._error = None
            self._message = say("正在检查更新…", "Checking for updates…")

        try:
            info = fetch_latest_release(channel=channel, mirror=mirror, repo=self.repo)
        except OSError as exc:
            with self._lock:
                self._phase = "error" if force else "idle"
                self._error = (
                    say(
                        f"检查更新失败：{exc}",
                        f"Could not check for updates: {exc}",
                    )
                    if force
                    else None
                )
                self._message = ""
            return self.status()

        with self._lock:
            self._latest = info
            self._checked_at = time.time()
            self._phase = "idle"
            self._error = None
            self._message = ""
            self._save()
        return self.status()

    def check_in_background(self, *, force: bool = False) -> None:
        """Start a non-blocking update check if auto-check is enabled (or `force` is True)."""
        with self._lock:
            if not force and not self._auto_check:
                return
            if (
                not force
                and self._checked_at is not None
                and (time.time() - self._checked_at) < CHECK_INTERVAL
            ):
                return
        threading.Thread(target=self.check, kwargs={"force": force}, daemon=True).start()

    def update_settings(
        self,
        *,
        channel: Channel | None = None,
        mirror: str | None = None,
        auto_check: bool | None = None,
        skipped_version: str | None = None,
        clear_skipped: bool = False,
    ) -> dict[str, Any]:
        channel_changed = False
        with self._lock:
            if channel is not None and channel != self._channel:
                self._channel = channel
                self._checked_at = None
                channel_changed = True
            if mirror is not None:
                self._mirror = _normalize_mirror(mirror)
            if auto_check is not None:
                self._auto_check = auto_check
            if clear_skipped:
                self._skipped_version = None
            elif skipped_version is not None:
                self._skipped_version = skipped_version.strip() or None
            self._save()
        if channel_changed:
            return self.check(force=True)
        return self.status()

    def start_install(self) -> dict[str, Any]:
        """Download, verify, stage, and trigger installation for portable Windows installs."""
        busy_reason = self.busy_check() if self.busy_check else None
        if busy_reason:
            raise ValueError(busy_reason)
        with self._lock:
            if self._mode != "portable":
                raise ValueError(
                    say(
                        "仅 Windows 绿色版支持一键自动更新；"
                        "Git 仓库请运行 git pull && uv sync --locked",
                        "One-click update is only available for the Windows zip download; "
                        "for git checkouts, run git pull && uv sync --locked",
                    )
                )
            if self._phase in ("downloading", "verifying", "applying"):
                return self.status()
            latest = self._latest
            if latest is None or not is_newer(latest.version, self.current_version):
                raise ValueError(say("当前已是最新版本", "Already on the latest version"))
            if not latest.zip_url:
                raise ValueError(
                    say(
                        "该版本未附带 Windows 更新包，请前往下载页手动获取",
                        "This release has no Windows zip asset; open the release page instead",
                    )
                )
            self._phase = "downloading"
            self._progress = 0.0
            self._downloaded_bytes = 0
            self._total_bytes = latest.zip_size
            self._error = None
            self._message = say(
                f"正在下载 v{latest.version}…",
                f"Downloading v{latest.version}…",
            )
            mirror = self._mirror

        threading.Thread(target=self._run_install, args=(latest, mirror), daemon=True).start()
        return self.status()

    def _run_install(self, release: ReleaseInfo, mirror: str) -> None:
        zip_name = f"anime-voice-collector-v{release.version}-windows.zip"
        dest = self.root / ".runtime" / "updates" / zip_name

        def on_progress(done: int, total: int) -> None:
            size = total or release.zip_size
            with self._lock:
                self._downloaded_bytes = done
                self._total_bytes = size
                self._progress = min(1.0, done / size) if size > 0 else 0.0

        try:
            download_archive(
                release.zip_url,
                dest,
                mirror=mirror,
                expected_sha256=release.zip_sha256,
                on_progress=on_progress,
            )
            with self._lock:
                self._phase = "verifying"
                self._progress = 1.0
                self._message = say("正在校验并解压更新包…", "Verifying and unpacking update…")
            pending = stage_archive(dest, self.root, release.version)
            with self._lock:
                self._phase = "applying"
                self._message = say(
                    "正在应用更新并重启服务，请稍候…",
                    "Applying update and restarting the server…",
                )
                self._restart_requested = True
            # Give the browser a brief moment to receive the "applying" phase before shutting down.
            time.sleep(0.8)
            if os.environ.get("AVOC_LAUNCHER") != "start.bat" and sys.platform == "win32":
                spawn_detached_updater(self.root, pending, wait_pid=os.getpid())
            if self.on_apply_exit is not None:
                self.on_apply_exit()
        except (OSError, ValueError, zipfile.BadZipFile) as exc:
            with self._lock:
                self._phase = "error"
                self._error = str(exc)
                self._message = ""
