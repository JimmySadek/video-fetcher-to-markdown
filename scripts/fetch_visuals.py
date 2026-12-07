#!/usr/bin/env python3
"""Extract and verify full-resolution video frames for visual inspection without Whisper.

Supports YouTube URLs/IDs, any yt-dlp-supported URL, and local video files.
Use alongside fetch_transcript.py when the user asks about charts, UI, slides,
code, demos, or other on-screen details so existing captions are kept without
running local Whisper retranscription.

Acquisition strategy for remote URLs:
    1. Direct seekable HTTPS video stream (preferring H.264 MP4 <= 1080p) with
       bounded ffmpeg input seek (fast, low bandwidth, no full download).
    2. Bounded section download via yt-dlp --download-sections with
       --force-keyframes-at-cuts and verified source-to-clip timing when direct
       HTTPS seeking is unavailable or fails.
    3. Honest degradation to ``transcript_only`` with a classified blocker and
       the smallest missing timestamp/clip recommendation.

Exit codes:
    0 - Visual evidence captured (visual_evidence_available or partial_visual_coverage)
    1 - Visual acquisition failed (transcript_only JSON manifest emitted) or invalid input
    2 - Missing required dependencies or invalid CLI options
    3 - Existing visual capture preserved (use --force to replace)
    4 - Remote site needs a login or blocked access (transcript_only JSON manifest emitted)
    130 - User cancelled
"""

from __future__ import annotations

import argparse
import errno
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from datetime import date
from pathlib import Path

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)
import fetch_media as media  # noqa: E402
import fetch_transcript as core  # noqa: E402

EXIT_SUCCESS = core.EXIT_SUCCESS
EXIT_ERROR = core.EXIT_ERROR
EXIT_MISSING_DEPS = core.EXIT_MISSING_DEPS
EXIT_DUPLICATE_SKIPPED = core.EXIT_DUPLICATE_SKIPPED
EXIT_ACCESS_BLOCKED = media.EXIT_ACCESS_BLOCKED

SCHEMA_VERSION = 1
DEFAULT_TIMEOUT = 20.0
DEFAULT_STEP_SECONDS = 10.0
DEFAULT_MAX_FRAMES = 12
DEFAULT_OVERVIEW_FRAMES = 8
HARD_MAX_FRAMES = 60
DEFAULT_MAX_HEIGHT = 1080
MIN_CLIP_BYTES = 1024
SECTION_PAD_SECONDS = 3.0
SECTION_MERGE_GAP_SECONDS = 12.0
SECTION_MAX_SPAN_SECONDS = 30.0

BLANK_BLACK_MEAN = 12.0
BLANK_BLACK_STDEV = 4.0
BLANK_SOLID_STDEV = 3.0
STALE_FRAME_MAD = 1.5
MAX_ACCEPTABLE_OFFSET_S = 2.0

UNKNOWN_DURATION_OVERVIEW_PROBES = [0.0, 5.0, 15.0, 30.0, 60.0, 120.0, 240.0, 480.0]

SHOWINFO_SIZE_PATTERN = re.compile(r"\bs:(\d+)x(\d+)\b")
HMS_WORDS_PATTERN = re.compile(
    r"^(?:(?P<h>\d+(?:\.\d+)?)h)?(?:(?P<m>\d+(?:\.\d+)?)m)?(?:(?P<s>\d+(?:\.\d+)?)s)?$",
    re.I,
)
NETWORK_ERROR_PATTERN = re.compile(
    r"timed? ?out|connection reset|name or service not known|temporary failure in name resolution"
    r"|HTTP Error 5\d\d|TLS|SSL|unable to download webpage|EOF occurred",
    re.I,
)


# ── Dependencies & Subprocess ──────────────────────────────────────────────
def run_command(
    command: list[str],
    timeout: float | None = None,
    binary: bool = False,
) -> subprocess.CompletedProcess:
    if binary:
        return subprocess.run(
            command,
            capture_output=True,
            timeout=timeout,
        )
    return subprocess.run(
        command,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def check_dependencies(need_ytdlp: bool) -> list[dict]:
    """Check dependencies for visual extraction. Whisper is never required."""
    missing = []
    for binary, install in (
        ("ffmpeg", "brew install ffmpeg  # or your system package manager"),
        ("ffprobe", "installed with ffmpeg"),
    ):
        if not shutil.which(binary):
            missing.append({"name": binary, "type": "system", "install": install})
    if need_ytdlp and not shutil.which("yt-dlp"):
        missing.append(
            {
                "name": "yt-dlp",
                "type": "system",
                "install": "brew install yt-dlp  # or: pipx install yt-dlp",
            }
        )
    return missing


# ── Timestamp & Window Parsing ─────────────────────────────────────────────
def parse_timestamp(raw: str) -> float:
    """Parse SS, MM:SS, HH:MM:SS, or 1h2m3s timestamp strings into seconds."""
    token = (raw or "").strip()
    if not token:
        raise ValueError("Empty timestamp.")
    if token.startswith("-"):
        raise ValueError(f"Negative timestamp is not allowed: '{raw}'")
    if ":" in token:
        parts = token.split(":")
        if len(parts) not in (2, 3):
            raise ValueError(f"Invalid timestamp '{raw}'. Use SS, MM:SS, or HH:MM:SS.")
        try:
            nums = [float(p) for p in parts]
        except ValueError as error:
            raise ValueError(f"Invalid timestamp '{raw}'.") from error
        if any(not math.isfinite(n) or n < 0 for n in nums):
            raise ValueError(f"Invalid timestamp '{raw}'.")
        if len(nums) == 2:
            if nums[1] >= 60:
                raise ValueError(f"Seconds must be < 60 in MM:SS timestamp '{raw}'.")
            return round(nums[0] * 60.0 + nums[1], 3)
        if nums[1] >= 60 or nums[2] >= 60:
            raise ValueError(f"Minutes and seconds must be < 60 in HH:MM:SS timestamp '{raw}'.")
        return round(nums[0] * 3600.0 + nums[1] * 60.0 + nums[2], 3)

    words = HMS_WORDS_PATTERN.fullmatch(token)
    if words and any(words.group(k) is not None for k in ("h", "m", "s")):
        h = float(words.group("h") or 0.0)
        m = float(words.group("m") or 0.0)
        s = float(words.group("s") or 0.0)
        total = h * 3600.0 + m * 60.0 + s
        if not math.isfinite(total) or total < 0:
            raise ValueError(f"Invalid timestamp '{raw}'.")
        return round(total, 3)

    try:
        value = float(token)
    except ValueError as error:
        raise ValueError(f"Invalid timestamp '{raw}'. Use SS, MM:SS, HH:MM:SS, or 29m21s.") from error
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"Invalid timestamp '{raw}'.")
    return round(value, 3)


def parse_window(raw: str) -> tuple[float, float]:
    """Parse a start-end window such as 20:00-21:25 or 10-25."""
    token = (raw or "").strip()
    if "-" not in token:
        raise ValueError(f"Invalid window '{raw}'. Use START-END (e.g. 20:00-21:25).")
    left, right = token.split("-", 1)
    start = parse_timestamp(left)
    end = parse_timestamp(right)
    if end < start:
        raise ValueError(f"Window end must be >= start: '{raw}'.")
    return start, end


def parse_at_list(values: list[str] | None) -> list[float]:
    targets = []
    for item in values or []:
        for part in item.split(","):
            part = part.strip()
            if part:
                targets.append(parse_timestamp(part))
    return targets


def parse_window_list(values: list[str] | None) -> list[tuple[float, float]]:
    windows = []
    for item in values or []:
        for part in item.split(","):
            part = part.strip()
            if part:
                windows.append(parse_window(part))
    return windows


def format_tc(seconds: float | None) -> str:
    if seconds is None:
        return "unknown"
    return core.format_timestamp(max(0.0, float(seconds)))


