"""Find matching subtitles for an episode: locally (same folder or inside the video file)
and online (normalizing the title with Bangumi / AniList, then searching Jimaku.cc, ASSRT
and building ready-to-open search links).

All network calls use the Python standard library (`urllib.request`) so no extra runtime
dependencies are needed. Personal API keys are kept in the user's own config folder outside
any workspace, and the last matched show is remembered per workspace so later episodes need
no re-typing.
"""

from __future__ import annotations

import contextvars
import gzip
import html
import ipaddress
import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
from typing import Any

from avoc.batch import SUBTITLE_SUFFIXES, VIDEO_SUFFIXES, episode_number
from avoc.language import say

USER_AGENT = "anime-voice-collector/0.2 (+https://github.com/RainZL0/anime-voice-collector)"
HTTP_TIMEOUT = 12
MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024
MAX_BATCH_EXTRACT_BYTES = 50 * 1024 * 1024

TEXT_SUBTITLE_CODECS = {
    "ass": ".ass",
    "ssa": ".ass",
    "subrip": ".srt",
    "srt": ".srt",
    "webvtt": ".srt",
    "mov_text": ".srt",
    "text": ".srt",
}
"""Embedded subtitle codecs ffmpeg can turn into ASS or SRT. Bitmap subtitles (PGS, VobSub)
are skipped for extraction because they hold pictures rather than text."""

COPY_SUBTITLE_CODECS = {"ass", "ssa", "subrip", "srt"}

ISO639_TO_SHORT = {
    "jpn": "ja",
    "ja": "ja",
    "jap": "ja",
    "zho": "zh",
    "chi": "zh",
    "zh": "zh",
    "chs": "zh",
    "cht": "zh",
    "sc": "zh",
    "tc": "zh",
    "eng": "en",
    "en": "en",
    "kor": "ko",
    "ko": "ko",
}

GENERIC_FOLDERS = {
    "anime",
    "animes",
    "video",
    "videos",
    "download",
    "downloads",
    "desktop",
    "documents",
    "media",
    "movies",
    "shows",
    "tv",
    "bd",
    "bdrip",
    "web",
    "webrip",
    "raw",
    "raws",
    "sp",
    "sps",
    "ova",
    "ovas",
    "special",
    "specials",
    "season",
    "subs",
    "subtitles",
    "new folder",
    "新建文件夹",
    "下载",
    "视频",
    "动画",
    "番剧",
}

CN_DIGITS = {
    "一": 1,
    "二": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
    "十": 10,
}

SEASON_RULES = [
    re.compile(r"\bS(\d{1,2})\s*E\d{1,3}\b", re.IGNORECASE),
    re.compile(r"\bSeason\s*(\d{1,2})\b", re.IGNORECASE),
    re.compile(r"\bS(\d{1,2})\b", re.IGNORECASE),
    re.compile(r"第\s*(\d{1,2})\s*[季期部]"),
    re.compile(r"第\s*([一二三四五六七八九十])\s*[季期部]"),
    re.compile(r"\b(\d{1,2})(?:nd|rd|th)\s+Season\b", re.IGNORECASE),
]

BRACKETED = re.compile(r"\[[^\]]*\]|【[^】]*】|\([^)]*\)|（[^）]*）")
TECH_WORDS = re.compile(
    r"\b(?:"
    r"2160p|1080p|720p|480p|4k|uhd|fhd|hd|"
    r"x264|x265|h\.?264|h\.?265|hevc|avc|av1|vp9|"
    r"10bit|8bit|ma10p|hi10p|hi10|yuv420p10|"
    r"flac|aac|opus|ac3|eac3|dts|ddp[\d.]*|mp3|wav|"
    r"bdrip|webrip|web-?dl|dvdrip|remux|bluray|blu-?ray|bd|tvrip|hdtv|raw|"
    r"chs|cht|gb|big5|jpn|jap|eng|sc|tc|jian|fan|bilingual|multi-?sub|"
    r"v\d|uncensored|repack|proper|fin|end|complete"
    r")\b",
    re.IGNORECASE,
)
EPISODE_STRIP = [
    re.compile(r"\bS\d{1,2}\s*E\d{1,3}(?:v\d)?\b", re.IGNORECASE),
    re.compile(r"\bSeason\s*\d{1,2}\b", re.IGNORECASE),
    re.compile(r"第\s*\d{1,2}\s*[季期部]"),
    re.compile(r"\bS\d{1,2}\b", re.IGNORECASE),
    re.compile(r"第\s*\d{1,3}\s*[話话集回]"),
    re.compile(r"\b(?:EP?|#)\s?\d{1,3}(?:v\d)?\b", re.IGNORECASE),
    re.compile(r"(?:\s+-\s+|\s+)\d{1,3}(?:v\d)?(?=\s|$)", re.IGNORECASE),
]
CRC_HEX = re.compile(r"\b[0-9A-Fa-f]{8}\b")
SPLIT_CANDIDATES = re.compile(r"\s*(?:/|／|\||｜|\s+OR\s+)\s*", re.IGNORECASE)
CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uf900-\ufaff]")
KANA_RE = re.compile(r"[\u3040-\u30ff]")
LATIN_RE = re.compile(r"[A-Za-z]{2,}")

ALLOWED_DOWNLOAD_SUFFIXES = (
    "jimaku.cc",
    "kitsunekko.net",
    "animetosho.org",
    "assrt.net",
    "assrt.org",
    "file0.assrt.net",
)


@dataclass
class VideoClues:
    raw_name: str
    primary_query: str
    queries: list[str]
    season: int | None
    episode: int | None


@dataclass
class WorkCandidate:
    key: str
    title: str
    native: str = ""
    romaji: str = ""
    english: str = ""
    aliases: list[str] = field(default_factory=list)
    year: int | None = None
    episodes: int | None = None
    kind: str = "anime"
    anilist_id: int | None = None
    bangumi_id: int | None = None


@dataclass
class OnlineSubtitle:
    id: str
    source: str
    name: str
    url: str
    format: str
    language: str
    size: int | None = None
    episode: int | None = None
    note: str = ""


def _config_path() -> Path:
    """User-level settings file for personal subtitle site keys, outside any workspace."""
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    return base / "avoc" / "subtitle_keys.json"


def read_keys() -> dict[str, str]:
    """Read personal API keys from the user's config file, falling back to environment variables."""
    keys: dict[str, str] = {}
    path = _config_path()
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for name in ("jimaku", "assrt"):
                    value = raw.get(name)
                    if isinstance(value, str) and value.strip():
                        keys[name] = value.strip()
        except (OSError, ValueError):
            pass
    if not keys.get("jimaku") and os.environ.get("JIMAKU_API_KEY", "").strip():
        keys["jimaku"] = os.environ["JIMAKU_API_KEY"].strip()
    if not keys.get("assrt") and os.environ.get("ASSRT_TOKEN", "").strip():
        keys["assrt"] = os.environ["ASSRT_TOKEN"].strip()
    return keys


def save_keys(*, jimaku: str | None = None, assrt: str | None = None) -> dict[str, bool]:
    """Save or clear personal API keys in the user's config folder. Passing None leaves a key as
    it is; passing an empty string clears it."""
    path = _config_path()
    current: dict[str, str] = {}
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                current = {k: str(v) for k, v in raw.items() if isinstance(v, str)}
        except (OSError, ValueError):
            current = {}
    if jimaku is not None:
        cleaned = jimaku.strip()
        if cleaned:
            current["jimaku"] = cleaned
        else:
            current.pop("jimaku", None)
    if assrt is not None:
        cleaned = assrt.strip()
        if cleaned:
            current["assrt"] = cleaned
        else:
            current.pop("assrt", None)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(current, ensure_ascii=False, indent=2), encoding="utf-8")
    return key_status()


def key_status() -> dict[str, bool]:
    keys = read_keys()
    return {
        "jimaku": bool(keys.get("jimaku")),
        "assrt": bool(keys.get("assrt")),
    }


def _remembered_work_path(labels_dir: Path) -> Path:
    return labels_dir / "subtitle_work.json"


