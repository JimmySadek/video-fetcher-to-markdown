#!/usr/bin/env python3
"""Opt-in live smoke test for visual mode + captions (excluded from CI; commits zero media).

Run manually when testing real YouTube access:
    VIDEO_FETCHER_LIVE_TESTS=1 python3 tests/live_smoke_visuals.py
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
FETCH_TRANSCRIPT = REPO_ROOT / "scripts" / "fetch_transcript.py"
FETCH_VISUALS = REPO_ROOT / "scripts" / "fetch_visuals.py"


@unittest.skipUnless(
    os.environ.get("VIDEO_FETCHER_LIVE_TESTS") == "1",
    "Opt-in live smoke test; set VIDEO_FETCHER_LIVE_TESTS=1 to run.",
)
class LiveVisualSmokeTests(unittest.TestCase):
    def test_episode_XN8tuO4QIRw_captions_and_29m21s_visual_frame(self):
        with tempfile.TemporaryDirectory(prefix="vf-live-smoke-") as tmp:
            # 1. Captions stay fast with zero media download
            cap = subprocess.run(
                [sys.executable, str(FETCH_TRANSCRIPT), "--stdout", "--timestamps", "--", "XN8tuO4QIRw"],
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(cap.returncode, 0, cap.stderr)
            self.assertIn("XN8tuO4QIRw", cap.stdout)

            # 2. Visual extraction at 29:21 (1761s) without Whisper
            out_dir = Path(tmp) / "xn8_visuals"
            vis = subprocess.run(
                [
                    sys.executable,
                    str(FETCH_VISUALS),
                    "--at",
                    "29:21",
                    "--output",
                    str(out_dir),
                    "--",
                    "https://www.youtube.com/watch?v=XN8tuO4QIRw",
                ],
                capture_output=True,
                text=True,
                timeout=180,
            )
            self.assertEqual(vis.returncode, 0, vis.stderr)
            manifest = json.loads(vis.stdout)
            self.assertEqual(manifest["status"], "visual_evidence_available")
            self.assertIn(manifest["acquisition"]["path"], ("direct_https_seek", "bounded_section_download"))
            self.assertFalse(manifest["acquisition"]["whisper_used"])
            frame = manifest["frames"][0]
            self.assertEqual(frame["status"], "usable")
            self.assertEqual(frame["flags"], [])
            self.assertIsNotNone(frame["decoded_s"])
            self.assertLessEqual(abs(frame["offset_s"]), 2.0)
            self.assertGreater(frame["size_bytes"], 0)
            self.assertTrue(Path(frame["path"]).is_file())

    def test_control_jNQXAC9IVRw_visual_frames(self):
        with tempfile.TemporaryDirectory(prefix="vf-live-control-") as tmp:
            out_dir = Path(tmp) / "control_visuals"
            vis = subprocess.run(
                [
                    sys.executable,
                    str(FETCH_VISUALS),
                    "--at",
                    "0:04,0:12",
                    "--output",
                    str(out_dir),
                    "--",
                    "https://www.youtube.com/watch?v=jNQXAC9IVRw",
                ],
                capture_output=True,
                text=True,
                timeout=180,
            )
            self.assertEqual(vis.returncode, 0, vis.stderr)
            manifest = json.loads(vis.stdout)
            self.assertEqual(manifest["status"], "visual_evidence_available")
            self.assertEqual(manifest["summary"]["usable"], 2)
            for frame in manifest["frames"]:
                self.assertEqual(frame["status"], "usable")
                self.assertTrue(Path(frame["path"]).is_file())
                self.assertGreater(frame["size_bytes"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
