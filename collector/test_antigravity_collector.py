#!/usr/bin/env python3
"""Unit tests for collector/antigravity_collector.py."""

from __future__ import annotations

import datetime as dt
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import antigravity_collector as collector

SAMPLE_PATH = Path(__file__).parent / "sample_usage_capture.txt"


class AntigravityCollectorTests(unittest.TestCase):
    def test_parse_real_sample_capture(self) -> None:
        raw = SAMPLE_PATH.read_text(encoding="utf-8")
        now = dt.datetime(2026, 11, 28, 23, 14, 10, tzinfo=dt.timezone.utc)
        payload = collector.parse_usage_output(raw, now=now)

        self.assertEqual(payload["version"], 1)
        self.assertEqual(payload["fetchedAt"], "2026-11-28T23:14:10Z")
        self.assertEqual(len(payload["groups"]), 2)

        gemini, claude_gpt = payload["groups"]
        self.assertEqual(gemini["id"], "gemini")
        self.assertEqual(gemini["name"], "Gemini models")
        # Sample's Gemini model line is truncated at col 140 (", O") -> falls back to default list.
        self.assertEqual(gemini["models"], collector.DEFAULT_MODELS["gemini"])
        self.assertEqual([w["id"] for w in gemini["windows"]], ["five_hour", "weekly"])

        self.assertEqual(gemini["windows"][0], {
            "id": "five_hour",
            "label": "5-hour",
            "remainingPercent": 90.72,
            "resetsAt": "2026-11-29T01:40:00Z",
        })
        self.assertEqual(gemini["windows"][1], {
            "id": "weekly",
            "label": "Weekly",
            "remainingPercent": 97.68,
            "resetsAt": "2026-12-05T20:40:00Z",
        })

        self.assertEqual(claude_gpt["id"], "claude_gpt")
        self.assertEqual(claude_gpt["name"], "Claude & GPT models")
        self.assertEqual(claude_gpt["models"], ["Claude Opus 5.5", "Claude Sonnet 5.5", "GPT-OSS 120B"])
        self.assertEqual(claude_gpt["windows"][0], {
            "id": "five_hour",
            "label": "5-hour",
            "remainingPercent": 100,
            "resetsAt": None,
        })
        self.assertEqual(claude_gpt["windows"][1], {
            "id": "weekly",
            "label": "Weekly",
            "remainingPercent": 100,
            "resetsAt": None,
        })

        # Ensure account email placeholder/text and plan line are never emitted.
        serialized = collector.format_feed_json(payload)
        self.assertNotIn("<email>", serialized)
        self.assertNotIn("Account:", serialized)
        self.assertNotIn("Google AI Pro", serialized)

    def test_parses_last_panel_after_tui_redraws_and_ansi_escapes(self) -> None:
        raw = (
            "\x1b[2J\x1b[H└ Models & Quota\n"
            "GEMINI MODELS\n"
            "Models within this group: Gemini 4 Neon, Gemini 4 Carbon...\n"
            "Weekly Limit Remaining\n[██] 10.00%\nRefreshes in 1d 2h\n"
            "Five Hour Limit Remaining\n[██] 20.00%\nRefreshes in 30m\n"
            "CLAUDE AND GPT MODELS\n"
            "Models within this group: Claude Opus 5.5\n"
            "Weekly Limit Remaining\n[██] 50.00%\nRefreshes in 3d\n"
            "Five Hour Limit Remaining\n[██] 40.00%\nRefreshes in 1h 5m\n"
            # Second (final) redraw with updated values and SGR color codes:
            "\x1b[2J\x1b[H\x1b[1m└ Models & Quota\x1b[0m\n"
            "GEMINI MODELS\n"
            "Models within this group: Gemini 4 Neon, Gemini 4 Carbon\n"
            "Weekly Limit Remaining\n\x1b[32m[████]\x1b[0m 88.50%\nRefreshes in 5d 0h 15m\n"
            "Five Hour Limit Remaining\n\x1b[32m[████]\x1b[0m 75.00%\nRefreshes in 45m\n"
            "CLAUDE AND GPT MODELS\n"
            "Models within this group: Claude Opus 5.5, Claude Sonnet 5.5\n"
            "Weekly Limit Remaining\n[████] 100.00%\nQuota available\n"
            "Five Hour Limit Remaining\n[████] 99.25%\nRefreshes in 4h\n"
        )
        now = dt.datetime(2026, 11, 28, 12, 0, 40, tzinfo=dt.timezone.utc)
        payload = collector.parse_usage_output(raw, now=now)

        gemini, claude = payload["groups"]
        self.assertEqual(gemini["models"], ["Gemini 4 Neon", "Gemini 4 Carbon"])
        # Rounded to nearest minute (12:00:40 + 45m -> 12:46:00Z).
        self.assertEqual(gemini["windows"][0]["remainingPercent"], 75)
        self.assertEqual(gemini["windows"][0]["resetsAt"], "2026-11-28T12:46:00Z")
        self.assertEqual(gemini["windows"][1]["remainingPercent"], 88.5)
        self.assertEqual(gemini["windows"][1]["resetsAt"], "2026-12-03T12:16:00Z")

        self.assertEqual(claude["windows"][0]["remainingPercent"], 99.25)
        self.assertEqual(claude["windows"][0]["resetsAt"], "2026-11-28T16:01:00Z")
        self.assertEqual(claude["windows"][1]["remainingPercent"], 100)
        self.assertIsNone(claude["windows"][1]["resetsAt"])

    def test_invalid_panel_raises_without_publishing(self) -> None:
        with self.assertRaises(ValueError):
            collector.parse_usage_output("no quota panel here")
        with self.assertRaises(ValueError):
            collector.parse_usage_output("Models & Quota\nGEMINI MODELS\nWeekly Limit Remaining 90%\n")

    def test_should_skip_publish_logic(self) -> None:
        raw = SAMPLE_PATH.read_text(encoding="utf-8")
        t0 = dt.datetime(2026, 11, 28, 23, 0, 0, tzinfo=dt.timezone.utc)
        p0 = collector.parse_usage_output(raw, now=t0)
        p0_text = collector.format_feed_json(p0)

        # Identical groups, 15m later -> skip.
        p_same = dict(p0, fetchedAt="2026-11-28T23:15:00Z")
        self.assertTrue(collector.should_skip_publish(p0_text, p_same, now=t0 + dt.timedelta(minutes=15)))

        # Identical groups, 31m later -> publish to refresh fetchedAt.
        self.assertFalse(collector.should_skip_publish(p0_text, p_same, now=t0 + dt.timedelta(minutes=31)))

        # Changed percentage, 5m later -> publish immediately.
        p_changed = json.loads(p0_text)
        p_changed["groups"][0]["windows"][0]["remainingPercent"] = 85.0
        self.assertFalse(collector.should_skip_publish(p0_text, p_changed, now=t0 + dt.timedelta(minutes=5)))

    def test_selftest_cli_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "out.json"
            rc = collector.main(["--selftest", str(SAMPLE_PATH), "--out", str(out_path)])
            self.assertEqual(rc, 0)
            data = json.loads(out_path.read_text(encoding="utf-8"))
            self.assertEqual(data["version"], 1)
            self.assertEqual(len(data["groups"]), 2)

    def test_publish_keeps_single_commit_in_local_bare_remote(self) -> None:
        raw = SAMPLE_PATH.read_text(encoding="utf-8")
        t0 = dt.datetime(2026, 11, 28, 23, 0, 0, tzinfo=dt.timezone.utc)
        p0 = collector.parse_usage_output(raw, now=t0)

        with tempfile.TemporaryDirectory() as tmp:
            bare = Path(tmp) / "origin.git"
            feed_dir = Path(tmp) / "usage-limits-feed"
            subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)

            published1 = collector.publish_feed(p0, feed_dir=str(feed_dir), remote_url=str(bare), now=t0)
            self.assertTrue(published1)

            # Second publish 10m later with identical content should skip.
            p_same = dict(p0, fetchedAt="2026-11-28T23:10:00Z")
            published2 = collector.publish_feed(
                p_same, feed_dir=str(feed_dir), remote_url=str(bare), now=t0 + dt.timedelta(minutes=10)
            )
            self.assertFalse(published2)

            # Third publish 35m later should amend and keep history to 1 commit.
            p_later = dict(p0, fetchedAt="2026-11-28T23:35:00Z")
            published3 = collector.publish_feed(
                p_later, feed_dir=str(feed_dir), remote_url=str(bare), now=t0 + dt.timedelta(minutes=35)
            )
            self.assertTrue(published3)

            count = subprocess.run(
                ["git", "rev-list", "--count", collector.FEED_BRANCH],
                cwd=str(bare),
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            self.assertEqual(count, "1")

    def test_trust_dialog_and_banner_detection_helpers(self) -> None:
        trust_text = (
            "\x1b[1mDo you trust the contents of this project?\x1b[0m\n"
            "> Yes, I trust this folder\n"
            "  No, exit\n"
        )
        end_pos = collector.find_trust_dialog_end(trust_text)
        self.assertIsNotNone(end_pos)
        self.assertIsNone(collector.find_trust_dialog_end(trust_text, after_pos=end_pos))
        self.assertFalse(collector.is_prompt_ready(trust_text))

        banner_text = (
            "┃ Gemini 4 Carbon now available!\n"
            "┃ \x1b[2mesc to dismiss\x1b[0m\n"
        )
        self.assertTrue(collector.has_dismissible_banner(banner_text))
        self.assertFalse(collector.has_dismissible_banner("Antigravity CLI 1.5.19\n> \n"))

    def test_prompt_ready_detection_on_sample_stages(self) -> None:
        lines = SAMPLE_PATH.read_text(encoding="utf-8").splitlines(keepends=True)

        # Stage 1: Welcome + "Signing in..." (no versioned header, no ruled prompt).
        self.assertFalse(collector.is_prompt_ready("".join(lines[:36])))
        # Stage 2: Versioned header appeared, but prompt rules not rendered yet.
        self.assertFalse(collector.is_prompt_ready("".join(lines[:68])))
        # Stage 3: Rules + ">" appeared, but "? for shortcuts" not yet rendered.
        self.assertFalse(collector.is_prompt_ready("".join(lines[:71])))
        # Stage 4: Header + rules + ">" + rules + "? for shortcuts" rendered.
        self.assertTrue(collector.is_prompt_ready("".join(lines[:72])))
        # Stage 5: Banner + prompt redraw + "(Google AI Pro)".
        self.assertTrue(collector.is_prompt_ready("".join(lines[:93])))

        # Trust dialog followed later by versioned header and ruled prompt.
        combined = (
            "Do you trust the contents of this project?\n"
            "> Yes, I trust this folder\n"
            "  No, exit\n"
            "\x1b[2J\x1b[H\x1b[1mAntigravity CLI 1.5.19\x1b[0m\n"
            "────────────────────────\n"
            ">\n"
            "────────────────────────\n"
            "? for shortcuts\n"
        )
        self.assertTrue(collector.is_prompt_ready(combined))

    def test_drive_usage_capture_trust_dialog_banner_and_usage(self) -> None:
        sample_panel = (
            "\x1b[2J\x1b[H└ Models & Quota\n"
            "  Account: alice@example.com\n"
            "GEMINI MODELS\n"
            "Models within this group: Gemini 4 Neon, Gemini 4 Carbon\n"
            "Weekly Limit Remaining\n[████] 97.68%\nRefreshes in 6d 21h 26m\n"
            "Five Hour Limit Remaining\n[████] 90.72%\nRefreshes in 2h 26m\n"
            "CLAUDE AND GPT MODELS\n"
            "Models within this group: Claude Opus 5.5, Claude Sonnet 5.5, GPT-OSS 120B\n"
            "Weekly Limit Remaining\n[████] 100.00%\nQuota available\n"
            "Five Hour Limit Remaining\n[████] 100.00%\nQuota available\n"
        ).encode("utf-8")

        now_val = [0.0]
        queue: list[bytes] = [
            b"\x1b[6nDo you trust the contents of this project?\r\n> Yes, I trust this folder\r\n  No, exit\r\n",
        ]
        writes: list[bytes] = []
        state = {"trust_accepted": False, "banner_dismissed": False, "saw_usage": False}

        def now_fn() -> float:
            return now_val[0]

        def read_chunk(timeout: float) -> bytes | None:
            if queue:
                now_val[0] += 0.05
                return queue.pop(0)
            now_val[0] += timeout
            return b""

        def write_bytes(data: bytes) -> None:
            writes.append(data)
            if data == b"\r" and not state["trust_accepted"]:
                state["trust_accepted"] = True
                queue.extend([
                    b"Signing in...\r\n",
                    (
                        "Antigravity CLI 1.5.19\r\n"
                        "──────────────────────────────\r\n"
                        ">\r\n"
                        "──────────────────────────────\r\n"
                        "? for shortcuts\r\n"
                        "┃ Gemini 4 Carbon now available!\r\n"
                        "┃ esc to dismiss\r\n"
                        " (Google AI Pro)\r\n"
                    ).encode("utf-8"),
                ])
            elif data == b"\x1b" and state["trust_accepted"] and not state["banner_dismissed"]:
                state["banner_dismissed"] = True
                queue.append(b"\x1b[2K")
            elif data == b"/usage":
                state["saw_usage"] = True
                queue.append(b"/usage\r\nView model quota usage\r\n")
            elif data == b"\r" and state["saw_usage"]:
                queue.append(sample_panel)

        raw_buf = bytearray()
        captured = collector._drive_usage_capture(
            read_chunk,
            write_bytes,
            raw_buf,
            now_fn=now_fn,
            overall_timeout=60.0,
            attempt_timeout=12.0,
            max_attempts=3,
        )

        # Verify expected sequence: DSR reply, Enter (trust), ESC (banner), /usage, Enter.
        self.assertIn(b"\x1b[1;1R", writes)
        non_query_writes = [w for w in writes if not w.startswith(b"\x1b[")]
        self.assertEqual(non_query_writes, [b"\r", b"\x1b", b"/usage", b"\r"])

        # Verify captured output parses cleanly and strips email + plan tier.
        payload = collector.parse_usage_output(
            captured,
            now=dt.datetime(2026, 11, 28, 23, 0, 0, tzinfo=dt.timezone.utc),
        )
        serialized = collector.format_feed_json(payload)
        self.assertNotIn("alice@example.com", serialized)
        self.assertNotIn("Google AI Pro", serialized)

    def test_drive_usage_capture_retries_up_to_three_times(self) -> None:
        ready_chunk = (
            "Antigravity CLI 1.5.19\r\n"
            "──────────────────────────────\r\n"
            ">\r\n"
            "──────────────────────────────\r\n"
            "? for shortcuts\r\n"
        ).encode("utf-8")
        panel_chunk = (
            "└ Models & Quota\n"
            "GEMINI MODELS\n"
            "Models within this group: Gemini 4 Neon\n"
            "Weekly Limit Remaining\n[████] 95.00%\nRefreshes in 5d\n"
            "Five Hour Limit Remaining\n[████] 80.00%\nRefreshes in 2h\n"
            "CLAUDE AND GPT MODELS\n"
            "Models within this group: Claude Opus 5.5\n"
            "Weekly Limit Remaining\n[████] 100.00%\nQuota available\n"
            "Five Hour Limit Remaining\n[████] 100.00%\nQuota available\n"
        ).encode("utf-8")

        # Case A: First attempt gets no panel; second attempt succeeds.
        now_val = [0.0]
        queue: list[bytes] = [ready_chunk]
        writes: list[bytes] = []
        usage_enters = [0]

        def read_chunk_a(timeout: float) -> bytes | None:
            if queue:
                now_val[0] += 0.05
                return queue.pop(0)
            now_val[0] += timeout
            return b""

        def write_bytes_a(data: bytes) -> None:
            writes.append(data)
            if data == b"\r":
                usage_enters[0] += 1
                if usage_enters[0] == 2:
                    queue.append(panel_chunk)

        raw_buf_a = bytearray()
        captured_a = collector._drive_usage_capture(
            read_chunk_a,
            write_bytes_a,
            raw_buf_a,
            now_fn=lambda: now_val[0],
            overall_timeout=60.0,
            attempt_timeout=12.0,
            max_attempts=3,
        )
        self.assertEqual(writes.count(b"/usage"), 2)
        self.assertEqual(writes.count(b"\r"), 2)
        self.assertIn(b"\x15", writes)  # Ctrl-U clears input before retry.
        self.assertTrue(collector._panel_complete(captured_a))

        # Case B: All 3 attempts produce no panel -> stops after 3 attempts within overall timeout.
        now_val_b = [0.0]
        queue_b: list[bytes] = [ready_chunk]
        writes_b: list[bytes] = []

        def read_chunk_b(timeout: float) -> bytes | None:
            if queue_b:
                now_val_b[0] += 0.05
                return queue_b.pop(0)
            now_val_b[0] += timeout
            return b""

        raw_buf_b = bytearray()
        captured_b = collector._drive_usage_capture(
            read_chunk_b,
            writes_b.append,
            raw_buf_b,
            now_fn=lambda: now_val_b[0],
            overall_timeout=60.0,
            attempt_timeout=12.0,
            max_attempts=3,
        )
        self.assertEqual(writes_b.count(b"/usage"), 3)
        self.assertEqual(writes_b.count(b"\r"), 3)
        self.assertLessEqual(now_val_b[0], 60.5)
        self.assertFalse(collector._panel_complete(captured_b))

    def test_debug_dump_and_spawn_cwd_with_stub_process(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_home = tmp_path / "fake_home"
            fake_home.mkdir()
            dump_ok = tmp_path / "dump_ok.bin"
            dump_fail = tmp_path / "dump_fail.bin"

            # Tiny Python stub (never invokes real agy) that prints its cwd + ANSI escapes.
            stub_ok = tmp_path / "stub_ok.py"
            stub_ok.write_text(
                f"#!{sys.executable}\n"
                "import os, sys, time, tty\n"
                "tty.setraw(0)\n"
                "sys.stdout.write('\\x1b[1mCWD:' + os.getcwd() + '\\x1b[0m\\r\\n')\n"
                "sys.stdout.write('Antigravity CLI 1.5.19\\r\\n')\n"
                "sys.stdout.write('────────────────────\\r\\n>\\r\\n────────────────────\\r\\n? for shortcuts\\r\\n')\n"
                "sys.stdout.flush()\n"
                "buf = b''\n"
                "while True:\n"
                "    ch = os.read(0, 64)\n"
                "    if not ch:\n"
                "        break\n"
                "    buf += ch\n"
                "    if b'/usage\\r' in buf:\n"
                "        sys.stdout.write('\\x1b[32m└ Models & Quota\\x1b[0m\\r\\n')\n"
                "        sys.stdout.write('GEMINI MODELS\\r\\nModels within this group: Gemini 4 Neon\\r\\n')\n"
                "        sys.stdout.write('Weekly Limit Remaining\\r\\n[██] 90.00%\\r\\nRefreshes in 2d\\r\\n')\n"
                "        sys.stdout.write('Five Hour Limit Remaining\\r\\n[██] 85.00%\\r\\nRefreshes in 1h\\r\\n')\n"
                "        sys.stdout.write('CLAUDE AND GPT MODELS\\r\\nModels within this group: Claude Opus 5.5\\r\\n')\n"
                "        sys.stdout.write('Weekly Limit Remaining\\r\\n[██] 100.00%\\r\\nQuota available\\r\\n')\n"
                "        sys.stdout.write('Five Hour Limit Remaining\\r\\n[██] 100.00%\\r\\nQuota available\\r\\n')\n"
                "        sys.stdout.flush()\n"
                "        time.sleep(30)\n",
                encoding="utf-8",
            )
            stub_ok.chmod(stub_ok.stat().st_mode | stat.S_IXUSR)

            with mock.patch.dict(
                os.environ,
                {"HOME": str(fake_home), collector.DEBUG_DUMP_ENV: str(dump_ok)},
            ):
                raw_ok = collector.capture_agy_usage(
                    agy_bin=str(stub_ok),
                    overall_timeout=15.0,
                    attempt_timeout=5.0,
                    max_attempts=2,
                )

            self.assertIn(f"CWD:{fake_home.resolve()}", collector.strip_escapes(raw_ok))
            self.assertTrue(dump_ok.exists())
            dumped_bytes = dump_ok.read_bytes()
            # Escape sequences must be preserved intact in the debug dump.
            self.assertIn(b"\x1b[1mCWD:", dumped_bytes)
            self.assertIn(b"\x1b[32m", dumped_bytes)

            # Failure case: stub outputs ANSI bytes and exits without a Models & Quota panel.
            stub_fail = tmp_path / "stub_fail.py"
            stub_fail.write_text(
                f"#!{sys.executable}\n"
                "import sys\n"
                "sys.stdout.write('\\x1b[31mStartup failed\\x1b[0m\\r\\n')\n"
                "sys.stdout.flush()\n",
                encoding="utf-8",
            )
            stub_fail.chmod(stub_fail.stat().st_mode | stat.S_IXUSR)

            with mock.patch.dict(
                os.environ,
                {"HOME": str(fake_home), collector.DEBUG_DUMP_ENV: str(dump_fail)},
            ):
                raw_fail = collector.capture_agy_usage(
                    agy_bin=str(stub_fail),
                    overall_timeout=5.0,
                    attempt_timeout=2.0,
                    max_attempts=1,
                )
            with self.assertRaises(ValueError):
                collector.parse_usage_output(raw_fail)
            self.assertTrue(dump_fail.exists())
            self.assertIn(b"\x1b[31mStartup failed\x1b[0m", dump_fail.read_bytes())

    def test_privacy_guards_exclude_email_and_plan_line(self) -> None:
        raw = (
            "└ Models & Quota\n"
            "  Account: chase.user@example.com\n"
            "  (Google AI Pro)\n"
            "GEMINI MODELS\n"
            "Models within this group: Gemini 4 Neon (Google AI Pro), chase.user@example.com\n"
            "Weekly Limit Remaining\n[██] 97.68%\nRefreshes in 6d 21h 26m\n"
            "Five Hour Limit Remaining\n[██] 90.72%\nRefreshes in 2h 26m\n"
            "CLAUDE AND GPT MODELS\n"
            "Models within this group: Claude Opus 5.5, Claude Sonnet 5.5\n"
            "Weekly Limit Remaining\n[██] 100.00%\nQuota available\n"
            "Five Hour Limit Remaining\n[██] 100.00%\nQuota available\n"
        )
        payload = collector.parse_usage_output(
            raw,
            now=dt.datetime(2026, 11, 28, 23, 0, 0, tzinfo=dt.timezone.utc),
        )
        # Contaminated Gemini models line must fall back to DEFAULT_MODELS.
        self.assertEqual(payload["groups"][0]["models"], collector.DEFAULT_MODELS["gemini"])
        serialized = collector.format_feed_json(payload)
        self.assertNotIn("chase.user@example.com", serialized)
        self.assertNotIn("Google AI Pro", serialized)
        self.assertNotIn("Account:", serialized)

        # validate_feed must reject leaked plan names, emails, or extra keys.
        bad_plan = json.loads(serialized)
        bad_plan["groups"][0]["models"] = ["Gemini 4 Neon (Google AI Pro)"]
        with self.assertRaises(ValueError):
            collector.validate_feed(bad_plan)

        bad_email = json.loads(serialized)
        bad_email["groups"][0]["models"] = ["user@example.com"]
        with self.assertRaises(ValueError):
            collector.validate_feed(bad_email)

        bad_key = json.loads(serialized)
        bad_key["plan"] = "Google AI Pro"
        with self.assertRaises(ValueError):
            collector.validate_feed(bad_key)


if __name__ == "__main__":
    unittest.main()