def read_remembered_work(labels_dir: Path) -> dict[str, Any] | None:
    path = _remembered_work_path(labels_dir)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) and data.get("key") else None
    except (OSError, ValueError):
        return None


def save_remembered_work(labels_dir: Path, work: dict[str, Any] | None) -> None:
    path = _remembered_work_path(labels_dir)
    if not work:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(work, ensure_ascii=False, indent=2), encoding="utf-8")


# ── Local discovery (same folder + embedded subtitle tracks) ────────────────────────────


_JA_TAG_RE = re.compile(
    r"(?:日文|日语|日語|日字|简日|繁日|簡日|中日|日双|日雙)"
    r"|(?:^|[\s._\-\[\]()【】])日(?=$|[\s._\-\[\]()【】])"
)
_ZH_TAG_RE = re.compile(
    r"(?:中文|中字|简体|繁体|簡體|繁體|简中|繁中|簡中|简日|繁日|簡日|中日|双语|雙語)"
    r"|(?:^|[\s._\-\[\]()【】])[中简繁簡](?=$|[\s._\-\[\]()【】])"
)


def _guess_language_from_name(name: str) -> str:
    lower = name.lower()
    tokens = set(re.split(r"[^a-z0-9\u4e00-\u9fff]+", lower))
    has_ja = bool(tokens & {"ja", "jp", "jpn", "jap", "japanese"} or _JA_TAG_RE.search(name))
    has_zh = bool(
        tokens & {"zh", "zho", "chi", "chs", "cht", "sc", "tc", "gb", "big5", "chinese"}
        or _ZH_TAG_RE.search(name)
    )
    if has_ja and has_zh:
        return "ja+zh"
    if has_ja:
        return "ja"
    if has_zh:
        return "zh"
    if tokens & {"en", "eng", "english"}:
        return "en"
    if tokens & {"ko", "kor", "korean"}:
        return "ko"
    return ""


def _normalize_tag(tag: str, title: str = "") -> str:
    cleaned = tag.strip().lower()
    if cleaned in ISO639_TO_SHORT:
        return ISO639_TO_SHORT[cleaned]
    if len(cleaned) >= 2 and cleaned[:2] in ("ja", "zh", "en", "ko"):
        return cleaned[:2]
    return _guess_language_from_name(title)