def format_filename_tc(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    h = total // 3600
    m = (total % 3600) // 60
    s = total % 60
    if h > 0:
        return f"{h:02d}h{m:02d}m{s:02d}s"
    return f"{m:02d}m{s:02d}s"


def _window_sample_count(start: float, end: float, step: float, budget: int) -> int:
    """Return raw sample count up to `budget + 1` without float-division overflow."""
    span = max(0.0, end - start)
    if span == 0.0:
        return 1
    # Guard against tiny positive steps (e.g. 1e-310) overflowing span / step
    if span > step * (budget + 2):
        return budget + 1
    steps = int(math.floor((span / step) + 1e-9))
    count = steps + 1
    last_t = start + steps * step
    if end - last_t > 0.5:
        count += 1
    return count


def _sample_windows_bounded(
    windows: list[tuple[float, float]],
    step: float,
    budget: int,
) -> tuple[list[float], bool, float]:
    """Select up to `budget` window sample positions in O(budget) time and memory."""
    if budget <= 0 or not windows:
        return [], bool(windows), step

    counts = [_window_sample_count(s, e, step, budget) for s, e in windows]
    total_raw = sum(counts)

    if total_raw <= budget:
        points = []
        for (start, end), count in zip(windows, counts):
            span = max(0.0, end - start)
            if span == 0.0:
                points.append(round(start, 3))
                continue
            steps = int(math.floor((span / step) + 1e-9))
            for i in range(steps + 1):
                points.append(round(min(end, start + i * step), 3))
            if end - (start + steps * step) > 0.5:
                points.append(round(end, 3))
        return points, False, round(step, 3)

    # Bounded allocation directly in O(budget) without materializing raw grid
    total_span = sum(max(0.0, e - s) for s, e in windows)
    effective_step = total_span / max(1, budget - 1) if total_span > 0 else step

    if budget == 1:
        return [round(windows[0][0], 3)], True, round(effective_step, 3)

    if len(windows) == 1:
        start, end = windows[0]
        points = [round(start + (i / (budget - 1)) * (end - start), 3) for i in range(budget)]
        return points, True, round(effective_step, 3)

    # Distribute budget across windows proportionally by span (minimum 1 if budget allows)
    selected_windows = windows[:budget]
    alloc = [1] * len(selected_windows)
    extra = budget - len(selected_windows)
    if extra > 0:
        spans = [max(0.0, e - s) for s, e in selected_windows]
        span_sum = sum(spans)
        if span_sum > 0:
            raw_shares = [(extra * sp) / span_sum for sp in spans]
            floors = [int(math.floor(x)) for x in raw_shares]
            alloc = [a + f for a, f in zip(alloc, floors)]
            rem = extra - sum(floors)
            order = sorted(range(len(raw_shares)), key=lambda i: raw_shares[i] - floors[i], reverse=True)
            for idx in order[:rem]:
                alloc[idx] += 1
        else:
            alloc[0] += extra

    points = []
    for (start, end), n in zip(selected_windows, alloc):
        if n <= 1 or end == start:
            points.append(round(start, 3))
        else:
            for i in range(n):
                points.append(round(start + (i / (n - 1)) * (end - start), 3))
    return points, True, round(effective_step, 3)


def build_targets(
    at_times: list[float],
    windows: list[tuple[float, float]],
    overview: bool,
    step: float,
    max_frames: int,
    max_frames_explicit: bool,
    duration: float,
) -> tuple[list[float], str, dict]:
    """Build ordered, deduplicated, bounded target timestamps for extraction."""
    explicit_overview = bool(overview)
    modes = []
    if at_times:
        modes.append("at")
    if windows:
        modes.append("window")
    if explicit_overview or not modes:
        overview = True
        modes.append("overview")
    mode_label = "+".join(modes)

    details: dict = {"capped": False, "effective_step_s": None, "omitted_modes": []}

    # Deduplicate --at targets first while preserving order
    combined: list[float] = []
    seen: set[float] = set()
    for t in at_times:
        r = round(max(0.0, float(t)), 2)
        if r not in seen:
            seen.add(r)
            combined.append(r)

    if len(combined) > max_frames:
        raise ValueError(
            f"Requested {len(combined)} unique --at timestamps, exceeding --max-frames {max_frames}. "
            f"Raise --max-frames (up to {HARD_MAX_FRAMES}) or narrow the list."
        )

    remaining = max(0, max_frames - len(combined))
    if windows:
        if remaining == 0:
            details["capped"] = True
            details["omitted_modes"].append("window")
        else:
            win_points, win_capped, eff_step = _sample_windows_bounded(windows, step, remaining)
            details["effective_step_s"] = eff_step
            if win_capped:
                details["capped"] = True
            for t in win_points:
                r = round(max(0.0, float(t)), 2)
                if r not in seen and len(combined) < max_frames:
                    seen.add(r)
                    combined.append(r)

    remaining = max(0, max_frames - len(combined))
    if overview:
        if remaining == 0:
            if explicit_overview:
                details["capped"] = True
                details["omitted_modes"].append("overview")
        else:
            overview_budget = remaining if max_frames_explicit else min(remaining, DEFAULT_OVERVIEW_FRAMES)
            ov_points: list[float] = []
            if duration > 0:
                if overview_budget == 1:
                    ov_points.append(round(duration * 0.5, 3))
                elif duration < 5.0:
                    span_start = 0.0
                    span_end = max(0.0, duration - 0.1)
                    for i in range(overview_budget):
                        frac = i / (overview_budget - 1)
                        ov_points.append(round(span_start + frac * (span_end - span_start), 3))
                else:
                    span_start = duration * 0.05
                    span_end = duration * 0.95
                    for i in range(overview_budget):
                        frac = i / (overview_budget - 1)
                        ov_points.append(round(span_start + frac * (span_end - span_start), 3))
            else:
                ov_points.extend(UNKNOWN_DURATION_OVERVIEW_PROBES[:overview_budget])
            for t in ov_points:
                r = round(max(0.0, float(t)), 2)
                if r not in seen and len(combined) < max_frames:
                    seen.add(r)
                    combined.append(r)

    return combined, mode_label, details


# ── Source Normalization & Duplicate Protection ────────────────────────────
def normalize_source(raw: str) -> dict:
    """Classify input as local file, YouTube ID/URL, or generic yt-dlp URL."""
    candidate = (raw or "").strip()
    if not candidate:
        raise ValueError("A video URL, YouTube ID, or local video file is required.")
    if media.is_url(candidate):
        yt_id = ""
        try:
            yt_id = core.extract_video_id(candidate)
        except ValueError:
            yt_id = ""
        return {
            "kind": "remote",
            "input": candidate,
            "safe_input": media.sanitize_url(candidate),
            "url": candidate,
            "youtube_id": yt_id,
            "path": None,
        }
    local = Path(candidate).expanduser()
    if local.is_file():
        resolved = local.resolve()
        return {
            "kind": "local",
            "input": candidate,
            "safe_input": str(resolved),
            "url": str(resolved),
            "youtube_id": "",
            "path": resolved,
        }
    if core.VIDEO_ID_PATTERN.fullmatch(candidate):
        canonical = f"https://www.youtube.com/watch?v={candidate}"
        return {
            "kind": "remote",
            "input": candidate,
            "safe_input": canonical,
            "url": canonical,
            "youtube_id": candidate,
            "path": None,
        }
    raise ValueError(
        f"'{media.sanitize_diagnostic(raw)}' is neither an http(s) URL, "
        "an 11-character YouTube ID, nor an existing local file."
    )


def _short_hash(value: str, length: int = 8) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:length]


def visual_key(meta: dict, local_path: Path | None = None) -> str:
    """Build a filesystem-safe, collision-resistant identity key for a visual bundle."""
    if local_path is not None:
        resolved = str(local_path.resolve())
        return f"local-{core.slugify(local_path.stem)}-{_short_hash(resolved, 16)}"
    platform = str(meta.get("platform") or "web")
    media_id = str(meta.get("media_id") or "")
    if platform.lower() == "youtube" and core.VIDEO_ID_PATTERN.fullmatch(media_id):
        # Preserve exact YouTube ID plus a 6-char hash so case-insensitive filesystems never collide
        return f"youtube-{media_id}-{_short_hash(media_id, 6)}"
    base = core.slugify(f"{platform}-{media_id}")
    if media_id and (any(c.isupper() for c in media_id) or core.slugify(media_id) != media_id):
        return f"{base}-{_short_hash(f'{platform}:{media_id}', 6)}"
    return base


def _manifest_matches_identity(
    manifest_path: Path,
    expected_media_id: str,
    expected_url: str,
    is_local: bool = False,
) -> bool:
    """Verify manifest identity on case-insensitive filesystems and distinct local paths."""
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return True
    if not isinstance(data, dict):
        return True
    src = data.get("source") or {}
    stored_id = str(src.get("media_id") or "")
    stored_url = str(src.get("url") or "")
    if is_local:
        if expected_url and stored_url:
            return stored_url == expected_url
        return False
    if expected_media_id and stored_id:
        return stored_id == expected_media_id
    if expected_url and stored_url:
        return stored_url == expected_url
    return True


def find_existing_visual_bundle(
    key: str,
    output_dir: Path,
    expected_media_id: str = "",
    expected_url: str = "",
    is_local: bool = False,
) -> Path | None:
    if not output_dir.exists():
        return None
    matches = sorted(output_dir.glob(f"*_[[]{key}[]]_visuals"))
    for folder in matches:
        manifest = folder / "manifest.json"
        if manifest.is_symlink():
            return manifest
        if manifest.exists() and _manifest_matches_identity(
            manifest, expected_media_id, expected_url, is_local=is_local
        ):
            return manifest
    return None


# ── Format Ranking & Blocker Classification ────────────────────────────────
def _is_direct_https_video_format(fmt: dict) -> bool:
    if not isinstance(fmt, dict):
        return False
    proto = str(fmt.get("protocol") or "").lower()
    url = str(fmt.get("url") or "")
    if proto not in ("https", "http"):
        return False
    if not media.is_url(url):
        return False
    url_path = url.split("?", 1)[0].lower()
    if url_path.endswith(".m3u8") or url_path.endswith(".mpd"):
        return False
    return media._format_has_video(fmt)


