"""Offline contract tests and real synthetic-video E2E tests for scripts/fetch_visuals.py."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "fetch_visuals.py"
SPEC = importlib.util.spec_from_file_location("visual_fetcher", SCRIPT_PATH)
vis = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
SPEC.loader.exec_module(vis)

YT_ID = "XN8tuO4QIRw"
YT_URL = f"https://www.youtube.com/watch?v={YT_ID}"


def done(code=0, stdout="", stderr=""):
    return subprocess.CompletedProcess([], code, stdout, stderr)


def make_gray_pattern(seed: int) -> bytes:
    """Return a deterministic 256-byte (16x16) high-contrast grayscale pattern."""
    return bytes(((i * 17 + seed * 53) % 240) + 10 for i in range(256))


def make_youtube_metadata() -> dict:
    return {
        "id": YT_ID,
        "title": "2023 ICT Mentorship - Episode 1",
        "uploader": "The Inner Circle Trader",
        "duration": 3848.0,
        "extractor_key": "Youtube",
        "webpage_url": YT_URL,
        "http_headers": {"User-Agent": "Mozilla/5.0"},
        "formats": [
            {
                "format_id": "sb0",
                "ext": "mhtml",
                "protocol": "mhtml",
                "vcodec": "images",
                "format_note": "storyboard",
                "url": "https://i.ytimg.com/sb/x/storyboard.mhtml",
            },
            {
                "format_id": "616",
                "ext": "mp4",
                "protocol": "m3u8_native",
                "vcodec": "vp09.00.40.08",
                "acodec": "none",
                "width": 1920,
                "height": 1080,
                "filesize_approx": 630_000_000,
                "url": "https://manifest.googlevideo.com/api/manifest/hls_playlist/616.m3u8",
            },
            {
                "format_id": "313",
                "ext": "webm",
                "protocol": "https",
                "vcodec": "vp9",
                "acodec": "none",
                "width": 3840,
                "height": 2160,
                "filesize": 400_000_000,
                "url": "https://rr1.googlevideo.com/videoplayback?itag=313&sig=TOPSECRET",
            },
            {
                "format_id": "137",
                "ext": "mp4",
                "protocol": "https",
                "vcodec": "avc1.640028",
                "acodec": "none",
                "width": 1920,
                "height": 1080,
                "filesize": 62_000_000,
                "url": "https://rr1.googlevideo.com/videoplayback?itag=137&sig=TOPSECRET",
            },
            {
                "format_id": "18",
                "ext": "mp4",
                "protocol": "https",
                "vcodec": "avc1.42001E",
                "acodec": "mp4a.40.2",
                "width": 640,
                "height": 360,
                "filesize": 25_000_000,
                "url": "https://rr1.googlevideo.com/videoplayback?itag=18&sig=TOPSECRET",
            },
        ],
    }


class FakeVisualTools:
    """Mock yt-dlp, ffprobe, and ffmpeg at the subprocess boundary."""

    def __init__(
        self,
        metadata=None,
        raw_metadata_stdout=None,
        ytdlp_error="",
        ytdlp_stderr_warnings="",
        direct_fail=False,
        section_bytes=b"x" * 4096,
        section_error="",
        section_has_video=True,
        section_duration=6.0,
        section_start_time=0.0,
        probe_fail=False,
        probe_timeout=False,
        frame_patterns=None,
        decoded_offset=0.0,
        omit_showinfo=False,
        version="2026.12.01",
    ):
        self.calls = []
        self.metadata = metadata if metadata is not None else make_youtube_metadata()
        self.raw_metadata_stdout = raw_metadata_stdout
        self.ytdlp_error = ytdlp_error
        self.ytdlp_stderr_warnings = ytdlp_stderr_warnings
        self.direct_fail = direct_fail
        self.section_bytes = section_bytes
        self.section_error = section_error
        self.section_has_video = section_has_video
        self.section_duration = section_duration
        self.section_start_time = section_start_time
        self.probe_fail = probe_fail
        self.probe_timeout = probe_timeout
        self.frame_patterns = frame_patterns or {}
        self.decoded_offset = decoded_offset
        self.omit_showinfo = omit_showinfo
        self.version = version
        self._frame_seq = 0

    def __call__(self, command, timeout=None, binary=False):
        self.calls.append((command, timeout, binary))
        tool = command[0]
        if tool == "yt-dlp":
            if "--version" in command:
                return done(stdout=self.version + "\n")
            if "--dump-single-json" in command:
                if self.ytdlp_error:
                    return done(1, stderr=self.ytdlp_error)
                stdout = self.raw_metadata_stdout if self.raw_metadata_stdout is not None else json.dumps(self.metadata)
                return done(stdout=stdout, stderr=self.ytdlp_stderr_warnings)
            if "--download-sections" in command:
                if self.section_error:
                    return done(1, stderr=self.section_error)
                tpl = Path(command[command.index("-o") + 1])
                tpl.with_name("clip.mp4").write_bytes(self.section_bytes)
                return done(stderr=self.ytdlp_stderr_warnings)
        if tool == "ffprobe":
            if self.probe_timeout:
                raise subprocess.TimeoutExpired(command, timeout or 1)
            if self.probe_fail:
                return done(1, stderr="Invalid data found when processing input")
            streams = []
            if self.section_has_video:
                streams.append(
                    {
                        "codec_type": "video",
                        "width": 1920,
                        "height": 1080,
                        "start_time": str(self.section_start_time),
                        "disposition": {"attached_pic": 0},
                    }
                )
            return done(
                stdout=json.dumps(
                    {
                        "streams": streams,
                        "format": {
                            "duration": str(self.section_duration),
                            "start_time": str(self.section_start_time),
                        },
                    }
                )
            )
        if tool == "ffmpeg":
            if binary and "rawvideo" in command:
                img = Path(command[command.index("-i") + 1])
                raw = img.read_bytes()
                if len(raw) == 256:
                    return subprocess.CompletedProcess([], 0, raw, b"")
                return subprocess.CompletedProcess([], 0, make_gray_pattern(len(raw)), b"")
            inp = command[command.index("-i") + 1]
            if self.direct_fail and inp.startswith("http"):
                return done(1, stderr="HTTP error 403 Forbidden")
            seek = float(command[command.index("-ss") + 1])
            out_file = Path(command[-1])
            self._frame_seq += 1
            if round(seek, 2) in self.frame_patterns:
                pattern = self.frame_patterns[round(seek, 2)]
            elif self._frame_seq in self.frame_patterns:
                pattern = self.frame_patterns[self._frame_seq]
            else:
                pattern = make_gray_pattern(self._frame_seq)
            out_file.write_bytes(pattern)
            if self.omit_showinfo:
                return done(stderr="")
            pts = round(seek + self.decoded_offset, 3)
            stderr = (
                f"[Parsed_showinfo_1 @ 0x1] n:   0 pts:  {int(pts * 1000)} pts_time:{pts} "
                "fmt:yuv420p s:1920x1080 mean:[120 128 128] stdev:[50.0 20.0 20.0]"
            )
            return done(stderr=stderr)
        raise AssertionError(f"Unexpected command: {command}")


def tools_without_whisper(name):
    if name in ("mlx_whisper", "whisper"):
        return None
    return f"/usr/bin/{name}"


def run_cli(argv, fake_tools, which=tools_without_whisper):
    out, err = io.StringIO(), io.StringIO()
    with patch.object(vis, "run_command", fake_tools), \
            patch.object(vis.media, "run_command", fake_tools), \
            patch.object(vis.shutil, "which", which), \
            patch.object(vis.media.shutil, "which", which), \
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = vis.main(argv)
    return code, out.getvalue(), err.getvalue()


class HelperTests(unittest.TestCase):
    def test_timestamp_and_window_parsing(self):
        self.assertEqual(vis.parse_timestamp("29:21"), 1761.0)
        self.assertEqual(vis.parse_timestamp("01:02:03.5"), 3723.5)
        self.assertEqual(vis.parse_timestamp("29m21s"), 1761.0)
        self.assertEqual(vis.parse_timestamp("45"), 45.0)
        self.assertEqual(vis.parse_window("20:00-21:25"), (1200.0, 1285.0))
        for bad_ts in ("-5", "1:75", "bad", ""):
            with self.subTest(bad_ts=bad_ts), self.assertRaises(ValueError):
                vis.parse_timestamp(bad_ts)
        for bad_win in ("10:00-09:00", "20:00", "-5-10"):
            with self.subTest(bad_win=bad_win), self.assertRaises(ValueError):
                vis.parse_window(bad_win)

    def test_build_targets_bounded_for_tiny_step_and_reports_omitted_modes(self):
        # Huge window with tiny step must finish instantly in O(max_frames)
        targets, mode, details = vis.build_targets(
            at_times=[],
            windows=[(0.0, 3600.0)],
            overview=False,
            step=0.0001,
            max_frames=6,
            max_frames_explicit=True,
            duration=3600.0,
        )
        self.assertEqual(mode, "window")
        self.assertEqual(len(targets), 6)
        self.assertTrue(details["capped"])
        self.assertEqual(targets[0], 0.0)
        self.assertEqual(targets[-1], 3600.0)

        # When --at fills budget, omitted --window and --overview are reported explicitly
        t2, mode2, d2 = vis.build_targets(
            at_times=[10.0, 20.0],
            windows=[(30.0, 60.0)],
            overview=True,
            step=10.0,
            max_frames=2,
            max_frames_explicit=True,
            duration=100.0,
        )
        self.assertEqual(t2, [10.0, 20.0])
        self.assertEqual(mode2, "at+window+overview")
        self.assertTrue(d2["capped"])
        self.assertEqual(d2["omitted_modes"], ["window", "overview"])

        unknown_targets, umode, _ = vis.build_targets([], [], True, 10.0, 12, False, 0.0)
        self.assertEqual(umode, "overview")
        self.assertEqual(unknown_targets, vis.UNKNOWN_DURATION_OVERVIEW_PROBES[: vis.DEFAULT_OVERVIEW_FRAMES])

    def test_format_ranking_prefers_direct_https_137_over_hls_616_and_4k(self):
        cands = vis.select_direct_https_candidates(make_youtube_metadata(), max_height=1080)
        ids = [c["format_id"] for c in cands]
        self.assertEqual(ids[0], "137")
        self.assertNotIn("616", ids)
        self.assertNotIn("sb0", ids)
        self.assertNotIn("313", ids)

    def test_visual_keys_preserve_case_sensitive_youtube_ids_and_distinct_local_paths(self):
        k1 = vis.visual_key({"platform": "Youtube", "media_id": "AbCdEfGhIjK"})
        k2 = vis.visual_key({"platform": "Youtube", "media_id": "abcdefghijk"})
        self.assertNotEqual(k1.lower(), k2.lower())
        with tempfile.TemporaryDirectory() as tmp:
            p1 = Path(tmp) / "a" / "demo.mp4"
            p2 = Path(tmp) / "b" / "demo.mp4"
            p1.parent.mkdir()
            p2.parent.mkdir()
            p1.write_bytes(b"1")
            p2.write_bytes(b"2")
            lk1 = vis.visual_key({"platform": "local file", "media_id": "demo"}, local_path=p1)
            lk2 = vis.visual_key({"platform": "local file", "media_id": "demo"}, local_path=p2)
            self.assertNotEqual(lk1, lk2)


class OfflineContractTests(unittest.TestCase):
    def test_signed_input_url_and_diagnostics_redacted_on_success_and_failure(self):
        signed_input = "https://alice:hunter2@cdn.example.com/clip.mp4?X-Amz-Signature=SECRET_SIG_99&Expires=999"
        meta = {
            "id": "clip1",
            "title": "Signed clip",
            "uploader": "Host",
            "duration": 60.0,
            "extractor_key": "generic",
            "webpage_url": signed_input,
            "formats": [
                {
                    "format_id": "mp4",
                    "ext": "mp4",
                    "protocol": "https",
                    "vcodec": "avc1",
                    "width": 1280,
                    "height": 720,
                    "url": signed_input,
                }
            ],
        }
        # 1) On success: stdout and manifest.json must NOT contain password or signature
        with tempfile.TemporaryDirectory() as tmp:
            code, out, err = run_cli(["--at", "0:10", "--output-dir", tmp, "--", signed_input], FakeVisualTools(metadata=meta))
            self.assertEqual(code, 0, err)
            manifest = json.loads(out)
            disk_text = Path(manifest["manifest_path"]).read_text(encoding="utf-8")
            for blob in (out, disk_text, err):
                self.assertNotIn("hunter2", blob)
                self.assertNotIn("SECRET_SIG_99", blob)
            self.assertEqual(manifest["source"]["url"], "https://cdn.example.com/clip.mp4")

        # 2) On failure: error diagnostics and source fields must redact secrets
        err_tools = FakeVisualTools(ytdlp_error=f"ERROR: failed on {signed_input}\nCookie: sid=COOKIEVAL")
        with tempfile.TemporaryDirectory() as tmp:
            code, out, err = run_cli(["--at", "0:10", "--output-dir", tmp, "--", signed_input], err_tools)
            self.assertEqual(code, 1)
            for secret in ("hunter2", "SECRET_SIG_99", "COOKIEVAL"):
                self.assertNotIn(secret, out)
                self.assertNotIn(secret, err)

    def test_direct_https_seek_succeeds_without_whisper(self):
        tools = FakeVisualTools()
        with tempfile.TemporaryDirectory() as tmp:
            code, out, err = run_cli(["--at", "29:21", "--output-dir", tmp, "--", YT_ID], tools)
            self.assertEqual(code, 0, err)
            manifest = json.loads(out)
            self.assertEqual(manifest["status"], "visual_evidence_available")
            self.assertEqual(manifest["acquisition"]["path"], "direct_https_seek")
            self.assertEqual(manifest["acquisition"]["format_id"], "137")
            self.assertFalse(manifest["acquisition"]["whisper_used"])
            self.assertEqual(manifest["summary"]["usable"], 1)
            self.assertEqual(manifest["frames"][0]["decoded_s"], 1761.0)
            self.assertEqual(manifest["frames"][0]["offset_s"], 0.0)
            self.assertFalse(any(c[0][0] in ("mlx_whisper", "whisper") for c in tools.calls))

    def test_missing_pts_or_bad_offset_returns_transcript_only_not_usable(self):
        # Missing PTS must be flagged and yield transcript_only when no usable frame exists
        tools_no_pts = FakeVisualTools(omit_showinfo=True)
        with tempfile.TemporaryDirectory() as tmp:
            code, out, _ = run_cli(["--at", "0:10", "--output-dir", tmp, "--", YT_ID], tools_no_pts)
            self.assertEqual(code, 1)
            manifest = json.loads(out)
            self.assertEqual(manifest["status"], "transcript_only")
            self.assertEqual(manifest["summary"]["usable"], 0)
            self.assertIn("missing_pts", manifest["frames"][0]["flags"])
            self.assertEqual(list(Path(tmp).iterdir()), [])

        # Large PTS offset (> 2s) must NOT count as partial_visual_coverage when usable == 0
        tools_bad_off = FakeVisualTools(decoded_offset=12.0)
        with tempfile.TemporaryDirectory() as tmp:
            code, out, _ = run_cli(["--at", "0:10", "--output-dir", tmp, "--", YT_ID], tools_bad_off)
            self.assertEqual(code, 1)
            manifest = json.loads(out)
            self.assertEqual(manifest["status"], "transcript_only")
            self.assertEqual(manifest["summary"]["usable"], 0)
            self.assertIn("pts_offset_exceeded", manifest["frames"][0]["flags"])

    def test_section_fallback_verifies_span_and_rejects_empty_or_unverified_timing(self):
        # 1) Empty 261-byte section (format 616 regression) must fail honestly as transcript_only
        tools_empty = FakeVisualTools(direct_fail=True, section_bytes=b"0" * 261)
        with tempfile.TemporaryDirectory() as tmp:
            code, out, _ = run_cli(["--at", "29:21", "--output-dir", tmp, "--", YT_URL], tools_empty)
            self.assertEqual(code, 1)
            manifest = json.loads(out)
            self.assertEqual(manifest["status"], "transcript_only")
            self.assertEqual(manifest["blocker"]["category"], "empty_decode")
            self.assertEqual(list(Path(tmp).iterdir()), [])

        # 2) Verified rebased section (--force-keyframes-at-cuts + matching 6.0s span) succeeds
        tools_ok = FakeVisualTools(direct_fail=True, section_bytes=b"v" * 8192, section_duration=6.0, section_start_time=0.0)
        with tempfile.TemporaryDirectory() as tmp:
            code, out, _ = run_cli(["--at", "29:21", "--output-dir", tmp, "--", YT_URL], tools_ok)
            self.assertEqual(code, 0)
            manifest = json.loads(out)
            self.assertEqual(manifest["status"], "visual_evidence_available")
            self.assertEqual(manifest["acquisition"]["path"], "bounded_section_download")
            self.assertEqual(manifest["frames"][0]["decoded_s"], 1761.0)
            sec_cmd = [c[0] for c in tools_ok.calls if c[0][0] == "yt-dlp" and "--download-sections" in c[0]][0]
            self.assertIn("--force-keyframes-at-cuts", sec_cmd)

        # 3) Keyframe-drifted section (rebased to 0 with mismatched 18s duration instead of 6s) -> unverified_section_timing!
        tools_drift = FakeVisualTools(direct_fail=True, section_bytes=b"v" * 8192, section_duration=18.0, section_start_time=0.0)
        with tempfile.TemporaryDirectory() as tmp:
            code, out, _ = run_cli(["--at", "29:21", "--output-dir", tmp, "--", YT_URL], tools_drift)
            self.assertEqual(code, 1)
            manifest = json.loads(out)
            self.assertEqual(manifest["status"], "transcript_only")
            self.assertIn("unverified_section_timing", manifest["frames"][0]["flags"])

    def test_probe_failures_and_unreadable_json_emit_classified_manifests(self):
        # Unreadable local file must be classified as probe_failed, not audio_only
        with tempfile.TemporaryDirectory() as tmp:
            bad_file = Path(tmp) / "corrupt.mp4"
            bad_file.write_bytes(b"not a video")
            code, out, _ = run_cli(["--at", "0:01", "--output-dir", tmp, "--", str(bad_file)], FakeVisualTools(probe_fail=True))
            self.assertEqual(code, 1)
            manifest = json.loads(out)
            self.assertEqual(manifest["status"], "transcript_only")
            self.assertEqual(manifest["blocker"]["category"], "probe_failed")

            # ffprobe timeout must emit timeout manifest instead of traceback
            code_t, out_t, _ = run_cli(["--at", "0:01", "--output-dir", tmp, "--", str(bad_file)], FakeVisualTools(probe_timeout=True))
            self.assertEqual(code_t, 1)
            self.assertEqual(json.loads(out_t)["blocker"]["category"], "timeout")

        # Invalid yt-dlp JSON must emit metadata_unreadable manifest
        with tempfile.TemporaryDirectory() as tmp:
            code, out, _ = run_cli(["--at", "0:10", "--output-dir", tmp, "--", YT_URL], FakeVisualTools(raw_metadata_stdout="{bad json"))
            self.assertEqual(code, 1)
            self.assertEqual(json.loads(out)["blocker"]["category"], "metadata_unreadable")

    def test_audio_only_source_returns_transcript_only_without_download(self):
        audio_meta = {
            "id": "pod1",
            "title": "Audio Podcast",
            "uploader": "Host",
            "duration": 600,
            "extractor_key": "SoundCloud",
            "webpage_url": "https://soundcloud.com/host/pod1",
            "vcodec": "none",
            "formats": [{"format_id": "mp3", "vcodec": "none", "acodec": "mp3", "protocol": "https"}],
        }
        tools = FakeVisualTools(metadata=audio_meta)
        with tempfile.TemporaryDirectory() as tmp:
            code, out, _ = run_cli(["--at", "1:00", "--output-dir", tmp, "--", "https://soundcloud.com/host/pod1"], tools)
        self.assertEqual(code, 1)
        manifest = json.loads(out)
        self.assertEqual(manifest["status"], "transcript_only")
        self.assertEqual(manifest["blocker"]["category"], "audio_only")
        self.assertFalse(any(c[0][0] == "ffmpeg" for c in tools.calls))

    def test_login_wall_exits_4_and_format_ejs_error_exits_1(self):
        tools_block = FakeVisualTools(
            ytdlp_error="ERROR: [youtube] XN8tuO4QIRw: Sign in to confirm you're not a bot."
        )
        with tempfile.TemporaryDirectory() as tmp:
            code, out, _ = run_cli(["--at", "29:21", "--output-dir", tmp, "--", YT_URL], tools_block)
        self.assertEqual(code, 4)
        manifest = json.loads(out)
        self.assertEqual(manifest["status"], "transcript_only")
        self.assertEqual(manifest["blocker"]["category"], "access_blocked")
        self.assertIn("Signed-out browser fallback", " ".join(manifest["recommendation"]["next_steps"]))

        tools_ejs = FakeVisualTools(
            ytdlp_error=(
                "WARNING: [youtube] [jsc] Remote components challenge solver script (deno) were skipped\n"
                "ERROR: [youtube] XN8tuO4QIRw: Requested format is not available."
            )
        )
        with tempfile.TemporaryDirectory() as tmp:
            code, out, _ = run_cli(["--at", "29:21", "--output-dir", tmp, "--", YT_URL], tools_ejs)
        self.assertEqual(code, 1)
        manifest = json.loads(out)
        self.assertEqual(manifest["blocker"]["category"], "ejs_or_js_runtime")
        self.assertTrue(manifest["blocker"]["ytdlp_warnings"])

    def test_partial_coverage_detects_blank_and_stale_and_centers_recommendation_on_missing(self):
        scene_a = make_gray_pattern(7)
        black = bytes([0] * 256)
        # Timestamp-keyed patterns: 40s is genuinely black across streams, 60s repeats 5s
        tools = FakeVisualTools(frame_patterns={5.0: scene_a, 40.0: black, 3.0: black, 60.0: scene_a})
        with tempfile.TemporaryDirectory() as tmp:
            code, out, _ = run_cli(["--at", "0:05,0:40,1:00", "--output-dir", tmp, "--", YT_URL], tools)
        self.assertEqual(code, 0)
        manifest = json.loads(out)
        self.assertEqual(manifest["status"], "partial_visual_coverage")
        self.assertEqual(manifest["summary"]["usable"], 1)
        self.assertEqual(manifest["summary"]["blank_count"], 1)
        self.assertEqual(manifest["summary"]["stale_count"], 1)
        self.assertIn("blank_black", manifest["frames"][1]["flags"])
        self.assertIn("stale_duplicate", manifest["frames"][2]["flags"])
        self.assertEqual(manifest["frames"][2]["duplicate_of"], 1)
        # Recommendation must center on the first non-usable frame (0:40 -> 00:35-00:45), NOT usable 0:05!
        self.assertEqual(manifest["recommendation"]["smallest_clip_window"], "00:35-00:45")
        self.assertEqual(manifest["recommendation"]["missing_timestamps"], ["00:40", "01:00"])

    def test_blank_direct_frame_retries_next_candidate_and_recovers(self):
        # Attempt 1 on candidate 1 returns black; retry on candidate 2 returns usable frame
        tools = FakeVisualTools(frame_patterns={1: bytes([0] * 256), 2: make_gray_pattern(9)})
        with tempfile.TemporaryDirectory() as tmp:
            code, out, _ = run_cli(["--at", "0:05", "--output-dir", tmp, "--", YT_URL], tools)
        self.assertEqual(code, 0)
        manifest = json.loads(out)
        self.assertEqual(manifest["status"], "visual_evidence_available")
        self.assertEqual(manifest["summary"]["usable"], 1)

    def test_round2_hardening_edge_cases(self):
        # 1) Tiny finite step (1e-310) must not OverflowError
        targets, _, details = vis.build_targets([], [(0.0, 10.0)], False, 1e-310, 4, True, 10.0)
        self.assertEqual(len(targets), 4)
        self.assertTrue(details["capped"])

        # 2) JSON null / [] metadata must emit metadata_unreadable manifest instead of AttributeError
        for raw_json in ("null", "[]"):
            with self.subTest(raw_json=raw_json), tempfile.TemporaryDirectory() as tmp:
                code, out, _ = run_cli(
                    ["--at", "0:10", "--output-dir", tmp, "--", YT_URL],
                    FakeVisualTools(raw_metadata_stdout=raw_json),
                )
                self.assertEqual(code, 1)
                self.assertEqual(json.loads(out)["blocker"]["category"], "metadata_unreadable")

        # 3) Echoed signed URL inside title must be redacted in manifest
        signed_title = "Watch https://u:pw@cdn.example.com/v.mp4?sig=LEAKME"
        meta = make_youtube_metadata()
        meta["title"] = signed_title
        with tempfile.TemporaryDirectory() as tmp:
            code, out, _ = run_cli(["--at", "0:05", "--output-dir", tmp, "--", YT_URL], FakeVisualTools(metadata=meta))
            self.assertEqual(code, 0)
            self.assertNotIn("LEAKME", out)
            self.assertNotIn("pw@", out)

        # 4) Rejected candidate 2 must NOT overwrite candidate 1's JPEG bytes
        # Frame 1 (0:05) usable on cand 1; Frame 2 (0:10) black on cand 1, bad-offset non-black on cand 2 & section
        scene_ok = make_gray_pattern(3)
        black = bytes([0] * 256)
        other = make_gray_pattern(8)

        class SplitCandidateTools(FakeVisualTools):
            def __call__(self, command, timeout=None, binary=False):
                if command[0] == "ffmpeg" and not binary:
                    seek = float(command[command.index("-ss") + 1])
                    out_file = Path(command[-1])
                    if round(seek, 2) == 5.0:
                        out_file.write_bytes(scene_ok)
                        return done(stderr="[Parsed_showinfo_1 @ 0x1] n: 0 pts_time:5.0 s:1920x1080")
                    if "cand1_" in out_file.name:
                        out_file.write_bytes(black)
                        return done(stderr="[Parsed_showinfo_1 @ 0x1] n: 0 pts_time:10.0 s:1920x1080")
                    out_file.write_bytes(other)
                    return done(stderr="[Parsed_showinfo_1 @ 0x1] n: 0 pts_time:25.0 s:1920x1080")
                return super().__call__(command, timeout=timeout, binary=binary)

        with tempfile.TemporaryDirectory() as tmp:
            code, out, _ = run_cli(["--at", "0:05,0:10", "--output-dir", tmp, "--", YT_URL], SplitCandidateTools())
            self.assertEqual(code, 0)
            manifest = json.loads(out)
            self.assertEqual(manifest["status"], "partial_visual_coverage")
            f2 = manifest["frames"][1]
            self.assertIn("blank_black", f2["flags"])
            # Saved bytes MUST still be the black frame described by f2, not candidate 2's overwritten bytes!
            self.assertEqual(Path(f2["path"]).read_bytes(), black)

    def test_duplicate_protection_exit_3_force_in_place_and_no_partial_publish_on_collision(self):
        with tempfile.TemporaryDirectory() as tmp:
            # 1) Default --output-dir run + --force reuses same folder even if title changes
            code, out1, _ = run_cli(["--at", "29:21", "--output-dir", tmp, "--", YT_ID], FakeVisualTools())
            self.assertEqual(code, 0)
            dir1 = Path(json.loads(out1)["output_dir"])

            # Offline exit 3 without --force
            def must_not_run(*args, **kwargs):
                raise AssertionError("Should not run tools on existing bundle")

            code3, out3, err3 = run_cli(["--at", "29:21", "--output-dir", tmp, "--", YT_ID], must_not_run)
            self.assertEqual(code3, 3)
            self.assertEqual(out3, "")
            self.assertIn("Existing visual capture preserved", err3)

            # Forced refresh with changed title reuses existing folder in place (no duplicate folder!)
            meta2 = make_youtube_metadata()
            meta2["title"] = "Renamed Episode Title"
            code_f, out_f, _ = run_cli(["--at", "29:21", "--output-dir", tmp, "--force", "--", YT_ID], FakeVisualTools(metadata=meta2))
            self.assertEqual(code_f, 0)
            self.assertEqual(Path(json.loads(out_f)["output_dir"]), dir1)
            self.assertEqual(len(list(Path(tmp).iterdir())), 1)

            # 2) Preflight prevents partial publication if any frame file already exists
            col_dir = Path(tmp) / "collision"
            col_dir.mkdir()
            (col_dir / "frame_02_00m10s.jpg").write_bytes(b"existing")
            code_c, _, _ = run_cli(["--at", "0:05,0:10", "--output", str(col_dir), "--", YT_ID], FakeVisualTools())
            self.assertEqual(code_c, 3)
            self.assertFalse((col_dir / "frame_01_00m05s.jpg").exists())
            self.assertFalse((col_dir / "manifest.json").exists())

    def test_temp_dirs_are_cleaned_up_in_actual_tempdir(self):
        with tempfile.TemporaryDirectory() as custom_tmp:
            out_dir = Path(custom_tmp) / "out"
            out_dir.mkdir()
            prev_tempdir = vis.tempfile.tempdir
            vis.tempfile.tempdir = custom_tmp
            try:
                code, _, _ = run_cli(["--at", "29:21", "--output-dir", str(out_dir), "--", YT_ID], FakeVisualTools())
            finally:
                vis.tempfile.tempdir = prev_tempdir
            self.assertEqual(code, 0)
            leftovers = list(Path(custom_tmp).glob("visual-fetcher-*"))
            self.assertEqual(leftovers, [])


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg/ffprobe required for synthetic video E2E")
class SyntheticVideoE2ETests(unittest.TestCase):
    """End-to-end proof on real synthetic videos generated by ffmpeg (zero Whisper)."""

    @classmethod
    def _has_drawtext(cls) -> bool:
        res = subprocess.run(
            ["ffmpeg", "-hide_banner", "-filters"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        return "drawtext" in (res.stdout or "")

    def _build_synthetic_video(self, dest: Path) -> None:
        has_dt = self._has_drawtext()
        seg1 = "testsrc2=duration=3:size=640x360:rate=25"
        if has_dt:
            seg1 += ",drawtext=text='CODE-ALPHA-741':x=40:y=40:fontsize=42:fontcolor=white:box=1:boxcolor=black@0.8"
        seg2 = "color=c=black:s=640x360:d=3:r=25"
        seg3 = "smptehdbars=duration=0.04:size=640x360:rate=25"
        if has_dt:
            seg3 += ",drawtext=text='CODE-BETA-928':x=40:y=40:fontsize=42:fontcolor=white:box=1:boxcolor=black@0.8"
        seg3 += ",tpad=stop_mode=clone:stop_duration=6,trim=duration=6,setpts=PTS-STARTPTS"

        filter_complex = f"{seg1}[v0];{seg2}[v1];{seg3}[v2];[v0][v1][v2]concat=n=3:v=1:a=0[v]"
        subprocess.run(
            [
                "ffmpeg",
                "-hide_banner",
                "-v",
                "error",
                "-y",
                "-filter_complex",
                filter_complex,
                "-map",
                "[v]",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-g",
                "25",
                str(dest),
            ],
            check=True,
            timeout=60,
        )

    def test_real_synthetic_video_extracts_verified_pts_and_flags_blank_and_stale(self):
        with tempfile.TemporaryDirectory() as tmp:
            vid = Path(tmp) / "synthetic_demo.mp4"
            self._build_synthetic_video(vid)
            bundle = Path(tmp) / "out_bundle"

            real_which = shutil.which

            def no_whisper_which(name):
                if name in ("mlx_whisper", "whisper"):
                    return None
                return real_which(name)

            out, err = io.StringIO(), io.StringIO()
            with patch.object(vis.shutil, "which", no_whisper_which), \
                    patch.object(vis.media.shutil, "which", no_whisper_which), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = vis.main(["--at", "1.5,4.5,7.5,10.5", "--output", str(bundle), "--", str(vid)])

            self.assertEqual(code, 0, err.getvalue())
            manifest = json.loads(out.getvalue())
            self.assertEqual(manifest["status"], "partial_visual_coverage")
            self.assertEqual(manifest["acquisition"]["path"], "local_file")
            self.assertFalse(manifest["acquisition"]["whisper_used"])
            self.assertEqual(manifest["summary"]["requested"], 4)
            self.assertEqual(manifest["summary"]["usable"], 2)
            self.assertEqual(manifest["summary"]["blank_count"], 1)
            self.assertEqual(manifest["summary"]["stale_count"], 1)

            f1, f2, f3, f4 = manifest["frames"]
            self.assertEqual(f1["status"], "usable")
            self.assertLessEqual(abs(f1["offset_s"]), 0.2)
            self.assertEqual((f1["width"], f1["height"]), (640, 360))
            self.assertTrue(Path(f1["path"]).is_file())
            self.assertEqual(f2["status"], "flagged")
            self.assertIn("blank_black", f2["flags"])
            self.assertEqual(f3["status"], "usable")
            self.assertLessEqual(abs(f3["offset_s"]), 0.2)
            self.assertEqual(f4["status"], "flagged")
            self.assertIn("stale_duplicate", f4["flags"])
            self.assertEqual(f4["duplicate_of"], 3)

            # Clean all-usable run on valid moments
            clean_bundle = Path(tmp) / "clean_bundle"
            out2, err2 = io.StringIO(), io.StringIO()
            with patch.object(vis.shutil, "which", no_whisper_which), \
                    patch.object(vis.media.shutil, "which", no_whisper_which), \
                    contextlib.redirect_stdout(out2), contextlib.redirect_stderr(err2):
                code2 = vis.main(["--at", "1.5,7.5", "--output", str(clean_bundle), "--", str(vid)])
            self.assertEqual(code2, 0, err2.getvalue())
            manifest2 = json.loads(out2.getvalue())
            self.assertEqual(manifest2["status"], "visual_evidence_available")
            self.assertEqual(manifest2["summary"]["usable"], 2)
            self.assertEqual(manifest2["summary"]["flagged"], 0)
            self.assertIsNone(manifest2["recommendation"])

    def test_nonzero_origin_stream_normalizes_to_playback_timeline(self):
        with tempfile.TemporaryDirectory() as tmp:
            ts = Path(tmp) / "offset_origin.ts"
            subprocess.run(
                [
                    "ffmpeg",
                    "-hide_banner",
                    "-v",
                    "error",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc2=duration=5:size=320x180:rate=25",
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    "-g",
                    "25",
                    "-output_ts_offset",
                    "20",
                    str(ts),
                ],
                check=True,
                timeout=30,
            )
            bundle = Path(tmp) / "offset_bundle"
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = vis.main(["--at", "0.0,2.0", "--output", str(bundle), "--", str(ts)])
            self.assertEqual(code, 0, err.getvalue())
            manifest = json.loads(out.getvalue())
            self.assertEqual(manifest["status"], "visual_evidence_available")
            self.assertLessEqual(abs(manifest["frames"][0]["offset_s"]), 0.2)
            self.assertLessEqual(abs(manifest["frames"][1]["offset_s"]), 0.2)


if __name__ == "__main__":
    unittest.main()