def embedded_subtitle_tracks(video: Path) -> list[dict[str, Any]]:
    """List subtitle tracks embedded inside a video container using ffprobe."""
    probe = shutil.which("ffprobe")
    if probe is None or not video.is_file():
        return []
    proc = subprocess.run(
        [
            probe,
            "-v",
            "error",
            "-select_streams",
            "s",
            "-show_entries",
            "stream=codec_name:stream_tags=language,title:stream_disposition=default",
            "-of",
            "json",
            str(video),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    try:
        streams = json.loads(proc.stdout or "{}").get("streams", [])
    except ValueError:
        return []
    tracks: list[dict[str, Any]] = []
    for index, stream in enumerate(streams):
        codec = str(stream.get("codec_name", "")).lower()
        tags = stream.get("tags") or {}
        tag = str(tags.get("language", ""))
        title = str(tags.get("title", ""))
        tracks.append(
            {
                "number": index,
                "codec": codec,
                "tag": tag,
                "language": _normalize_tag(tag, title),
                "title": title,
                "default": bool((stream.get("disposition") or {}).get("default")),
                "extractable": codec in TEXT_SUBTITLE_CODECS,
            }
        )
    return tracks


def sibling_subtitles(video: Path) -> list[dict[str, Any]]:
    """Find subtitle files in the same folder that match this video's stem or episode number."""
    if not video.is_file():
        return []
    target_ep = episode_number(video.name)
    stem_lower = video.stem.lower()
    matches: list[dict[str, Any]] = []
    try:
        entries = sorted(video.parent.iterdir())
    except OSError:
        return []
    for entry in entries:
        if not entry.is_file() or entry.suffix.lower() not in SUBTITLE_SUFFIXES:
            continue
        same_stem = entry.stem.lower().startswith(stem_lower)
        ep = episode_number(entry.name)
        same_ep = target_ep is not None and ep == target_ep
        if not (same_stem or same_ep):
            continue
        matches.append(
            {
                "path": str(entry),
                "name": entry.name,
                "format": entry.suffix.lstrip(".").lower(),
                "language": _guess_language_from_name(entry.name),
                "exact": same_stem,
            }
        )
    matches.sort(key=lambda item: (not item["exact"], item["name"].lower()))
    return matches


def extract_embedded_subtitle(video: Path, track: int, dest_dir: Path) -> Path:
    """Extract one embedded text subtitle track from a video into `dest_dir`."""
    if not video.is_file():
        raise ValueError(say(f"找不到视频文件：{video}", f"cannot find the video: {video}"))
    tracks = embedded_subtitle_tracks(video)
    if track < 0 or track >= len(tracks):
        raise ValueError(
            say(
                f"视频里没有第 {track + 1} 条字幕轨",
                f"no subtitle track #{track + 1} in the video",
            )
        )
    chosen = tracks[track]
    if not chosen["extractable"]:
        raise ValueError(
            say(
                f"这条字幕轨是图片格式（{chosen['codec']}），不能直接导出文字字幕",
                f"this subtitle track is image-based ({chosen['codec']}) "
                "and cannot be extracted as text",
            )
        )
    exe = shutil.which("ffmpeg")
    if exe is None:
        raise ValueError(
            say(
                "找不到 FFmpeg，无法提取内封字幕",
                "FFmpeg was not found, so subtitles cannot be extracted",
            )
        )
    ext = TEXT_SUBTITLE_CODECS[chosen["codec"]]
    lang = chosen["language"] or chosen["tag"]
    lang_part = f".{re.sub(r'[^A-Za-z0-9_-]+', '', lang)}" if lang else ""
    dest_dir.mkdir(parents=True, exist_ok=True)
    safe_stem = re.sub(r'[<>:"/\\|?*]+', "_", video.stem).strip(" .") or "episode"
    out = dest_dir / f"{safe_stem}.track{track + 1}{lang_part}{ext}"
    codec_arg = "copy" if chosen["codec"] in COPY_SUBTITLE_CODECS else "srt"
    proc = subprocess.run(
        [
            exe,
            "-v",
            "error",
            "-y",
            "-i",
            str(video),
            "-map",
            f"0:s:{track}",
            "-c:s",
            codec_arg,
            str(out),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0 or not out.is_file():
        out.unlink(missing_ok=True)
        detail = proc.stderr.strip()[:300]
        raise ValueError(
            say(f"提取内封字幕失败：{detail}", f"could not extract embedded subtitles: {detail}")
        )
    return out


def _describe_subtitle_folder(dir_path: Path, *, same_as_videos: bool) -> dict[str, Any] | None:
    try:
        subs = [
            entry
            for entry in sorted(dir_path.iterdir())
            if entry.is_file() and entry.suffix.lower() in SUBTITLE_SUFFIXES
        ]
    except OSError:
        return None
    if not subs:
        return None
    languages: list[str] = []
    for sub in subs:
        lang = _guess_language_from_name(sub.name)
        if lang and lang not in languages:
            languages.append(lang)
    return {
        "path": str(dir_path),
        "name": dir_path.name or str(dir_path),
        "count": len(subs),
        "languages": languages,
        "same_as_videos": same_as_videos,
    }


def folder_subtitles(folder: Path) -> dict[str, Any]:
    """Inspect a folder of videos for title clues, local subtitle folders, and embedded tracks."""
    if not folder.is_dir():
        clues = parse_video_clues(str(folder))
        clues.episode = None
        return {"clues": clues, "folders": [], "embedded": [], "video_count": 0}
    try:
        entries = sorted(folder.iterdir())
    except OSError:
        entries = []
    videos = [p for p in entries if p.is_file() and p.suffix.lower() in VIDEO_SUFFIXES]
    clues = parse_video_clues(str(videos[0]) if videos else str(folder))
    clues.episode = None

    local_folders: list[dict[str, Any]] = []
    if same := _describe_subtitle_folder(folder, same_as_videos=True):
        local_folders.append(same)
    for entry in entries:
        if not entry.is_dir() or entry.name.startswith("."):
            continue
        if found := _describe_subtitle_folder(entry, same_as_videos=False):
            local_folders.append(found)

    embedded = embedded_subtitle_tracks(videos[0]) if videos else []
    return {
        "clues": clues,
        "folders": local_folders,
        "embedded": embedded,
        "video_count": len(videos),
    }


def extract_embedded_subtitles_batch(
    video_folder: Path, track: int, dest_dir: Path
) -> dict[str, Any]:
    """Extract one embedded text subtitle track from every video in `video_folder`."""
    folder = video_folder.parent if video_folder.is_file() else video_folder
    if not folder.is_dir():
        raise ValueError(
            say(f"找不到视频文件夹：{folder}", f"cannot find the video folder: {folder}")
        )
    videos = sorted(
        p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in VIDEO_SUFFIXES
    )
    if not videos:
        raise ValueError(
            say(f"文件夹中没有视频文件：{folder}", f"no video files found in: {folder}")
        )
    safe_folder = _safe_filename(folder.name, "videos")
    target_dir = _unique_dest_dir(dest_dir, f"{safe_folder}-track{track + 1}")
    target_dir.mkdir(parents=True, exist_ok=True)
    extracted = 0
    skipped = 0
    first_error: ValueError | None = None
    for video in videos:
        try:
            extract_embedded_subtitle(video, track, target_dir)
            extracted += 1
        except ValueError as exc:
            skipped += 1
            if first_error is None:
                first_error = exc
    if extracted == 0:
        shutil.rmtree(target_dir, ignore_errors=True)
        if first_error is not None:
            raise first_error
        raise ValueError(say("未能提取任何内封字幕", "could not extract any embedded subtitles"))
    return {"folder": str(target_dir), "extracted": extracted, "skipped": skipped}


# ── Filename and folder clue extraction ─────────────────────────────────────────────────


def _extract_season(text: str) -> int | None:
    for rule in SEASON_RULES:
        if found := rule.search(text):
            raw = found.group(1)
            value = CN_DIGITS[raw] if raw in CN_DIGITS else int(raw)
            if 1 <= value <= 20:
                return value
    return None


def _clean_title_piece(text: str) -> str:
    cleaned = BRACKETED.sub(" ", text)
    cleaned = CRC_HEX.sub(" ", cleaned)
    for rule in EPISODE_STRIP:
        cleaned = rule.sub(" ", cleaned)
    cleaned = TECH_WORDS.sub(" ", cleaned)
    cleaned = re.sub(r"[._]+", " ", cleaned)
    cleaned = re.sub(r"\s*[-–—]\s*$", "", cleaned)
    cleaned = re.sub(r"^\s*[-–—]\s*", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -–—[]()【】")
    return cleaned


def split_or_queries(text: str) -> list[str]:
    """Split a bilingual or OR-separated query into clean, deduplicated search terms."""
    parts = [p.strip(" -–—") for p in SPLIT_CANDIDATES.split(text) if p.strip(" -–—")]
    if len(parts) == 1:
        # Also split when a single piece clearly joins a CJK title and a Latin title side by side.
        only = parts[0]
        both = re.match(
            r"^([\u3040-\u30ff\u3400-\u9fff\uf900-\ufaff0-9！？!?\s·・：:]+?)"
            r"\s+([A-Za-z][A-Za-z0-9'\":!&\- ]{3,})$",
            only,
        )
        if both:
            parts = [both.group(1).strip(), both.group(2).strip()]
    seen: set[str] = set()
    unique: list[str] = []
    for part in parts:
        key = part.lower()
        if len(part) < 2 or key in seen:
            continue
        seen.add(key)
        unique.append(part)
    return unique[:4]


def _pure_path(text: str) -> PurePath:
    if "\\" in text or (len(text) >= 2 and text[1] == ":" and text[0].isalpha()):
        return PureWindowsPath(text)
    return PurePosixPath(text)


def parse_video_clues(path_text: str) -> VideoClues:
    """Extract clean title candidates, season and episode number from a video path (or folder)."""
    cleaned_input = path_text.strip().strip('"').strip("'")
    path: PurePath = _pure_path(cleaned_input) if cleaned_input else PurePosixPath()
    name = path.name
    stem = path.stem if path.suffix else path.name
    ep = episode_number(name) if name else None
    season = _extract_season(stem)

    # Check up to two parent folders for season and fallback title.
    folder_candidates: list[str] = []
    for parent in list(path.parents)[:3]:
        folder = parent.name.strip()
        if not folder or folder.endswith(":"):
            continue
        if season is None:
            season = _extract_season(folder)
        cleaned_folder = _clean_title_piece(folder)
        if cleaned_folder and cleaned_folder.lower() not in GENERIC_FOLDERS:
            folder_candidates.append(cleaned_folder)

    stem_clean = _clean_title_piece(stem)
    queries: list[str] = []
    if stem_clean and not stem_clean.isdigit() and stem_clean.lower() not in GENERIC_FOLDERS:
        queries.extend(split_or_queries(stem_clean))
    for folder_title in folder_candidates:
        for piece in split_or_queries(folder_title):
            if piece.lower() not in {q.lower() for q in queries}:
                queries.append(piece)

    primary = queries[0] if queries else ""
    return VideoClues(
        raw_name=name,
        primary_query=primary,
        queries=queries[:4],
        season=season,
        episode=ep,
    )


# ── HTTP helpers ────────────────────────────────────────────────────────────────────────


def _submit_in_context[**P, T](
    pool: ThreadPoolExecutor,
    fn: Callable[P, T],
    *args: P.args,
    **kwargs: P.kwargs,
) -> Future[T]:
    ctx = contextvars.copy_context()
    return pool.submit(lambda: ctx.run(fn, *args, **kwargs))


def _http_json(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: dict[str, Any] | None = None,
    timeout: int = HTTP_TIMEOUT,
) -> Any:
    req_headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    data: bytes | None = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        req_headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        return json.loads(raw.decode("utf-8", errors="replace"))


# ── Official work normalization (Bangumi + AniList) ─────────────────────────────────────


def _search_bangumi(keyword: str, limit: int = 6) -> list[WorkCandidate]:
    url = f"https://api.bgm.tv/v0/search/subjects?limit={limit}&offset=0"
    payload = {"keyword": keyword, "sort": "match", "filter": {"type": [2, 6]}}
    try:
        data = _http_json(url, method="POST", body=payload)
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        return []
    results: list[WorkCandidate] = []
    for item in data.get("data") or []:
        native = str(item.get("name") or "").strip()
        cn = str(item.get("name_cn") or "").strip()
        if not (native or cn):
            continue
        date = str(item.get("date") or "")
        year = int(date[:4]) if len(date) >= 4 and date[:4].isdigit() else None
        eps = item.get("eps")
        aliases = [t for t in dict.fromkeys([cn, native]) if t]
        results.append(
            WorkCandidate(
                key=f"bgm:{item['id']}",
                title=cn or native,
                native=native,
                aliases=aliases,
                year=year,
                episodes=int(eps) if isinstance(eps, int) and eps > 0 else None,
                kind="live" if item.get("type") == 6 else "anime",
                bangumi_id=int(item["id"]),
            )
        )
    return results


ANILIST_QUERY = """
query ($search: String, $perPage: Int) {
  Page(page: 1, perPage: $perPage) {
    media(search: $search, type: ANIME, sort: SEARCH_MATCH) {
      id
      title {
        native
        romaji
        english
      }
      synonyms
      seasonYear
      episodes
    }
  }
}
"""


def _search_anilist(keyword: str, limit: int = 6) -> list[WorkCandidate]:
    try:
        data = _http_json(
            "https://graphql.anilist.co",
            method="POST",
            body={"query": ANILIST_QUERY, "variables": {"search": keyword, "perPage": limit}},
        )
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        return []
    media = ((data.get("data") or {}).get("Page") or {}).get("media") or []
    results: list[WorkCandidate] = []
    for item in media:
        titles = item.get("title") or {}
        native = str(titles.get("native") or "").strip()
        romaji = str(titles.get("romaji") or "").strip()
        english = str(titles.get("english") or "").strip()
        synonyms = [str(s).strip() for s in (item.get("synonyms") or []) if str(s).strip()]
        aliases = [t for t in dict.fromkeys([native, romaji, english, *synonyms[:3]]) if t]
        if not aliases:
            continue
        year = item.get("seasonYear")
        eps = item.get("episodes")
        results.append(
            WorkCandidate(
                key=f"anilist:{item['id']}",
                title=romaji or english or native,
                native=native,
                romaji=romaji,
                english=english,
                aliases=aliases,
                year=int(year) if isinstance(year, int) else None,
                episodes=int(eps) if isinstance(eps, int) and eps > 0 else None,
                kind="anime",
                anilist_id=int(item["id"]),
            )
        )
    return results


def _norm_title(text: str) -> str:
    return re.sub(r"[\s\W_]+", "", text.lower())


def _merge_title_key(text: str) -> str:
    """Normalize a title for cross-site merging while preserving `!` and `?` counts
    (which distinguish seasons such as `ご注文はうさぎですか？` vs `？？`, `けいおん!` vs `!!`)."""
    normalized = text.lower().replace("？", "?").replace("！", "!")
    return re.sub(r"[^\w!?]+|_", "", normalized)


def search_works(
    query: str,
    *,
    extra_queries: list[str] | None = None,
    season: int | None = None,
    limit: int = 8,
) -> list[dict[str, Any]]:
    """Search Bangumi and AniList across one or more OR-split keywords, merge matches by
    original title, and enrich Chinese Bangumi hits with AniList IDs when available."""
    terms: list[str] = []
    for raw in [query, *(extra_queries or [])]:
        for piece in split_or_queries(raw):
            if piece.lower() not in {t.lower() for t in terms}:
                terms.append(piece)
    if not terms:
        return []

    bgm_hits: list[WorkCandidate] = []
    al_hits: list[WorkCandidate] = []
    query_terms = terms[:3]
    with ThreadPoolExecutor(max_workers=6) as pool:
        bgm_futures = [_submit_in_context(pool, _search_bangumi, term, 5) for term in query_terms]
        al_futures = [
            _submit_in_context(pool, _search_anilist, term, 5)
            for term in query_terms
            if LATIN_RE.search(term) or KANA_RE.search(term)
        ]
        for fut in bgm_futures:
            bgm_hits.extend(fut.result())
        for fut in al_futures:
            al_hits.extend(fut.result())

    # If the user searched in Chinese (so AniList wasn't queried directly), resolve the top
    # Bangumi anime hits' native Japanese titles on AniList so Jimaku.cc can match by anilist_id.
    if not al_hits and bgm_hits:
        native_targets = [hit.native for hit in bgm_hits[:3] if hit.kind == "anime" and hit.native]
        if native_targets:
            with ThreadPoolExecutor(max_workers=len(native_targets)) as pool:
                enrich_futures = [
                    _submit_in_context(pool, _search_anilist, native, 4)
                    for native in native_targets
                ]
                for fut in enrich_futures:
                    al_hits.extend(fut.result())

    merged: list[WorkCandidate] = []

    def _can_merge(existing: WorkCandidate, item: WorkCandidate) -> bool:
        if existing.bangumi_id and item.bangumi_id and existing.bangumi_id != item.bangumi_id:
            return False
        if existing.anilist_id and item.anilist_id and existing.anilist_id != item.anilist_id:
            return False
        if existing.year and item.year and existing.year != item.year:
            return False
        key_a = _merge_title_key(existing.native or existing.title)
        key_b = _merge_title_key(item.native or item.title)
        return bool(key_a and key_a == key_b)

    def _add(item: WorkCandidate) -> None:
        for existing in merged:
            if _can_merge(existing, item):
                if item.anilist_id and not existing.anilist_id:
                    existing.anilist_id = item.anilist_id
                    existing.key = f"anilist:{item.anilist_id}"
                if item.bangumi_id and not existing.bangumi_id:
                    existing.bangumi_id = item.bangumi_id
                if not existing.romaji and item.romaji:
                    existing.romaji = item.romaji
                if not existing.english and item.english:
                    existing.english = item.english
                if not existing.year and item.year:
                    existing.year = item.year
                if not existing.episodes and item.episodes:
                    existing.episodes = item.episodes
                # Prefer a Chinese display title if Bangumi provided one.
                if CJK_RE.search(item.title) and not CJK_RE.search(existing.title):
                    existing.title = item.title
                for alias in item.aliases:
                    if alias not in existing.aliases:
                        existing.aliases.append(alias)
                return
        merged.append(item)

    for item in bgm_hits:
        _add(item)
    for item in al_hits:
        _add(item)

    primary_key = _merge_title_key(terms[0])

    def _exact_boost(item: WorkCandidate) -> int:
        keys = {
            _merge_title_key(text)
            for text in (item.title, item.native, item.romaji, item.english)
            if text
        }
        return 0 if primary_key and primary_key in keys else 1

    if season is not None and season >= 2:
        cn_num = next((ch for ch, val in CN_DIGITS.items() if val == season), "")
        cn_alt = f"|{re.escape(cn_num)}" if cn_num else ""
        season_re = re.compile(
            rf"(?:\b(?:season\s*{season}|s{season}|{season}(?:nd|rd|th)\s+season)\b"
            rf"|第\s*(?:{season}{cn_alt})\s*[季期部])",
            re.IGNORECASE,
        )

        def _rank(item: WorkCandidate) -> tuple[int, int]:
            fields = [item.title, item.native, item.romaji, item.english, *item.aliases]
            blob = " ".join(fields)
            season_score = 0 if season_re.search(blob) else 1
            return (season_score, _exact_boost(item))

        merged.sort(key=_rank)
    else:
        merged.sort(key=_exact_boost)

    return [asdict(item) for item in merged[:limit]]


# ── Online subtitle providers ───────────────────────────────────────────────────────────


def _search_jimaku(
    *,
    api_key: str,
    anilist_id: int | None,
    queries: list[str],
    episode: int | None,
) -> tuple[list[OnlineSubtitle], str | None, str | None]:
    """Query Jimaku.cc for Japanese anime subtitles. Returns (items, entry_url, warning)."""
    headers = {"Authorization": api_key}
    entries: list[dict[str, Any]] = []
    warning: str | None = None

    if anilist_id is not None:
        url = f"https://jimaku.cc/api/entries/search?anilist_id={anilist_id}"
        try:
            found = _http_json(url, headers=headers)
            if isinstance(found, list):
                for entry in found:
                    if isinstance(entry, dict) and isinstance(entry.get("id"), int):
                        entries.append(entry)
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                return (
                    [],
                    None,
                    say(
                        "Jimaku API Key 无效或已过期，请检查后重新保存",
                        "Jimaku API key was rejected; check it and save again",
                    ),
                )
        except (urllib.error.URLError, TimeoutError, ValueError, OSError):
            warning = say("连接 Jimaku.cc 超时或失败", "Could not reach Jimaku.cc")

    if not entries:
        seen_ids: set[int] = set()
        for q in queries[:3]:
            encoded = urllib.parse.quote(q)
            url = f"https://jimaku.cc/api/entries/search?query={encoded}"
            try:
                found = _http_json(url, headers=headers)
                if isinstance(found, list):
                    for entry in found[:3]:
                        eid = entry.get("id")
                        if isinstance(eid, int) and eid not in seen_ids:
                            seen_ids.add(eid)
                            entries.append(entry)
                if entries:
                    break
            except urllib.error.HTTPError as exc:
                if exc.code in (401, 403):
                    return (
                        [],
                        None,
                        say(
                            "Jimaku API Key 无效或已过期，请检查后重新保存",
                            "Jimaku API key was rejected; check it and save again",
                        ),
                    )
            except (urllib.error.URLError, TimeoutError, ValueError, OSError):
                warning = say("连接 Jimaku.cc 超时或失败", "Could not reach Jimaku.cc")
                break

    if not entries:
        return [], None, warning

    entry = entries[0]
    entry_id = entry["id"]
    entry_url = f"https://jimaku.cc/entry/{entry_id}"
    files_url = f"https://jimaku.cc/api/entries/{entry_id}/files"
    if episode is not None:
        files_url += f"?episode={episode}"
    try:
        raw_files = _http_json(files_url, headers=headers)
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        return [], entry_url, say("读取 Jimaku 文件列表失败", "Could not list files from Jimaku.cc")

    files = (
        raw_files
        if isinstance(raw_files, list)
        else (raw_files.get("files", []) if isinstance(raw_files, dict) else [])
    )

    # If the episode filter returned nothing, fetch all files and match locally (catches zip packs
    # or non-standard episode numbering).
    if not files and episode is not None:
        try:
            raw_all = _http_json(f"https://jimaku.cc/api/entries/{entry_id}/files", headers=headers)
            all_files = (
                raw_all
                if isinstance(raw_all, list)
                else (raw_all.get("files", []) if isinstance(raw_all, dict) else [])
            )
            files = [
                f
                for f in all_files
                if episode_number(str(f.get("name") or f.get("filename") or "")) == episode
                or str(f.get("name") or f.get("filename") or "").lower().endswith(".zip")
            ][:20]
        except (urllib.error.URLError, TimeoutError, ValueError, OSError):
            pass

    items: list[OnlineSubtitle] = []
    for idx, f in enumerate(files):
        fname = str(f.get("name") or f.get("filename") or "")
        furl = str(f.get("url") or "")
        if not fname or not furl:
            continue
        suffix = Path(fname).suffix.lstrip(".").lower()
        if suffix not in ("ass", "ssa", "srt", "zip"):
            continue
        size = f.get("size")
        items.append(
            OnlineSubtitle(
                id=f"jimaku:{entry_id}:{idx}",
                source="jimaku",
                name=fname,
                url=furl,
                format=suffix,
                language="ja",
                size=int(size) if isinstance(size, int) else None,
                episode=episode_number(fname),
                note=str(entry.get("name") or ""),
            )
        )
    return items, entry_url, warning


def _search_assrt(
    *,
    token: str,
    queries: list[str],
    episode: int | None,
) -> tuple[list[OnlineSubtitle], str | None]:
    """Query ASSRT (伪射手) for Chinese subtitles."""
    hits: list[dict[str, Any]] = []
    seen_ids: set[int] = set()
    for q in queries[:2]:
        query_text = f"{q} {episode:02d}" if episode is not None else q
        params = urllib.parse.urlencode({"token": token, "q": query_text, "cnt": 8})
        try:
            data = _http_json(f"https://api.assrt.net/v1/sub/search?{params}")
        except (urllib.error.URLError, TimeoutError, ValueError, OSError):
            return [], say("连接伪射手（ASSRT）失败", "Could not reach ASSRT")
        if data.get("status") not in (0, None):
            return (
                [],
                say("伪射手 Token 无效或请求受限", "ASSRT token was rejected or rate-limited"),
            )
        subs = ((data.get("sub") or {}).get("subs")) or []
        for sub in subs:
            sid = sub.get("id")
            if isinstance(sid, int) and sid not in seen_ids:
                seen_ids.add(sid)
                hits.append(sub)
        if hits:
            break

    def _fetch_detail(sub: dict[str, Any]) -> tuple[int, dict[str, Any] | None]:
        sid = sub["id"]
        params = urllib.parse.urlencode({"token": token, "id": sid})
        try:
            detail = _http_json(f"https://api.assrt.net/v1/sub/detail?{params}")
        except (urllib.error.URLError, TimeoutError, ValueError, OSError):
            return sid, None
        return sid, detail if isinstance(detail, dict) else None

    top_hits = hits[:4]
    details: list[tuple[int, dict[str, Any] | None]] = []
    if top_hits:
        with ThreadPoolExecutor(max_workers=len(top_hits)) as pool:
            detail_futures = [_submit_in_context(pool, _fetch_detail, sub) for sub in top_hits]
            details = [fut.result() for fut in detail_futures]

    items: list[OnlineSubtitle] = []
    for sid, detail in details:
        if detail is None:
            continue
        detail_subs = ((detail.get("sub") or {}).get("subs")) or []
        if not detail_subs:
            continue
        info = detail_subs[0]
        filelist = info.get("filelist") or []
        if filelist:
            for idx, entry in enumerate(filelist):
                fname = str(entry.get("f") or "")
                furl = str(entry.get("url") or "")
                suffix = Path(fname).suffix.lstrip(".").lower()
                if not fname or not furl or suffix not in ("ass", "ssa", "srt"):
                    continue
                if episode is not None:
                    ep = episode_number(fname)
                    if ep is not None and ep != episode:
                        continue
                items.append(
                    OnlineSubtitle(
                        id=f"assrt:{sid}:{idx}",
                        source="assrt",
                        name=fname,
                        url=furl,
                        format=suffix,
                        language=_guess_language_from_name(fname) or "zh",
                        episode=episode_number(fname),
                        note=str(info.get("native_name") or info.get("videoname") or ""),
                    )
                )
        elif info.get("url"):
            fname = str(info.get("filename") or f"assrt-{sid}.zip")
            suffix = Path(fname).suffix.lstrip(".").lower()
            if suffix in ("ass", "ssa", "srt", "zip"):
                items.append(
                    OnlineSubtitle(
                        id=f"assrt:{sid}",
                        source="assrt",
                        name=fname,
                        url=str(info["url"]),
                        format=suffix,
                        language=_guess_language_from_name(fname) or "zh",
                        episode=episode_number(fname),
                        note=str(info.get("native_name") or info.get("videoname") or ""),
                    )
                )
    return items[:20], None


JIMAKU_ENTRY_RE = re.compile(
    r'<div class="entry"[^>]*data-extra="([^"]+)"[^>]*>.*?href="(/entry/\d+)"',
    re.S,
)
_JIMAKU_INDEX_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_JIMAKU_INDEX_LOCK = threading.Lock()
_JIMAKU_INDEX_TTL = 1800.0


def _load_jimaku_public_index(kind: str = "anime") -> list[dict[str, Any]]:
    """Fetch and cache the public Jimaku entry index (`/` for anime, `/dramas` for live-action)
    so we can link directly to `/entry/{id}` without requiring an API key."""
    page = "dramas" if kind == "live" else "anime"
    now = time.monotonic()
    with _JIMAKU_INDEX_LOCK:
        cached = _JIMAKU_INDEX_CACHE.get(page)
        if cached and now - cached[0] < _JIMAKU_INDEX_TTL:
            return cached[1]
    url = "https://jimaku.cc/dramas" if page == "dramas" else "https://jimaku.cc/"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            body = resp.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, TimeoutError, OSError):
        return []
    entries: list[dict[str, Any]] = []
    for match in JIMAKU_ENTRY_RE.finditer(body):
        try:
            extra = json.loads(html.unescape(match.group(1)))
        except ValueError:
            continue
        if isinstance(extra, dict):
            extra["href"] = match.group(2)
            entries.append(extra)
    if entries:
        with _JIMAKU_INDEX_LOCK:
            _JIMAKU_INDEX_CACHE[page] = (now, entries)
    return entries


def _resolve_jimaku_entry_url(
    *,
    anilist_id: int | None,
    queries: list[str],
    kind: str = "anime",
) -> str | None:
    """Resolve the direct `https://jimaku.cc/entry/{id}` page from the public Jimaku index.
    Jimaku's homepage search is client-side only and ignores URL query parameters."""
    entries = _load_jimaku_public_index(kind)
    if not entries:
        return None
    if anilist_id is not None:
        for entry in entries:
            if entry.get("anilist_id") == anilist_id and entry.get("href"):
                return f"https://jimaku.cc{entry['href']}"
    norm_queries = [_norm_title(q) for q in queries if _norm_title(q)]
    if not norm_queries:
        return None
    # Exact normalized title match first, then substring match.
    for entry in entries:
        names = [
            _norm_title(str(entry.get(k) or "")) for k in ("japanese_name", "name", "english_name")
        ]
        if any(q in names for q in norm_queries):
            return f"https://jimaku.cc{entry['href']}"
    for entry in entries:
        names = [
            _norm_title(str(entry.get(k) or "")) for k in ("japanese_name", "name", "english_name")
        ]
        if any(q and n and (q in n or n in q) for q in norm_queries for n in names):
            return f"https://jimaku.cc{entry['href']}"
    return None


KITSUNEKKO_DIR_RE = re.compile(
    r'href="(/dirlist\.php\?dir=subtitles%2Fjapanese%2F[^"]+)"[^>]*>(?:<strong>)?([^<]+)',
    re.I,
)
KITSUNEKKO_FILE_RE = re.compile(
    r'href="(subtitles/japanese/[^"]+)"[^>]*>(?:<strong>)?([^<]+)',
    re.I,
)
_KITSUNEKKO_INDEX_CACHE: tuple[float, list[tuple[str, str]]] | None = None
_KITSUNEKKO_INDEX_LOCK = threading.Lock()
_KITSUNEKKO_INDEX_TTL = 1800.0


def _load_kitsunekko_index() -> list[tuple[str, str]]:
    """Fetch and cache the public Kitsunekko Japanese anime directory list (no API key needed)."""
    global _KITSUNEKKO_INDEX_CACHE
    now = time.monotonic()
    with _KITSUNEKKO_INDEX_LOCK:
        if _KITSUNEKKO_INDEX_CACHE and now - _KITSUNEKKO_INDEX_CACHE[0] < _KITSUNEKKO_INDEX_TTL:
            return _KITSUNEKKO_INDEX_CACHE[1]
    url = "https://kitsunekko.net/dirlist.php?dir=subtitles%2Fjapanese%2F"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            body = resp.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, TimeoutError, OSError):
        return []
    entries = [
        (html.unescape(name).strip(), html.unescape(href))
        for href, name in KITSUNEKKO_DIR_RE.findall(body)
    ]
    if entries:
        with _KITSUNEKKO_INDEX_LOCK:
            _KITSUNEKKO_INDEX_CACHE = (now, entries)
    return entries


def _resolve_kitsunekko_dir(queries: list[str]) -> tuple[str, str] | None:
    """Match a show's Romaji/English/Japanese title to a Kitsunekko directory `(name, full_url)`."""
    entries = _load_kitsunekko_index()
    if not entries:
        return None
    norm_queries = [_norm_title(q) for q in queries if _norm_title(q)]
    if not norm_queries:
        return None
    target_season: int | None = None
    for q in queries:
        target_season = _extract_season(q)
        if target_season is not None:
            break

    def _season_matches(dir_name: str) -> bool:
        if target_season is None or target_season < 2:
            return True
        return _extract_season(dir_name) == target_season

    if target_season is not None and target_season >= 2:
        season_candidates: list[tuple[int, str, str]] = []
        for name, href in entries:
            if not _season_matches(name):
                continue
            norm_name = _norm_title(name)
            for q in norm_queries:
                if len(q) >= 4 and (q in norm_name or norm_name in q):
                    season_candidates.append(
                        (abs(len(norm_name) - len(q)), name, f"https://kitsunekko.net{href}")
                    )
        if season_candidates:
            season_candidates.sort(key=lambda item: item[0])
            return season_candidates[0][1], season_candidates[0][2]

    for name, href in entries:
        norm_name = _norm_title(name)
        if norm_name and norm_name in norm_queries:
            return name, f"https://kitsunekko.net{href}"
    best: tuple[int, str, str] | None = None
    for name, href in entries:
        norm_name = _norm_title(name)
        if not norm_name:
            continue
        for q in norm_queries:
            if len(q) >= 4 and (q in norm_name or norm_name in q):
                diff = abs(len(norm_name) - len(q))
                if best is None or diff < best[0]:
                    best = (diff, name, f"https://kitsunekko.net{href}")
    return (best[1], best[2]) if best else None


def _search_kitsunekko(
    *,
    queries: list[str],
    episode: int | None,
) -> tuple[list[OnlineSubtitle], str | None]:
    """List downloadable Japanese anime subtitles from Kitsunekko (no API key required)."""
    resolved = _resolve_kitsunekko_dir(queries)
    if not resolved:
        return [], None
    dir_name, dir_url = resolved
    req = urllib.request.Request(dir_url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            body = resp.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, TimeoutError, OSError):
        return [], dir_url

    raw_files: list[tuple[str, str]] = []
    for href, raw_name in KITSUNEKKO_FILE_RE.findall(body):
        fname = html.unescape(raw_name).strip()
        suffix = Path(fname).suffix.lstrip(".").lower()
        if not fname or suffix not in ("ass", "ssa", "srt", "zip"):
            continue
        raw_files.append((fname, href))

    if episode is not None:
        matched = [
            (fname, href)
            for fname, href in raw_files
            if episode_number(fname) == episode or fname.lower().endswith(".zip")
        ]
        if matched:
            raw_files = matched

    limit = 40 if episode is not None else 80
    items: list[OnlineSubtitle] = []
    for idx, (fname, href) in enumerate(raw_files[:limit]):
        suffix = Path(fname).suffix.lstrip(".").lower()
        clean_href = urllib.parse.unquote(html.unescape(href)).lstrip("/")
        encoded_path = urllib.parse.quote(clean_href, safe="/")
        items.append(
            OnlineSubtitle(
                id=f"kitsunekko:{idx}:{fname}",
                source="kitsunekko",
                name=fname,
                url=f"https://kitsunekko.net/{encoded_path}",
                format=suffix,
                language="ja",
                episode=episode_number(fname),
                note=dir_name,
            )
        )
    return items, dir_url


def build_external_links(
    *,
    work: dict[str, Any] | None,
    queries: list[str],
    episode: int | None,
    jimaku_entry_url: str | None = None,
    kitsunekko_dir_url: str | None = None,
) -> list[dict[str, str]]:
    """Ready-to-open browser links pre-filled with the best title and episode for each site."""
    cn_title = ""
    ja_title = ""
    romaji_title = ""
    if work:
        title = str(work.get("title") or "")
        native = str(work.get("native") or "")
        romaji = str(work.get("romaji") or "")
        english = str(work.get("english") or "")
        if CJK_RE.search(title) and not KANA_RE.search(title):
            cn_title = title
        ja_title = native or title
        romaji_title = romaji or english or title
    fallback = queries[0] if queries else ""
    cn_q = cn_title or fallback or ja_title
    ja_q = ja_title or romaji_title or fallback
    en_q = romaji_title or ja_title or fallback
    ep_text = f" {episode:02d}" if episode is not None else ""

    links: list[dict[str, str]] = []
    if jimaku_entry_url:
        links.append({"site": "Jimaku.cc", "language": "ja", "url": jimaku_entry_url})
    elif ja_q:
        links.append({"site": "Jimaku.cc", "language": "ja", "url": "https://jimaku.cc/"})
    if kitsunekko_dir_url:
        links.append({"site": "Kitsunekko", "language": "ja", "url": kitsunekko_dir_url})
    elif ja_q:
        links.append(
            {
                "site": "Kitsunekko",
                "language": "ja",
                "url": "https://kitsunekko.net/dirlist.php?dir=subtitles%2Fjapanese%2F",
            }
        )
    if cn_q:
        links.append(
            {
                "site": say("A4K 字幕网", "A4K"),
                "language": "zh",
                "url": f"https://www.a4k.net/search?term={urllib.parse.quote(cn_q)}",
            }
        )
        links.append(
            {
                "site": "SubHD",
                "language": "zh",
                "url": f"https://subhd.tv/search/{urllib.parse.quote(cn_q)}",
            }
        )
        links.append(
            {
                "site": say("字幕库 (Zimuku)", "Zimuku"),
                "language": "zh",
                "url": f"https://zimuku.org/search?q={urllib.parse.quote(cn_q)}",
            }
        )
        links.append(
            {
                "site": say("伪射手 (ASSRT)", "ASSRT"),
                "language": "zh",
                "url": f"https://assrt.net/sub/?searchword={urllib.parse.quote(cn_q + ep_text)}",
            }
        )
    if en_q:
        links.append(
            {
                "site": "OpenSubtitles",
                "language": "multi",
                "url": f"https://www.opensubtitles.com/en/search-all/q-{urllib.parse.quote(en_q)}",
            }
        )
        links.append(
            {
                "site": "AnimeTosho",
                "language": "en",
                "url": f"https://animetosho.org/search?q={urllib.parse.quote(en_q + ep_text)}",
            }
        )
    return links


def search_online_subtitles(
    *,
    work: dict[str, Any] | None,
    queries: list[str],
    episode: int | None,
    role: str = "main",
) -> dict[str, Any]:
    """Search configured online subtitle sources and always include pre-filled site links."""
    keys = read_keys()
    clean_queries: list[str] = []
    if work:
        for field_name in ("native", "romaji", "english", "title"):
            val = str(work.get(field_name) or "").strip()
            if val and val.lower() not in {q.lower() for q in clean_queries}:
                clean_queries.append(val)
    for raw in queries:
        for piece in split_or_queries(raw):
            if piece.lower() not in {q.lower() for q in clean_queries}:
                clean_queries.append(piece)

    items: list[OnlineSubtitle] = []
    warnings: list[str] = []
    jimaku_entry_url: str | None = None
    kitsunekko_dir_url: str | None = None

    anilist_id = work.get("anilist_id") if isinstance(work, dict) else None
    if not isinstance(anilist_id, int):
        anilist_id = None
    kind = str(work.get("kind") or "anime") if isinstance(work, dict) else "anime"

    def _run_jimaku() -> tuple[list[OnlineSubtitle], str | None, str | None]:
        found_items: list[OnlineSubtitle] = []
        entry_url: str | None = None
        warn: str | None = None
        if keys.get("jimaku") and (anilist_id is not None or clean_queries):
            found_items, entry_url, warn = _search_jimaku(
                api_key=keys["jimaku"],
                anilist_id=anilist_id,
                queries=clean_queries,
                episode=episode,
            )
        if not entry_url and (anilist_id is not None or clean_queries):
            entry_url = _resolve_jimaku_entry_url(
                anilist_id=anilist_id,
                queries=clean_queries,
                kind=kind,
            )
        return found_items, entry_url, warn

    def _run_kitsunekko() -> tuple[list[OnlineSubtitle], str | None]:
        if clean_queries and role == "main":
            return _search_kitsunekko(queries=clean_queries, episode=episode)
        return [], None

    def _run_assrt() -> tuple[list[OnlineSubtitle], str | None]:
        if keys.get("assrt") and clean_queries:
            assrt_queries = sorted(
                clean_queries,
                key=lambda q: 0 if (CJK_RE.search(q) and not KANA_RE.search(q)) else 1,
            )
            return _search_assrt(token=keys["assrt"], queries=assrt_queries, episode=episode)
        return [], None

    with ThreadPoolExecutor(max_workers=3) as pool:
        jimaku_fut = _submit_in_context(pool, _run_jimaku)
        kit_fut = _submit_in_context(pool, _run_kitsunekko)
        assrt_fut = _submit_in_context(pool, _run_assrt)

        jimaku_items, jimaku_entry_url, jimaku_warn = jimaku_fut.result()
        kit_items, kitsunekko_dir_url = kit_fut.result()
        assrt_items, assrt_warn = assrt_fut.result()

    items.extend(jimaku_items)
    if jimaku_warn:
        warnings.append(jimaku_warn)

    seen_names = {i.name.lower() for i in items}
    for kit_item in kit_items:
        if kit_item.name.lower() not in seen_names:
            seen_names.add(kit_item.name.lower())
            items.append(kit_item)

    items.extend(assrt_items)
    if assrt_warn:
        warnings.append(assrt_warn)

    # Sort items so the requested role's language comes first.
    if role == "display":
        items.sort(key=lambda i: (0 if "zh" in i.language else 1, i.name.lower()))
    else:
        items.sort(key=lambda i: (0 if "ja" in i.language else 1, i.name.lower()))

    return {
        "items": [asdict(item) for item in items],
        "links": build_external_links(
            work=work,
            queries=clean_queries,
            episode=episode,
            jimaku_entry_url=jimaku_entry_url,
            kitsunekko_dir_url=kitsunekko_dir_url,
        ),
        "warnings": warnings,
        "keys": key_status(),
    }


# ── Safe download & archive unpacking ───────────────────────────────────────────────────


_DEFAULT_URLOPEN = urllib.request.urlopen


def _is_jimaku_host(host: str) -> bool:
    return host == "jimaku.cc" or host.endswith(".jimaku.cc")


def _is_safe_redirect_url(url: str) -> bool:
    """Allow HTTPS redirects to public hosts (e.g. provider CDNs) while blocking non-HTTPS schemes
    and loopback/private/link-local addresses."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https":
        return False
    host = (parsed.hostname or "").lower()
    if not host or host == "localhost" or host.endswith(".local"):
        return False
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return True
    return not (addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_reserved)


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        if not _is_safe_redirect_url(newurl):
            raise urllib.error.URLError("redirect target is not allowed")
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is None:
            return None
        new_host = (urllib.parse.urlparse(newurl).hostname or "").lower()
        if not _is_jimaku_host(new_host):
            new_req.remove_header("Authorization")
            new_req.unredirected_hdrs.pop("Authorization", None)
        return new_req


def _is_allowed_download_url(url: str) -> bool:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https":
        return False
    host = (parsed.hostname or "").lower()
    return any(
        host == suffix or host.endswith(f".{suffix}") for suffix in ALLOWED_DOWNLOAD_SUFFIXES
    )


def _safe_filename(name: str, fallback: str = "subtitle.srt") -> str:
    base = Path(name).name
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", base).strip(" .")
    return cleaned or fallback


def _is_ignored_zip_member(filename: str) -> bool:
    parts = [p for p in filename.replace("\\", "/").split("/") if p]
    if not parts:
        return True
    if any(p == "__MACOSX" for p in parts[:-1]):
        return True
    return parts[-1].startswith("._")


def _pick_from_zip(raw: bytes, episode: int | None) -> tuple[str, bytes]:
    import io

    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            candidates = [
                info
                for info in archive.infolist()
                if not info.is_dir()
                and not _is_ignored_zip_member(info.filename)
                and Path(info.filename).suffix.lower() in SUBTITLE_SUFFIXES
            ]
            if not candidates:
                raise ValueError(
                    say(
                        "压缩包里没有 ASS 或 SRT 字幕文件",
                        "The downloaded archive contains no ASS or SRT subtitle files",
                    )
                )
            chosen = candidates[0]
            if episode is not None:
                for info in candidates:
                    if episode_number(Path(info.filename).name) == episode:
                        chosen = info
                        break
            if chosen.file_size > MAX_DOWNLOAD_BYTES:
                raise ValueError(
                    say("字幕文件过大，已取消解压", "The extracted subtitle file is too large")
                )
            with archive.open(chosen) as member:
                data = member.read(MAX_DOWNLOAD_BYTES + 1)
            if len(data) > MAX_DOWNLOAD_BYTES:
                raise ValueError(
                    say("字幕文件过大，已取消解压", "The extracted subtitle file is too large")
                )
            return _safe_filename(chosen.filename), data
    except (zipfile.BadZipFile, zlib.error, EOFError, OSError) as exc:
        raise ValueError(
            say("下载的压缩包已损坏，无法解压", "The downloaded archive is corrupted")
        ) from exc


def _decompress_gzip(raw: bytes) -> bytes:
    import io

    try:
        with gzip.GzipFile(fileobj=io.BytesIO(raw)) as gz:
            data = gz.read(MAX_DOWNLOAD_BYTES + 1)
    except (gzip.BadGzipFile, zlib.error, EOFError, OSError) as exc:
        raise ValueError(
            say("下载的压缩字幕已损坏，无法解压", "The downloaded gzip subtitle is corrupted")
        ) from exc
    if len(data) > MAX_DOWNLOAD_BYTES:
        raise ValueError(
            say("字幕文件过大，已取消解压", "The extracted subtitle file is too large")
        )
    return data


def _unique_dest_path(dest_dir: Path, filename: str, data: bytes) -> Path:
    """Return a target path in `dest_dir`, reusing an identical existing file or adding a numeric
    suffix when a different file already has that name."""
    candidate = dest_dir / filename
    if not candidate.exists():
        return candidate
    try:
        if candidate.is_file() and candidate.read_bytes() == data:
            return candidate
    except OSError:
        pass
    stem = candidate.stem
    suffix = candidate.suffix
    for idx in range(2, 1000):
        alt = dest_dir / f"{stem}-{idx}{suffix}"
        if not alt.exists():
            return alt
        try:
            if alt.is_file() and alt.read_bytes() == data:
                return alt
        except OSError:
            pass
    return dest_dir / f"{stem}-{int(time.time())}{suffix}"


def _extract_all_from_zip(raw: bytes) -> list[tuple[str, bytes]]:
    import io

    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            candidates = [
                info
                for info in archive.infolist()
                if not info.is_dir()
                and not _is_ignored_zip_member(info.filename)
                and Path(info.filename).suffix.lower() in SUBTITLE_SUFFIXES
            ]
            if not candidates:
                raise ValueError(
                    say(
                        "压缩包里没有 ASS 或 SRT 字幕文件",
                        "The downloaded archive contains no ASS or SRT subtitle files",
                    )
                )
            extracted: list[tuple[str, bytes]] = []
            total = 0
            for info in candidates:
                if info.file_size > MAX_DOWNLOAD_BYTES:
                    raise ValueError(
                        say("字幕文件过大，已取消解压", "The extracted subtitle file is too large")
                    )
                with archive.open(info) as member:
                    data = member.read(MAX_DOWNLOAD_BYTES + 1)
                if len(data) > MAX_DOWNLOAD_BYTES:
                    raise ValueError(
                        say("字幕文件过大，已取消解压", "The extracted subtitle file is too large")
                    )
                total += len(data)
                if total > MAX_BATCH_EXTRACT_BYTES:
                    raise ValueError(
                        say(
                            "压缩包解压后体积过大，已取消",
                            "The extracted subtitles are too large in total",
                        )
                    )
                extracted.append((_safe_filename(info.filename), data))
            return extracted
    except (zipfile.BadZipFile, zlib.error, EOFError, OSError) as exc:
        raise ValueError(
            say("下载的压缩包已损坏，无法解压", "The downloaded archive is corrupted")
        ) from exc


def _unique_dest_dir(dest_dir: Path, folder_name: str) -> Path:
    """Return a clean subfolder inside `dest_dir`, adding a numeric suffix when a non-empty folder
    already exists so separate batch downloads never mix files."""
    candidate = dest_dir / folder_name
    if not candidate.exists():
        return candidate
    try:
        if candidate.is_dir() and not any(candidate.iterdir()):
            return candidate
    except OSError:
        pass
    for idx in range(2, 1000):
        alt = dest_dir / f"{folder_name}-{idx}"
        if not alt.exists():
            return alt
    return dest_dir / f"{folder_name}-{int(time.time())}"


def _download_raw_bytes(url: str) -> bytes:
    if not _is_allowed_download_url(url):
        raise ValueError(
            say(
                "不支持从这个网址下载字幕",
                "Downloading subtitles from this address is not allowed",
            )
        )
    headers = {"User-Agent": USER_AGENT}
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    if _is_jimaku_host(host):
        jimaku_key = read_keys().get("jimaku")
        if jimaku_key:
            headers["Authorization"] = jimaku_key
    req = urllib.request.Request(url, headers=headers)
    try:
        if urllib.request.urlopen is _DEFAULT_URLOPEN:
            opener = urllib.request.build_opener(_SafeRedirectHandler)
            with opener.open(req, timeout=20) as resp:
                raw = resp.read(MAX_DOWNLOAD_BYTES + 1)
        else:
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw = resp.read(MAX_DOWNLOAD_BYTES + 1)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ValueError(
            say(f"下载字幕失败：{exc}", f"Could not download the subtitle: {exc}")
        ) from exc
    if len(raw) > MAX_DOWNLOAD_BYTES:
        raise ValueError(say("字幕文件过大，已取消下载", "The subtitle file is too large"))
    return raw


def download_subtitle(
    *,
    url: str,
    name: str,
    dest_dir: Path,
    episode: int | None = None,
) -> Path:
    """Download a subtitle file from a supported provider into `dest_dir`. If the downloaded
    file is a `.zip` or `.gz` archive, unpack the matching episode's subtitle file."""
    raw = _download_raw_bytes(url)

    filename = _safe_filename(name)
    suffix = Path(filename).suffix.lower()
    if suffix == ".zip" or raw[:4] == b"PK\x03\x04":
        filename, data = _pick_from_zip(raw, episode)
    elif suffix == ".gz" or raw[:2] == b"\x1f\x8b":
        data = _decompress_gzip(raw)
        filename = _safe_filename(Path(filename).stem, "subtitle.srt")
    else:
        data = raw

    if Path(filename).suffix.lower() not in SUBTITLE_SUFFIXES:
        filename = f"{Path(filename).stem}.srt"

    dest_dir.mkdir(parents=True, exist_ok=True)
    out = _unique_dest_path(dest_dir, filename, data)
    if not out.exists():
        out.write_bytes(data)
    return out


def download_subtitles_batch(
    *,
    items: list[dict[str, str]],
    dest_dir: Path,
    folder_name: str = "",
) -> dict[str, Any]:
    """Download one or more online subtitle files (or unpack all subtitles from zip archives)
    into a dedicated subfolder under `dest_dir` for batch import."""
    if not items:
        raise ValueError(say("没有可下载的字幕", "No subtitles to download"))
    raw_folder = folder_name.strip() or (
        Path(items[0]["name"]).stem if len(items) == 1 else "batch"
    )
    safe_folder = _safe_filename(raw_folder, "batch")
    target_dir = _unique_dest_dir(dest_dir, safe_folder)
    target_dir.mkdir(parents=True, exist_ok=True)

    def _fetch(item: dict[str, str]) -> tuple[str, bytes | None, ValueError | None]:
        try:
            return item["name"], _download_raw_bytes(item["url"]), None
        except ValueError as exc:
            return item["name"], None, exc

    fetched: list[tuple[str, bytes | None, ValueError | None]] = []
    if len(items) == 1:
        fetched.append(_fetch(items[0]))
    else:
        with ThreadPoolExecutor(max_workers=min(4, len(items))) as pool:
            futures = [_submit_in_context(pool, _fetch, item) for item in items]
            fetched = [fut.result() for fut in futures]

    saved = 0
    failed = 0
    first_error: ValueError | None = None
    for name, raw, err in fetched:
        if err is not None or raw is None:
            failed += 1
            if first_error is None and err is not None:
                first_error = err
            continue
        filename = _safe_filename(name)
        suffix = Path(filename).suffix.lower()
        try:
            if suffix == ".zip" or raw[:4] == b"PK\x03\x04":
                files = _extract_all_from_zip(raw)
            elif suffix == ".gz" or raw[:2] == b"\x1f\x8b":
                data = _decompress_gzip(raw)
                inner = _safe_filename(Path(filename).stem, "subtitle.srt")
                files = [(inner, data)]
            else:
                files = [(filename, raw)]
        except ValueError as exc:
            failed += 1
            if first_error is None:
                first_error = exc
            continue
        for fname, data in files:
            if Path(fname).suffix.lower() not in SUBTITLE_SUFFIXES:
                fname = f"{Path(fname).stem}.srt"
            out = _unique_dest_path(target_dir, fname, data)
            if not out.exists():
                out.write_bytes(data)
            saved += 1

    if saved == 0:
        shutil.rmtree(target_dir, ignore_errors=True)
        if first_error is not None:
            raise first_error
        raise ValueError(say("未能下载任何字幕文件", "Could not download any subtitle files"))
    return {"folder": str(target_dir), "files": saved, "failed": failed}