def select_direct_https_candidates(data: dict, max_height: int = DEFAULT_MAX_HEIGHT, limit: int = 3) -> list[dict]:
    """Rank direct seekable HTTPS video streams (<= max_height), preferring H.264 MP4."""
    raw_formats = list(data.get("formats") or [])
    if not raw_formats and _is_direct_https_video_format(data):
        raw_formats = [data]

    candidates = []
    for fmt in raw_formats:
        if not _is_direct_https_video_format(fmt):
            continue
        height = int(fmt.get("height") or 0)
        if height > max_height:
            continue
        candidates.append(fmt)

    if not candidates:
        above = [fmt for fmt in raw_formats if _is_direct_https_video_format(fmt)]
        if above:
            above.sort(key=lambda f: int(f.get("height") or 99999))
            candidates = above[:limit]

    def sort_key(fmt: dict) -> tuple:
        height = int(fmt.get("height") or 0)
        ext = str(fmt.get("ext") or "").lower()
        vcodec = str(fmt.get("vcodec") or "").lower()
        acodec = str(fmt.get("acodec") or "").lower()
        size = int(fmt.get("filesize") or fmt.get("filesize_approx") or 0)
        tbr = float(fmt.get("tbr") or 0.0)
        is_mp4 = 1 if ext == "mp4" else 0
        is_avc = 1 if (vcodec.startswith("avc1") or "h264" in vcodec) else 0
        is_video_only = 1 if acodec == "none" else 0
        return (height, is_mp4, is_avc, is_video_only, -(size or int(tbr * 1000) or 10**12))

    candidates.sort(key=sort_key, reverse=True)
    seen_ids = set()
    ordered = []
    for fmt in candidates:
        fid = str(fmt.get("format_id") or fmt.get("url") or "")
        if fid in seen_ids:
            continue
        seen_ids.add(fid)
        ordered.append(fmt)
        if len(ordered) >= limit:
            break
    return ordered


def section_format_selector(max_height: int) -> str:
    return (
        f"bv*[protocol=https][ext=mp4][vcodec^=avc1][height<={max_height}]/"
        f"b[protocol=https][ext=mp4][height<={max_height}]/"
        f"bv*[protocol=https][ext=mp4][height<={max_height}]/"
        f"bv*[ext=mp4][height<={max_height}]/b[ext=mp4][height<={max_height}]/"
        f"bv*[height<={max_height}]/b[height<={max_height}]/b"
    )


def classify_ytdlp_error(stderr: str) -> tuple[str, str, int]:
    """Return (category, short_summary, exit_code) using terminal ERROR lines."""
    full_text = stderr or ""
    error_text = media._ytdlp_error_lines(full_text)
    if media.FORMAT_ERROR_PATTERN.search(error_text):
        if media.EJS_WARNING_PATTERN.search(full_text):
            return (
                "ejs_or_js_runtime",
                "YouTube format extraction failed after a JS challenge-solver warning.",
                EXIT_ERROR,
            )
        return ("format_unavailable", "Requested video format is not available.", EXIT_ERROR)
    if media.ACCESS_PATTERN.search(error_text):
        return (
            "access_blocked",
            "Remote site refused anonymous access (login, bot check, or rate limit).",
            EXIT_ACCESS_BLOCKED,
        )
    if media.EJS_WARNING_PATTERN.search(error_text):
        return (
            "ejs_or_js_runtime",
            "YouTube extraction failed during JS challenge solving.",
            EXIT_ERROR,
        )
    if NETWORK_ERROR_PATTERN.search(error_text):
        return (
            "network_or_transport",
            "Network or remote transport error while contacting the video source.",
            EXIT_ERROR,
        )
    return ("acquisition_failed", "yt-dlp failed to inspect or fetch the video stream.", EXIT_ERROR)


def _format_ffmpeg_headers(headers: dict | None) -> str:
    if not isinstance(headers, dict):
        return ""
    lines = []
    for key, value in headers.items():
        if key and value is not None:
            k = str(key).replace("\r", "").replace("\n", "").strip()
            v = str(value).replace("\r", "").replace("\n", "").strip()
            if k:
                lines.append(f"{k}: {v}")
    return ("\r\n".join(lines) + "\r\n") if lines else ""


# ── Frame Extraction & Verification ────────────────────────────────────────
def parse_showinfo_details(stderr: str) -> dict:
    """Extract first decoded PTS (seconds) and frame WxH from ffmpeg showinfo output."""
    pts_list = media.parse_showinfo_pts(stderr)
    size_match = SHOWINFO_SIZE_PATTERN.search(stderr or "")
    width = int(size_match.group(1)) if size_match else None
    height = int(size_match.group(2)) if size_match else None
    return {
        "decoded_s": pts_list[0] if pts_list else None,
        "width": width,
        "height": height,
    }


def probe_image_dimensions(path: Path) -> tuple[int | None, int | None]:
    try:
        result = run_command(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height",
                "-of",
                "json",
                str(path),
            ],
            timeout=20.0,
        )
    except subprocess.TimeoutExpired:
        return None, None
    if result.returncode != 0:
        return None, None
    try:
        data = json.loads(result.stdout or "{}")
    except ValueError:
        return None, None
    if not isinstance(data, dict):
        return None, None
    streams = data.get("streams") or []
    if not streams or not isinstance(streams[0], dict):
        return None, None
    try:
        return int(streams[0].get("width") or 0) or None, int(streams[0].get("height") or 0) or None
    except (ValueError, TypeError):
        return None, None


def probe_clip_info(path: Path, timeout: float = 30.0) -> dict:
    """Probe media container streams and timing, distinguishing probe failure from audio-only."""
    try:
        result = run_command(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration,start_time:stream=codec_type,start_time,width,height:stream_disposition=attached_pic",
                "-of",
                "json",
                str(path),
            ],
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "category": "timeout",
            "error": "ffprobe timed out while inspecting the media file.",
            "has_video": False,
            "has_audio": False,
            "duration": 0.0,
            "start_time": None,
            "width": None,
            "height": None,
        }
    if result.returncode != 0:
        return {
            "ok": False,
            "category": "probe_failed",
            "error": f"ffprobe could not read {path.name}: {media._tail(result.stderr, 3)}",
            "has_video": False,
            "has_audio": False,
            "duration": 0.0,
            "start_time": None,
            "width": None,
            "height": None,
        }
    try:
        data = json.loads(result.stdout or "{}")
    except ValueError:
        return {
            "ok": False,
            "category": "probe_failed",
            "error": f"ffprobe returned unreadable JSON for {path.name}.",
            "has_video": False,
            "has_audio": False,
            "duration": 0.0,
            "start_time": None,
            "width": None,
            "height": None,
        }
    if not isinstance(data, dict):
        return {
            "ok": False,
            "category": "probe_failed",
            "error": f"ffprobe returned unexpected JSON structure for {path.name}.",
            "has_video": False,
            "has_audio": False,
            "duration": 0.0,
            "start_time": None,
            "width": None,
            "height": None,
        }
    streams = data.get("streams") or []
    video_streams = [
        s
        for s in streams
        if isinstance(s, dict)
        and s.get("codec_type") == "video"
        and not (s.get("disposition") or {}).get("attached_pic")
    ]
    audio_streams = [s for s in streams if isinstance(s, dict) and s.get("codec_type") == "audio"]
    fmt = data.get("format") or {}
    try:
        duration = float(fmt.get("duration") or 0.0)
    except (TypeError, ValueError):
        duration = 0.0
    raw_start = (video_streams[0].get("start_time") if video_streams else None)
    if raw_start is None:
        raw_start = fmt.get("start_time")
    start_time: float | None = None
    if raw_start is not None and str(raw_start).strip() != "":
        try:
            parsed_start = float(raw_start)
            if math.isfinite(parsed_start):
                start_time = parsed_start
        except (TypeError, ValueError):
            start_time = None
    width = int(video_streams[0].get("width") or 0) if video_streams else 0
    height = int(video_streams[0].get("height") or 0) if video_streams else 0
    return {
        "ok": True,
        "category": None,
        "error": "",
        "has_video": bool(video_streams),
        "has_audio": bool(audio_streams),
        "duration": duration,
        "start_time": start_time,
        "width": width or None,
        "height": height or None,
    }


def extract_gray_signature(image_path: Path, timeout: float = 15.0) -> tuple[bool, bytes | None]:
    """Read a 16x16 raw grayscale signature (256 bytes) via ffmpeg for blank/stale checks."""
    try:
        result = run_command(
            [
                "ffmpeg",
                "-hide_banner",
                "-v",
                "error",
                "-i",
                str(image_path),
                "-vf",
                "scale=16:16,format=gray",
                "-f",
                "rawvideo",
                "-",
            ],
            timeout=timeout,
            binary=True,
        )
    except subprocess.TimeoutExpired:
        return False, None
    if result.returncode != 0 or len(result.stdout) != 256:
        return False, None
    return True, result.stdout


def analyze_signature(sig: bytes | None, prev_sig: bytes | None) -> dict:
    """Compute luma mean, luma stdev, blank flags, and perceptual MAD vs previous frame."""
    if not sig or len(sig) != 256:
        return {
            "luma_mean": None,
            "luma_stdev": None,
            "diff_from_prev_mad": None,
            "blank_flag": None,
            "is_stale": False,
        }
    mean = sum(sig) / 256.0
    variance = sum((px - mean) ** 2 for px in sig) / 256.0
    stdev = math.sqrt(variance)

    blank_flag = None
    if mean <= BLANK_BLACK_MEAN and stdev <= BLANK_BLACK_STDEV:
        blank_flag = "blank_black"
    elif stdev <= BLANK_SOLID_STDEV:
        blank_flag = "blank_solid"

    diff_mad = None
    is_stale = False
    if prev_sig is not None and len(prev_sig) == 256 and blank_flag is None:
        diff_mad = sum(abs(a - b) for a, b in zip(prev_sig, sig)) / 256.0
        if diff_mad <= STALE_FRAME_MAD:
            is_stale = True

    return {
        "luma_mean": round(mean, 2),
        "luma_stdev": round(stdev, 2),
        "diff_from_prev_mad": round(diff_mad, 3) if diff_mad is not None else None,
        "blank_flag": blank_flag,
        "is_stale": is_stale,
    }


def _scale_filter(max_height: int) -> str:
    max_width = int(round(max_height * 16 / 9))
    return (
        f"scale='min(iw,{max_width})':'min(ih,{max_height})':force_original_aspect_ratio=decrease,"
        "scale=trunc(iw/2)*2:trunc(ih/2)*2,showinfo"
    )


def extract_single_frame(
    media_input: str,
    seek_s: float,
    destination: Path,
    max_height: int,
    timeout: float,
    remote: bool = False,
    headers: dict | None = None,
    start_at_zero: bool = True,
) -> dict:
    """Decode one verified frame near seek_s using ffmpeg input seek + -copyts."""
    command = ["ffmpeg", "-hide_banner", "-v", "info", "-y"]
    if remote:
        command += ["-rw_timeout", str(int(max(timeout, 5.0) * 1_000_000))]
        hdr_blob = _format_ffmpeg_headers(headers)
        if hdr_blob:
            command += ["-headers", hdr_blob]
    command += ["-ss", f"{max(0.0, seek_s):.3f}", "-copyts"]
    if start_at_zero:
        command.append("-start_at_zero")
    command += [
        "-i",
        media_input,
        "-an",
        "-sn",
        "-dn",
        "-vf",
        _scale_filter(max_height),
        "-frames:v",
        "1",
        "-update",
        "1",
        "-q:v",
        "2",
        str(destination),
    ]
    try:
        result = run_command(command, timeout=max(timeout * 2.0, 30.0))
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "ffmpeg timed out while seeking frame", "category": "timeout"}
    if result.returncode != 0 or not destination.exists() or destination.stat().st_size == 0:
        detail = media._tail(result.stderr, lines=3)
        return {"ok": False, "error": f"ffmpeg produced no frame: {detail}", "category": "empty_decode"}
    info = parse_showinfo_details(result.stderr)
    width, height = info["width"], info["height"]
    if width is None or height is None:
        width, height = probe_image_dimensions(destination)
    return {
        "ok": True,
        "decoded_s": info["decoded_s"],
        "width": width,
        "height": height,
        "size_bytes": destination.stat().st_size,
    }


def _evaluate_single_record_quality(rec: dict, prev_sig: bytes | None = None) -> dict:
    """Run evidentiary check (decode, PTS, offset, non-blank, non-stale) for retry gating."""
    if not rec.get("ok"):
        return {"usable_single": False, "sig_ok": False, "sig": None, "metrics": None}
    sig_ok, sig = extract_gray_signature(rec["tmp_path"])
    metrics = analyze_signature(sig, prev_sig)
    decoded_s = rec.get("decoded_s")
    req_s = float(rec["requested_s"])
    pts_ok = (
        decoded_s is not None
        and math.isfinite(decoded_s)
        and not rec.get("timing_unverified")
        and abs(decoded_s - req_s) <= MAX_ACCEPTABLE_OFFSET_S
    )
    usable_single = bool(sig_ok and metrics["blank_flag"] is None and not metrics["is_stale"] and pts_ok)
    return {"usable_single": usable_single, "sig_ok": sig_ok, "sig": sig, "metrics": metrics}


def _group_targets_into_sections(targets: list[float], duration: float) -> list[dict]:
    """Cluster nearby timestamps into bounded sections (<= 30s each)."""
    if not targets:
        return []
    ordered = sorted(targets)
    groups = []
    cur = [ordered[0]]
    for t in ordered[1:]:
        if (t - cur[-1]) <= SECTION_MERGE_GAP_SECONDS and (t - cur[0] + 2 * SECTION_PAD_SECONDS) <= SECTION_MAX_SPAN_SECONDS:
            cur.append(t)
        else:
            groups.append(cur)
            cur = [t]
    groups.append(cur)

    sections = []
    for grp in groups:
        start = max(0.0, grp[0] - SECTION_PAD_SECONDS)
        end = grp[-1] + SECTION_PAD_SECONDS
        if duration > 0:
            end = min(duration, end)
            if end <= start:
                end = min(duration, start + 2.0)
        sections.append({"start": round(start, 2), "end": round(max(start + 1.0, end), 2), "targets": grp})
    return sections


def download_bounded_section(
    url: str,
    start_s: float,
    end_s: float,
    workdir: Path,
    max_height: int,
    timeout: float,
    cookies_from_browser: str | None = None,
) -> tuple[Path | None, dict]:
    """Download one bounded section with yt-dlp and verify it contains decodable video."""
    sec_dir = workdir / f"sec_{int(start_s)}_{int(end_s)}"
    sec_dir.mkdir(parents=True, exist_ok=True)
    section_spec = f"*{start_s:.2f}-{end_s:.2f}"
    command = media.ytdlp_base(timeout, cookies_from_browser) + [
        "-f",
        section_format_selector(max_height),
        "--download-sections",
        section_spec,
        "--force-keyframes-at-cuts",
        "-o",
        str(sec_dir / "clip.%(ext)s"),
        "--",
        url,
    ]
    try:
        result = run_command(command, timeout=max(timeout * 4.0, 120.0))
    except subprocess.TimeoutExpired:
        return None, {"category": "timeout", "error": f"Section download {section_spec} timed out.", "warnings": []}

    warnings = media.extract_ytdlp_warnings(result.stderr)
    if result.returncode != 0:
        cat, summary, _ = classify_ytdlp_error(result.stderr)
        return None, {
            "category": cat,
            "error": f"{summary} ({media._tail(result.stderr, 3)})",
            "warnings": warnings,
        }

    files = [p for p in sec_dir.glob("clip.*") if p.suffix not in (".part", ".json", ".ytdl")]
    if not files:
        return None, {"category": "empty_decode", "error": "Section download produced no media file.", "warnings": warnings}
    clip = max(files, key=lambda p: p.stat().st_size)
    size = clip.stat().st_size
    if size < MIN_CLIP_BYTES:
        return None, {
            "category": "empty_decode",
            "error": f"Section download produced an empty/unusable file ({size} bytes).",
            "warnings": warnings,
        }
    info = probe_clip_info(clip)
    if not info["ok"]:
        return None, {
            "category": info["category"] or "empty_decode",
            "error": info["error"],
            "warnings": warnings,
        }
    if not info["has_video"]:
        return None, {
            "category": "empty_decode",
            "error": "Section download contained no decodable video stream.",
            "warnings": warnings,
        }
    return clip, {"info": info, "warnings": warnings}


# ── Manifest Assembly & Recommendations ────────────────────────────────────
def build_recommendation(
    status: str,
    blocker: dict | None,
    frames: list[dict],
    requested_targets: list[float],
    ytdlp_info: dict | None = None,
) -> dict | None:
    if status == "visual_evidence_available":
        return None

    non_usable = [f for f in frames if f["status"] != "usable"]
    missing_times = [f["requested_tc"] for f in non_usable]
    if not missing_times and requested_targets:
        missing_times = [format_tc(t) for t in requested_targets[:4]]

    first_missing_s = non_usable[0]["requested_s"] if non_usable else (requested_targets[0] if requested_targets else None)

    clip_window = None
    if first_missing_s is not None:
        clip_start = max(0.0, first_missing_s - 5.0)
        clip_end = first_missing_s + 5.0
        clip_window = f"{format_tc(clip_start)}-{format_tc(clip_end)}"

    steps = []
    if blocker and blocker.get("category") == "audio_only":
        steps.append("Source has audio only; no visual frames exist to inspect.")
    else:
        if missing_times:
            steps.append(
                f"Share screenshot(s) at {', '.join(missing_times[:4])}"
                + (f" or upload a short local clip ({clip_window})." if clip_window else ".")
            )
        if blocker and blocker.get("category") in ("access_blocked", "ejs_or_js_runtime", "format_unavailable"):
            steps.append(
                "Signed-out browser fallback: if you have a browser tool, open the public video page, "
                "seek to the exact timestamp, confirm playback is unblocked/non-blank, and inspect that frame."
            )
        if ytdlp_info and ytdlp_info.get("stale"):
            steps.append(
                f"yt-dlp {ytdlp_info['version']} is {ytdlp_info['age_days']} days old; ask the user before upgrading yt-dlp."
            )
    return {
        "missing_timestamps": missing_times[:6],
        "smallest_clip_window": clip_window,
        "next_steps": steps,
    }


def finalize_frames(raw_records: list[dict], bundle_dir: Path | None) -> tuple[list[dict], dict]:
    """Run full verification across extracted frames in order and summarize."""
    frames = []
    prev_usable_sig = None
    prev_usable_index = None

    usable = 0
    flagged = 0
    failed = 0
    blank_count = 0
    stale_count = 0

    for idx, rec in enumerate(raw_records, 1):
        req_s = round(float(rec["requested_s"]), 2)
        req_tc = format_tc(req_s)
        if not rec.get("ok"):
            failed += 1
            frames.append(
                {
                    "index": idx,
                    "file": None,
                    "path": None,
                    "requested_s": req_s,
                    "requested_tc": req_tc,
                    "decoded_s": None,
                    "decoded_tc": None,
                    "offset_s": None,
                    "width": None,
                    "height": None,
                    "size_bytes": 0,
                    "luma_mean": None,
                    "luma_stdev": None,
                    "diff_from_prev_mad": None,
                    "duplicate_of": None,
                    "status": "failed",
                    "flags": ["decode_failed"],
                    "error": media.sanitize_diagnostic(rec.get("error") or "Frame extraction failed."),
                }
            )
            continue

        cached = rec.get("_probe")
        if cached is not None:
            sig_ok, sig = cached["sig_ok"], cached["sig"]
        else:
            sig_ok, sig = extract_gray_signature(rec["tmp_path"])

        metrics = analyze_signature(sig, prev_usable_sig)
        flags = []
        duplicate_of = None

        if not sig_ok:
            flags.append("unreadable_image")
        elif metrics["blank_flag"]:
            flags.append(metrics["blank_flag"])
            blank_count += 1
        elif metrics["is_stale"]:
            flags.append("stale_duplicate")
            stale_count += 1
            duplicate_of = prev_usable_index

        decoded_s = rec.get("decoded_s")
        offset_s = None
        if rec.get("timing_unverified"):
            flags.append("unverified_section_timing")
        elif decoded_s is None or not math.isfinite(decoded_s):
            flags.append("missing_pts")
            decoded_s = None
        else:
            offset_s = round(decoded_s - req_s, 3)
            if abs(offset_s) > MAX_ACCEPTABLE_OFFSET_S:
                flags.append("pts_offset_exceeded")

        if not flags:
            status = "usable"
            usable += 1
        else:
            status = "flagged"
            flagged += 1

        if sig_ok and metrics["blank_flag"] is None and sig is not None:
            prev_usable_sig = sig
            prev_usable_index = idx

        filename = rec["filename"]
        final_path = str((bundle_dir / filename).resolve()) if bundle_dir is not None else None
        frames.append(
            {
                "index": idx,
                "file": filename,
                "path": final_path,
                "requested_s": req_s,
                "requested_tc": req_tc,
                "decoded_s": round(decoded_s, 3) if decoded_s is not None else None,
                "decoded_tc": format_tc(decoded_s) if decoded_s is not None else None,
                "offset_s": offset_s,
                "width": rec.get("width"),
                "height": rec.get("height"),
                "size_bytes": rec.get("size_bytes", 0),
                "luma_mean": metrics["luma_mean"],
                "luma_stdev": metrics["luma_stdev"],
                "diff_from_prev_mad": metrics["diff_from_prev_mad"],
                "duplicate_of": duplicate_of,
                "status": status,
                "flags": flags,
            }
        )

    summary = {
        "requested": len(raw_records),
        "captured": len(raw_records) - failed,
        "usable": usable,
        "flagged": flagged,
        "failed": failed,
        "blank_count": blank_count,
        "stale_count": stale_count,
    }
    return frames, summary


def _write_binary_safe(source: Path, dest: Path, force: bool) -> None:
    """Publish a binary file safely with exclusive staging and no-clobber non-force semantics."""
    if dest.is_symlink():
        raise OSError(f"Refusing to replace a symbolic link: {dest}")
    temporary = None
    try:
        candidate = dest.parent / f".visual-fetcher-{uuid.uuid4().hex}.tmp"
        with source.open("rb") as src_h, candidate.open("xb") as dst_h:
            temporary = candidate
            shutil.copyfileobj(src_h, dst_h)
            dst_h.flush()
            os.fsync(dst_h.fileno())
        if force:
            os.replace(temporary, dest)
        else:
            try:
                os.link(temporary, dest)
            except FileExistsError as error:
                raise core.ExistingOutputError(str(dest)) from error
            except OSError as error:
                unsupported = {
                    errno.ENOTSUP,
                    errno.EOPNOTSUPP,
                    errno.EXDEV,
                    errno.ENOSYS,
                    errno.EPERM,
                }
                if error.errno not in unsupported and getattr(error, "winerror", None) not in {1, 50}:
                    raise
                try:
                    out_h = dest.open("xb")
                except FileExistsError as fe:
                    raise core.ExistingOutputError(str(dest)) from fe
                identity = os.fstat(out_h.fileno())
                try:
                    with source.open("rb") as src_h, out_h:
                        shutil.copyfileobj(src_h, out_h)
                        out_h.flush()
                        os.fsync(out_h.fileno())
                except BaseException:
                    try:
                        if os.path.samestat(identity, dest.lstat()):
                            dest.unlink()
                    except OSError:
                        pass
                    raise
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def publish_bundle(raw_records: list[dict], bundle_dir: Path, manifest: dict, force: bool) -> Path:
    """Preflight all destinations, then publish frames and manifest.json with rollback on collision."""
    if bundle_dir.is_symlink():
        raise OSError(f"Refusing to write through symbolic link directory: {bundle_dir}")
    manifest_path = bundle_dir / "manifest.json"
    ok_records = [rec for rec in raw_records if rec.get("ok")]

    # Preflight every destination before writing anything
    targets = [manifest_path] + [bundle_dir / rec["filename"] for rec in ok_records]
    for dest in targets:
        if dest.is_symlink():
            raise OSError(f"Refusing to replace a symbolic link: {dest}")
        if (dest.exists() or dest.is_symlink()) and not force:
            raise core.ExistingOutputError(str(dest))

    existed_before = bundle_dir.exists()
    bundle_dir.mkdir(parents=True, exist_ok=True)
    published: list[Path] = []
    try:
        for rec in ok_records:
            dest = bundle_dir / rec["filename"]
            _write_binary_safe(rec["tmp_path"], dest, force=force)
            published.append(dest)
        payload = json.dumps(manifest, indent=2, ensure_ascii=False) + "\n"
        core.write_output(manifest_path, payload, force=force)
        published.append(manifest_path)
    except BaseException:
        if not force:
            for item in reversed(published):
                try:
                    item.unlink(missing_ok=True)
                except OSError:
                    pass
            if not existed_before:
                try:
                    bundle_dir.rmdir()
                except OSError:
                    pass
        raise
    return manifest_path


def emit_manifest(manifest: dict) -> None:
    print(json.dumps(manifest, indent=2, ensure_ascii=False))


def _make_manifest(
    status: str,
    mode: str,
    source_meta: dict,
    acquisition: dict,
    bundle_dir: Path | None,
    manifest_path: Path | None,
    summary: dict,
    frames: list[dict],
    blocker: dict | None = None,
    recommendation: dict | None = None,
) -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "status": status,
        "mode": mode,
        "source": source_meta,
        "acquisition": acquisition,
        "output_dir": str(bundle_dir.resolve()) if bundle_dir is not None else None,
        "manifest_path": str(manifest_path.resolve()) if manifest_path is not None else None,
        "summary": summary,
        "frames": frames,
        "blocker": blocker,
        "recommendation": recommendation,
    }


def _emit_transcript_only_failure(
    src: dict,
    mode_label: str,
    targets: list[float],
    blocker: dict,
    ytdlp_warnings: list[str],
    ytdlp_info: dict,
    exit_code: int,
    source_meta: dict | None = None,
    target_details: dict | None = None,
) -> int:
    meta = source_meta or {
        "input": src["safe_input"],
        "url": src["safe_input"],
        "platform": "Youtube" if src["youtube_id"] else ("local file" if src["kind"] == "local" else "web"),
        "media_id": src["youtube_id"],
        "title": src["path"].stem if src["path"] is not None else "Untitled",
        "creator": "Unknown",
        "duration_s": None,
        "duration_known": False,
    }
    td = target_details or {"capped": False, "effective_step_s": None, "omitted_modes": []}
    manifest = _make_manifest(
        status="transcript_only",
        mode=mode_label,
        source_meta=meta,
        acquisition={
            "path": "none",
            "whisper_used": False,
            "capped": td.get("capped", False),
            "effective_step_s": td.get("effective_step_s"),
            "omitted_modes": td.get("omitted_modes", []),
            "ytdlp_warnings": ytdlp_warnings,
        },
        bundle_dir=None,
        manifest_path=None,
        summary={
            "requested": len(targets),
            "captured": 0,
            "usable": 0,
            "flagged": 0,
            "failed": len(targets),
            "blank_count": 0,
            "stale_count": 0,
        },
        frames=[],
        blocker=blocker,
        recommendation=build_recommendation("transcript_only", blocker, [], targets, ytdlp_info),
    )
    emit_manifest(manifest)
    return exit_code


# ── Main Workflow ──────────────────────────────────────────────────────────
def run(args) -> int:
    try:
        at_times = parse_at_list(args.at)
        windows = parse_window_list(args.window)
    except ValueError as error:
        print(f"Error: {error}", file=sys.stderr)
        return EXIT_MISSING_DEPS

    if args.max_frames < 1 or args.max_frames > HARD_MAX_FRAMES:
        print(f"Error: --max-frames must be between 1 and {HARD_MAX_FRAMES}.", file=sys.stderr)
        return EXIT_MISSING_DEPS
    if args.max_height < 144 or args.max_height > 2160:
        print("Error: --max-height must be between 144 and 2160.", file=sys.stderr)
        return EXIT_MISSING_DEPS

    unique_at = list(dict.fromkeys(round(t, 2) for t in at_times))
    if len(unique_at) > args.max_frames:
        print(
            f"Error: Requested {len(unique_at)} unique --at timestamps, exceeding --max-frames {args.max_frames}. "
            f"Raise --max-frames (up to {HARD_MAX_FRAMES}) or narrow the list.",
            file=sys.stderr,
        )
        return EXIT_MISSING_DEPS

    try:
        src = normalize_source(args.source)
    except ValueError as error:
        print(f"Error: {error}", file=sys.stderr)
        return EXIT_ERROR

    remote = src["kind"] == "remote"
    explicit_dir = Path(args.output).expanduser() if args.output else None
    output_dir = core.resolve_output_directory(None, args.output_dir)

    # Protect explicit destination BEFORE dependency checks or network work
    if explicit_dir is not None:
        if explicit_dir.is_symlink() or (explicit_dir / "manifest.json").is_symlink():
            print(f"Error: refusing to replace a symbolic link at {explicit_dir}", file=sys.stderr)
            return EXIT_ERROR
        existing_manifest = explicit_dir / "manifest.json"
        if existing_manifest.exists() and not args.force:
            print(
                f"Existing visual capture preserved: {existing_manifest.absolute()}. Use --force only to replace it.",
                file=sys.stderr,
            )
            return EXIT_DUPLICATE_SKIPPED

    # Protect known YouTube ID bundles offline BEFORE network work
    if explicit_dir is None and src["youtube_id"] and not args.force:
        yt_key = visual_key({"platform": "Youtube", "media_id": src["youtube_id"]})
        existing = find_existing_visual_bundle(yt_key, output_dir, expected_media_id=src["youtube_id"])
        if existing is not None:
            print(
                f"Existing visual capture preserved: {existing.absolute()}. Use --force only to replace it.",
                file=sys.stderr,
            )
            return EXIT_DUPLICATE_SKIPPED

    missing = check_dependencies(need_ytdlp=remote)
    if missing:
        core.print_dependency_report(missing)
        return EXIT_MISSING_DEPS

    today = date.today().isoformat()
    js_info = media.js_runtime_status()
    ytdlp_info = media.ytdlp_version_info() if remote else {"version": "", "age_days": None, "stale": False}
    ytdlp_warnings: list[str] = []

    with tempfile.TemporaryDirectory(prefix="visual-fetcher-") as tmp:
        workdir = Path(tmp)
        frames_tmp = workdir / "frames"
        frames_tmp.mkdir(parents=True, exist_ok=True)

        # ── 1. Inspect source metadata ──────────────────────────────────────
        if remote:
            cmd = media.ytdlp_base(args.timeout, args.cookies_from_browser) + [
                "--skip-download",
                "--dump-single-json",
                "--",
                src["url"],
            ]
            try:
                res = run_command(cmd, timeout=args.timeout * 4.0)
            except subprocess.TimeoutExpired:
                targets, mode_label, td = build_targets(
                    at_times, windows, args.overview, args.step, args.max_frames, args.max_frames_explicit, 0.0
                )
                blocker = {
                    "category": "timeout",
                    "summary": "yt-dlp timed out while inspecting the video URL.",
                    "details": f"Metadata lookup exceeded {args.timeout * 4:.0f}s.",
                    "ytdlp_warnings": [],
                    "ytdlp_stale": ytdlp_info["stale"],
                    "js_runtime": js_info["runtime"],
                }
                return _emit_transcript_only_failure(
                    src, mode_label, targets, blocker, [], ytdlp_info, EXIT_ERROR, target_details=td
                )

            ytdlp_warnings.extend(media.extract_ytdlp_warnings(res.stderr))
            if res.returncode != 0:
                cat, summary_msg, exit_code = classify_ytdlp_error(res.stderr)
                targets, mode_label, td = build_targets(
                    at_times, windows, args.overview, args.step, args.max_frames, args.max_frames_explicit, 0.0
                )
                blocker = {
                    "category": cat,
                    "summary": summary_msg,
                    "details": media._tail(res.stderr, lines=4),
                    "ytdlp_warnings": ytdlp_warnings,
                    "ytdlp_stale": ytdlp_info["stale"],
                    "js_runtime": js_info["runtime"],
                }
                return _emit_transcript_only_failure(
                    src, mode_label, targets, blocker, ytdlp_warnings, ytdlp_info, exit_code, target_details=td
                )

            try:
                raw_data = json.loads(res.stdout)
            except ValueError:
                raw_data = None
            if not isinstance(raw_data, dict):
                targets, mode_label, td = build_targets(
                    at_times, windows, args.overview, args.step, args.max_frames, args.max_frames_explicit, 0.0
                )
                blocker = {
                    "category": "metadata_unreadable",
                    "summary": "yt-dlp returned unreadable metadata JSON.",
                    "details": media._tail(res.stderr, lines=3),
                    "ytdlp_warnings": ytdlp_warnings,
                    "ytdlp_stale": ytdlp_info["stale"],
                    "js_runtime": js_info["runtime"],
                }
                return _emit_transcript_only_failure(
                    src, mode_label, targets, blocker, ytdlp_warnings, ytdlp_info, EXIT_ERROR, target_details=td
                )

            has_video = media._metadata_has_video(raw_data)
            duration = float(raw_data.get("duration") or 0.0)
            safe_url = media.sanitize_url(raw_data.get("webpage_url") or src["url"])
            raw_title = raw_data.get("title") or str(raw_data.get("description") or "")[:60] or "Untitled"
            raw_creator = raw_data.get("uploader") or raw_data.get("channel") or raw_data.get("creator") or "Unknown"
            meta = {
                "title": media.sanitize_diagnostic(str(raw_title)),
                "creator": media.sanitize_diagnostic(str(raw_creator)),
                "platform": media.sanitize_diagnostic(
                    str(raw_data.get("extractor_key") or raw_data.get("extractor") or ("Youtube" if src["youtube_id"] else "web"))
                ),
                "media_id": str(raw_data.get("id") or src["youtube_id"] or media.id_from_url(safe_url) or "video"),
                "url": safe_url,
                "duration": duration,
                "has_video": has_video,
            }
        else:
            raw_data = {}
            local_path = src["path"]
            probe = probe_clip_info(local_path, timeout=max(args.timeout * 2.0, 30.0))
            if not probe["ok"]:
                targets, mode_label, td = build_targets(
                    at_times, windows, args.overview, args.step, args.max_frames, args.max_frames_explicit, 0.0
                )
                blocker = {
                    "category": probe["category"] or "probe_failed",
                    "summary": probe["error"] or "Could not probe local media file.",
                    "details": probe["error"] or "",
                    "ytdlp_warnings": [],
                    "ytdlp_stale": False,
                    "js_runtime": js_info["runtime"],
                }
                return _emit_transcript_only_failure(
                    src, mode_label, targets, blocker, [], ytdlp_info, EXIT_ERROR, target_details=td
                )

            duration = probe["duration"]
            has_video = probe["has_video"]
            meta = {
                "title": local_path.stem,
                "creator": "Unknown",
                "platform": "local file",
                "media_id": core.slugify(local_path.stem),
                "url": str(local_path),
                "duration": duration,
                "has_video": has_video,
            }

        source_meta = {
            "input": src["safe_input"],
            "url": meta["url"],
            "platform": meta["platform"],
            "media_id": meta["media_id"],
            "title": meta["title"],
            "creator": meta["creator"],
            "duration_s": round(duration, 2) if duration > 0 else None,
            "duration_known": duration > 0,
        }

        targets, mode_label, target_details = build_targets(
            at_times,
            windows,
            args.overview,
            args.step,
            args.max_frames,
            args.max_frames_explicit,
            duration,
        )

        # Duplicate check & in-place --force refresh lookup BEFORE any video transfer/decoding
        key = visual_key(meta, local_path=src["path"])
        if explicit_dir is not None:
            bundle_dir = explicit_dir
        else:
            existing = find_existing_visual_bundle(
                key,
                output_dir,
                expected_media_id=meta["media_id"],
                expected_url=meta["url"],
                is_local=not remote,
            )
            if existing is not None:
                if not args.force:
                    print(
                        f"Existing visual capture preserved: {existing.absolute()}. Use --force only to replace it.",
                        file=sys.stderr,
                    )
                    return EXIT_DUPLICATE_SKIPPED
                bundle_dir = existing.parent
            else:
                bundle_dir = output_dir / f"{today}_{core.slugify(meta['title'])}_[{key}]_visuals"

        if not args.force and ((bundle_dir / "manifest.json").exists() or (bundle_dir / "manifest.json").is_symlink()):
            print(
                f"Existing visual capture preserved: {(bundle_dir / 'manifest.json').absolute()}. Use --force only to replace it.",
                file=sys.stderr,
            )
            return EXIT_DUPLICATE_SKIPPED

        # Audio-only short circuit
        if not has_video:
            blocker = {
                "category": "audio_only",
                "summary": "Source contains no video stream; visual inspection is not possible.",
                "details": "Probed metadata/streams report audio only.",
                "ytdlp_warnings": ytdlp_warnings,
                "ytdlp_stale": ytdlp_info["stale"],
                "js_runtime": js_info["runtime"],
            }
            return _emit_transcript_only_failure(
                src,
                mode_label,
                targets,
                blocker,
                ytdlp_warnings,
                ytdlp_info,
                EXIT_ERROR,
                source_meta=source_meta,
                target_details=target_details,
            )

        # ── 2. Acquire frames ───────────────────────────────────────────────
        raw_records: list[dict] = []
        acquisition = {
            "path": "local_file" if not remote else "none",
            "format_id": None,
            "protocol": "file" if not remote else None,
            "ext": src["path"].suffix.lstrip(".") if not remote else None,
            "resolution": None,
            "whisper_used": False,
            "capped": target_details["capped"],
            "effective_step_s": target_details["effective_step_s"],
            "omitted_modes": target_details["omitted_modes"],
            "ytdlp_warnings": ytdlp_warnings,
        }
        last_blocker: dict | None = None
        blocker_exit_code = EXIT_ERROR

        if not remote:
            unknown_overview = (not source_meta["duration_known"]) and mode_label == "overview"
            any_local_ok = False
            for idx, target_s in enumerate(targets, 1):
                fname = f"frame_{idx:02d}_{format_filename_tc(target_s)}.jpg"
                dest = frames_tmp / fname
                res = extract_single_frame(
                    str(src["path"]),
                    target_s,
                    dest,
                    args.max_height,
                    args.timeout,
                    remote=False,
                    start_at_zero=True,
                )
                if res.get("ok"):
                    any_local_ok = True
                elif unknown_overview and any_local_ok and res.get("category") == "empty_decode":
                    break
                raw_records.append(
                    {
                        "requested_s": target_s,
                        "filename": fname,
                        "tmp_path": dest,
                        **res,
                    }
                )
        else:
            candidates = select_direct_https_candidates(raw_data, max_height=args.max_height)
            results_by_idx: dict[int, dict] = {}
            used_direct = False
            used_section = False

            # Step 2a: Fast direct HTTPS seek (each candidate writes to a unique temp path!)
            def _prev_usable_sig_before(idx_cur: int) -> bytes | None:
                for prev_i in range(idx_cur - 1, 0, -1):
                    p_rec = results_by_idx.get(prev_i)
                    p_probe = (p_rec or {}).get("_probe") or {}
                    p_metrics = p_probe.get("metrics") or {}
                    if p_probe.get("sig_ok") and p_metrics.get("blank_flag") is None and p_probe.get("sig") is not None:
                        return p_probe["sig"]
                return None

            def _refresh_probe_chain() -> None:
                prev_sig: bytes | None = None
                for i in range(1, len(targets) + 1):
                    rec_i = results_by_idx.get(i)
                    if not rec_i or not rec_i.get("ok"):
                        continue
                    probe_i = rec_i.get("_probe")
                    if probe_i is not None:
                        sig_ok, sig = probe_i["sig_ok"], probe_i["sig"]
                    else:
                        sig_ok, sig = extract_gray_signature(rec_i["tmp_path"])
                    metrics_i = analyze_signature(sig, prev_sig)
                    dec = rec_i.get("decoded_s")
                    pts_ok = (
                        dec is not None
                        and math.isfinite(dec)
                        and not rec_i.get("timing_unverified")
                        and abs(dec - float(rec_i["requested_s"])) <= MAX_ACCEPTABLE_OFFSET_S
                    )
                    rec_i["_probe"] = {
                        "usable_single": bool(sig_ok and metrics_i["blank_flag"] is None and not metrics_i["is_stale"] and pts_ok),
                        "sig_ok": sig_ok,
                        "sig": sig,
                        "metrics": metrics_i,
                    }
                    if sig_ok and metrics_i["blank_flag"] is None and sig is not None:
                        prev_sig = sig

            for cand_idx, cand in enumerate(candidates, 1):
                _refresh_probe_chain()
                stream_url = str(cand.get("url") or "")
                headers = cand.get("http_headers") or raw_data.get("http_headers")
                cand_usable_any = False
                for idx, target_s in enumerate(targets, 1):
                    existing_rec = results_by_idx.get(idx)
                    if existing_rec and (existing_rec.get("_probe") or {}).get("usable_single"):
                        continue
                    fname = f"frame_{idx:02d}_{format_filename_tc(target_s)}.jpg"
                    dest = frames_tmp / f"cand{cand_idx}_{fname}"
                    res = extract_single_frame(
                        stream_url,
                        target_s,
                        dest,
                        args.max_height,
                        args.timeout,
                        remote=True,
                        headers=headers,
                        start_at_zero=True,
                    )
                    rec = {
                        "requested_s": target_s,
                        "filename": fname,
                        "tmp_path": dest,
                        **res,
                    }
                    rec["_probe"] = _evaluate_single_record_quality(rec, prev_sig=_prev_usable_sig_before(idx))
                    if rec["_probe"]["usable_single"]:
                        cand_usable_any = True
                        used_direct = True
                        acquisition["format_id"] = str(cand.get("format_id") or "")
                        acquisition["protocol"] = str(cand.get("protocol") or "https")
                        acquisition["ext"] = str(cand.get("ext") or "")
                        if cand.get("width") and cand.get("height"):
                            acquisition["resolution"] = f"{cand['width']}x{cand['height']}"
                        results_by_idx[idx] = rec
                    else:
                        if existing_rec is None or (rec.get("ok") and not existing_rec.get("ok")):
                            results_by_idx[idx] = rec
                        if idx == 1 and not cand_usable_any and not res.get("ok"):
                            break
                if all((results_by_idx.get(i, {}).get("_probe") or {}).get("usable_single") for i in range(1, len(targets) + 1)):
                    break

            # Step 2b: Bounded section download fallback for any non-usable targets
            _refresh_probe_chain()
            missing_indices = [
                i
                for i in range(1, len(targets) + 1)
                if not (results_by_idx.get(i, {}).get("_probe") or {}).get("usable_single")
            ]
            if missing_indices:
                idx_by_target = {targets[i - 1]: i for i in missing_indices}
                sections = _group_targets_into_sections([targets[i - 1] for i in missing_indices], duration)
                for sec_idx, sec in enumerate(sections, 1):
                    clip, sec_meta = download_bounded_section(
                        src["url"],
                        sec["start"],
                        sec["end"],
                        workdir,
                        args.max_height,
                        args.timeout,
                        args.cookies_from_browser,
                    )
                    for w in sec_meta.get("warnings") or []:
                        if w not in ytdlp_warnings:
                            ytdlp_warnings.append(w)
                    if clip is None:
                        cat = sec_meta.get("category") or "acquisition_failed"
                        if cat == "access_blocked":
                            blocker_exit_code = EXIT_ACCESS_BLOCKED
                        last_blocker = {
                            "category": cat,
                            "summary": media.sanitize_diagnostic(sec_meta.get("error") or "Bounded section download failed."),
                            "details": media.sanitize_diagnostic(sec_meta.get("error") or ""),
                            "ytdlp_warnings": ytdlp_warnings,
                            "ytdlp_stale": ytdlp_info["stale"],
                            "js_runtime": js_info["runtime"],
                        }
                        for t in sec["targets"]:
                            i = idx_by_target[t]
                            if i not in results_by_idx:
                                results_by_idx[i] = {
                                    "requested_s": t,
                                    "filename": f"frame_{i:02d}_{format_filename_tc(t)}.jpg",
                                    "tmp_path": frames_tmp / f"sec{sec_idx}_missing_{i:02d}.jpg",
                                    "ok": False,
                                    "error": sec_meta.get("error") or "Section download failed.",
                                }
                        continue

                    clip_info = sec_meta["info"]
                    clip_start = clip_info.get("start_time")
                    clip_dur = float(clip_info.get("duration") or 0.0)
                    expected_span = max(0.0, sec["end"] - sec["start"])
                    span_verified = clip_dur > 0.0 and abs(clip_dur - expected_span) <= 2.0

                    preserves_pts = (
                        clip_start is not None
                        and sec["start"] > 0.0
                        and abs(clip_start - sec["start"]) <= 1.0
                        and span_verified
                    )
                    verified_rebased = (
                        not preserves_pts
                        and clip_start is not None
                        and abs(clip_start) <= 0.5
                        and span_verified
                    )

                    for t in sec["targets"]:
                        i = idx_by_target[t]
                        fname = f"frame_{i:02d}_{format_filename_tc(t)}.jpg"
                        dest = frames_tmp / f"sec{sec_idx}_{fname}"
                        if preserves_pts:
                            # -ss before -i is input-relative; start_at_zero=False keeps source PTS
                            seek_rel = max(0.0, t - float(clip_start))
                            res = extract_single_frame(
                                str(clip),
                                seek_rel,
                                dest,
                                args.max_height,
                                args.timeout,
                                remote=False,
                                start_at_zero=False,
                            )
                            timing_unverified = False
                        else:
                            seek_pos = max(0.0, t - sec["start"])
                            res = extract_single_frame(
                                str(clip),
                                seek_pos,
                                dest,
                                args.max_height,
                                args.timeout,
                                remote=False,
                                start_at_zero=True,
                            )
                            if verified_rebased and res.get("ok") and res.get("decoded_s") is not None:
                                res["decoded_s"] = round(sec["start"] + res["decoded_s"], 3)
                                timing_unverified = False
                            else:
                                res["decoded_s"] = None
                                timing_unverified = True

                        rec = {
                            "requested_s": t,
                            "filename": fname,
                            "tmp_path": dest,
                            "timing_unverified": timing_unverified,
                            **res,
                        }
                        rec["_probe"] = _evaluate_single_record_quality(rec, prev_sig=_prev_usable_sig_before(i))
                        prev_rec = results_by_idx.get(i)
                        if rec["_probe"]["usable_single"]:
                            used_section = True
                            results_by_idx[i] = rec
                        elif prev_rec is None or (rec.get("ok") and not prev_rec.get("ok")):
                            if rec.get("ok"):
                                used_section = True
                            results_by_idx[i] = rec

            if used_direct and used_section:
                acquisition["path"] = "direct_https_seek+bounded_section_download"
            elif used_direct:
                acquisition["path"] = "direct_https_seek"
            elif used_section:
                acquisition["path"] = "bounded_section_download"
            else:
                acquisition["path"] = "failed"

            for i in range(1, len(targets) + 1):
                raw_records.append(
                    results_by_idx.get(
                        i,
                        {
                            "requested_s": targets[i - 1],
                            "filename": f"frame_{i:02d}_{format_filename_tc(targets[i - 1])}.jpg",
                            "tmp_path": frames_tmp / f"frame_{i:02d}_{format_filename_tc(targets[i - 1])}.jpg",
                            "ok": False,
                            "error": "No acquisition path produced a frame.",
                        },
                    )
                )

        # ── 3. Verify frames & determine honest status ──────────────────────
        frames, summary = finalize_frames(raw_records, bundle_dir)

        if summary["requested"] > 0 and summary["usable"] == summary["requested"] and summary["flagged"] == 0 and summary["failed"] == 0:
            status = "visual_evidence_available"
            blocker = None
            exit_code = EXIT_SUCCESS
        elif summary["usable"] > 0:
            status = "partial_visual_coverage"
            blocker = last_blocker
            exit_code = EXIT_SUCCESS
        else:
            status = "transcript_only"
            blocker = last_blocker or {
                "category": "all_frames_unusable",
                "summary": "No verified usable frames were decoded for the requested timestamps.",
                "details": (
                    f"{summary['blank_count']} blank, {summary['flagged']} flagged, {summary['failed']} failed "
                    f"out of {summary['requested']} requested."
                ),
                "ytdlp_warnings": ytdlp_warnings,
                "ytdlp_stale": ytdlp_info["stale"],
                "js_runtime": js_info["runtime"],
            }
            exit_code = blocker_exit_code

        recommendation = build_recommendation(status, blocker, frames, targets, ytdlp_info)

        # Publish frames + manifest.json only when at least one verified usable frame exists
        if status in ("visual_evidence_available", "partial_visual_coverage"):
            manifest_path = bundle_dir / "manifest.json"
            manifest = _make_manifest(
                status=status,
                mode=mode_label,
                source_meta=source_meta,
                acquisition=acquisition,
                bundle_dir=bundle_dir,
                manifest_path=manifest_path,
                summary=summary,
                frames=frames,
                blocker=blocker,
                recommendation=recommendation,
            )
            try:
                publish_bundle(raw_records, bundle_dir, manifest, force=args.force)
            except core.ExistingOutputError as error:
                print(
                    f"Existing visual capture preserved: {error}. Use --force only to replace it.",
                    file=sys.stderr,
                )
                return EXIT_DUPLICATE_SKIPPED
            except OSError as error:
                print(f"Error: could not save visual bundle to {bundle_dir}: {error}", file=sys.stderr)
                return EXIT_ERROR
            emit_manifest(manifest)
            return exit_code

        # transcript_only: emit structured JSON manifest, leave disk clean
        for f in frames:
            f["path"] = None
        manifest = _make_manifest(
            status=status,
            mode=mode_label,
            source_meta=source_meta,
            acquisition=acquisition,
            bundle_dir=None,
            manifest_path=None,
            summary=summary,
            frames=frames,
            blocker=blocker,
            recommendation=recommendation,
        )
        emit_manifest(manifest)
        return exit_code


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Extract verified full-resolution video frames without Whisper retranscription.",
        epilog=(
            "Outputs a compact JSON manifest to stdout (and saves manifest.json + JPEGs when usable frames succeed). "
            "Exit 3 preserves existing captures; exit 4 means the site blocked anonymous access."
        ),
    )
    parser.add_argument("source", nargs="?", help="YouTube URL/ID, any yt-dlp URL, or local video file")
    parser.add_argument(
        "--at",
        action="append",
        help="Exact timestamp(s) to inspect, comma-separated or repeated (e.g. 29:21,22:48 or 1761.5)",
    )
    parser.add_argument(
        "--window",
        action="append",
        help="Short time window(s) START-END, comma-separated or repeated (e.g. 20:00-21:25)",
    )
    parser.add_argument(
        "--step",
        type=core.positive_timeout,
        default=DEFAULT_STEP_SECONDS,
        help=f"Sampling step in seconds for --window (default: {int(DEFAULT_STEP_SECONDS)})",
    )
    parser.add_argument(
        "--overview",
        action="store_true",
        help="Capture a capped coarse overview across the video (default when neither --at nor --window is set)",
    )
    parser.add_argument(
        "--max-frames",
        type=int,
        default=None,
        help=f"Maximum frames to capture (default: {DEFAULT_MAX_FRAMES}, or {DEFAULT_OVERVIEW_FRAMES} for --overview; ceiling: {HARD_MAX_FRAMES})",
    )
    parser.add_argument(
        "--max-height",
        type=int,
        default=DEFAULT_MAX_HEIGHT,
        help=f"Maximum frame height in pixels without upscaling (default: {DEFAULT_MAX_HEIGHT})",
    )
    parser.add_argument("--output", "-o", help="Exact output directory for frames and manifest.json")
    parser.add_argument("--output-dir", help="Parent directory for the default per-video visual bundle folder")
    parser.add_argument("--force", action="store_true", help="Replace existing frames and manifest.json")
    parser.add_argument(
        "--cookies-from-browser",
        metavar="BROWSER",
        help="Reuse the user's browser login (chrome, safari, firefox…). Only when the user asks.",
    )
    parser.add_argument(
        "--timeout",
        type=core.positive_timeout,
        default=DEFAULT_TIMEOUT,
        help=f"Per-request timeout in seconds (default: {int(DEFAULT_TIMEOUT)})",
    )
    parser.add_argument("--check-deps", action="store_true", help="Report visual-mode tool status and exit")
    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    args.max_frames_explicit = args.max_frames is not None
    if args.max_frames is None:
        args.max_frames = DEFAULT_MAX_FRAMES

    if args.check_deps:
        missing = check_dependencies(need_ytdlp=True)
        if missing:
            core.print_dependency_report(missing)
            return EXIT_MISSING_DEPS
        print("All visual-mode tools found (ffmpeg, ffprobe, yt-dlp). Whisper is not required.")
        ver = media.ytdlp_version_info()
        if ver["version"]:
            stale_note = f" (stale: {ver['age_days']} days old; update recommended)" if ver["stale"] else ""
            print(f"yt-dlp: {ver['version']}{stale_note}")
        js = media.js_runtime_status()
        if js["available"]:
            print(f"JS runtime (YouTube): {', '.join(js['found'])}")
        else:
            print("JS runtime (YouTube): none found (install deno or node if YouTube challenge solving fails)")
        return EXIT_SUCCESS

    if not args.source:
        parser.print_usage(sys.stderr)
        print("Error: a video URL, YouTube ID, or local file is required.", file=sys.stderr)
        return EXIT_MISSING_DEPS

    try:
        return run(args)
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    sys.exit(main())
