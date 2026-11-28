#!/usr/bin/env python3
"""Scrape Google Antigravity CLI (/usage) quota summary and publish a JSON feed."""

from __future__ import annotations

import argparse
import datetime as dt
import errno
import fcntl
import json
import os
import pty
import re
import select
import signal
import struct
import subprocess
import sys
import termios
import time
from pathlib import Path
from typing import Any, Callable

DEFAULT_AGY_BIN = os.path.expanduser("~/.local/bin/agy")
DEFAULT_FEED_DIR = os.path.expanduser("~/dev/usage-limits-feed")
DEFAULT_REMOTE_URL = "https://github.com/chasemc67/usage-limits-ios.git"
FEED_BRANCH = "antigravity-data"
FEED_FILENAME = "antigravity.json"
README_LINE = "Auto-published Antigravity quota feed for Token Maxx.\n"
SKIP_FRESH_SECONDS = 30 * 60

DEBUG_DUMP_ENV = "ANTIGRAVITY_COLLECTOR_DEBUG_DUMP"
DEFAULT_OVERALL_TIMEOUT = 60.0
DEFAULT_READY_TIMEOUT = 20.0
DEFAULT_ATTEMPT_TIMEOUT = 12.0
DEFAULT_MAX_USAGE_ATTEMPTS = 3

DEFAULT_MODELS: dict[str, list[str]] = {
    "gemini": [
        "Gemini 4 Neon",
        "Gemini 4 Carbon",
        "Gemini 4 Argon",
        "Gemini 4 Hydrogen",
    ],
    "claude_gpt": [
        "Claude Opus 5.5",
        "Claude Sonnet 5.5",
        "GPT-OSS 120B",
    ],
}

GROUP_SPECS = [
    ("gemini", "Gemini models", re.compile(r"GEMINI\s+MODELS", re.IGNORECASE)),
    ("claude_gpt", "Claude & GPT models", re.compile(r"CLAUDE\s+(?:AND|&)\s+GPT\s+MODELS", re.IGNORECASE)),
]

WINDOW_SPECS = [
    ("five_hour", "5-hour", re.compile(r"Five\s+Hour\s+Limit\s+Remaining", re.IGNORECASE)),
    ("weekly", "Weekly", re.compile(r"Weekly\s+Limit\s+Remaining", re.IGNORECASE)),
]

# ANSI / terminal escape sequence patterns.
_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_DCS_APC_PM_RE = re.compile(r"\x1b[PX^_][^\x1b]*\x1b\\")
_SGR_RE = re.compile(r"\x1b\[[0-9;:]*m")
_CSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_ESC_2BYTE_RE = re.compile(r"\x1b[()#][0-9A-Za-z]|\x1b[@-Z\\-_]")
_BARE_CSI_RE = re.compile(r"(?:^|\s)\[[?>=<]?[0-9;:$]*[a-zA-Z]")

_PERCENT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*%")
_REFRESH_RE = re.compile(r"Refreshes\s+in\s+([^\n\r]+)", re.IGNORECASE)
_DURATION_PART_RE = re.compile(r"(\d+)\s*([dhms])", re.IGNORECASE)
_QUOTA_AVAILABLE_RE = re.compile(r"Quota\s+available", re.IGNORECASE)

# Interactive TUI state patterns.
_TRUST_DIALOG_RE = re.compile(r"Do\s+you\s+trust\s+the\s+contents", re.IGNORECASE)
_BANNER_DISMISS_RE = re.compile(r"esc\s+to\s+dismiss", re.IGNORECASE)
_HEADER_VERSION_RE = re.compile(r"Antigravity\s+CLI\s+v?\d+(?:\.\d+)+", re.IGNORECASE)
_SHORTCUTS_HINT_RE = re.compile(r"\?\s+for\s+shortcuts", re.IGNORECASE)
_SIGNING_IN_RE = re.compile(r"Signing\s+in\.\.\.", re.IGNORECASE)
_RULE_LINE = r"[ \t]*[─━═\-]{5,}[^\n]*"
_PROMPT_BETWEEN_RULES_RE = re.compile(
    rf"{_RULE_LINE}\n(?:[^\n]*\n){{0,4}}[ \t]*>(?:[ \t]*\n|[ \t]+[^\n]*\n)(?:[^\n]*\n){{0,4}}{_RULE_LINE}"
)

# Privacy guard patterns: never emit account emails or plan tier labels into the public feed.
_PRIVATE_FEED_RE = re.compile(
    r"(?:\(\s*Google\s+AI[^)]*\)|Google\s+AI\s+(?:Pro|Ultra|Plus|Standard|Free)|Account\s*:|[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})",
    re.IGNORECASE,
)


def strip_escapes(text: str) -> str:
    """Strip OSC/DCS/CSI/ESC sequences while preserving line structure for TUI output."""
    text = _OSC_RE.sub("", text)
    text = _DCS_APC_PM_RE.sub("", text)
    text = _SGR_RE.sub("", text)
    text = _CSI_RE.sub("\n", text)
    text = _ESC_2BYTE_RE.sub("\n", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text


def contains_private_feed_data(text: str) -> bool:
    """Return True if text contains account emails, Account: labels, or plan tier like (Google AI Pro)."""
    return bool(_PRIVATE_FEED_RE.search(text) or "@" in text)


def find_trust_dialog_end(raw_text: str, after_pos: int = 0) -> int | None:
    """Return end index in stripped text if 'Do you trust the contents' appears at or after after_pos."""
    stripped = strip_escapes(raw_text)
    if after_pos >= len(stripped):
        return None
    m = _TRUST_DIALOG_RE.search(stripped, after_pos)
    return m.end() if m else None


def has_dismissible_banner(raw_text: str, after_pos: int = 0) -> bool:
    """Return True if a dismissible startup banner ('esc to dismiss') appears at or after after_pos."""
    stripped = strip_escapes(raw_text)
    if after_pos >= len(stripped):
        return False
    return _BANNER_DISMISS_RE.search(stripped, after_pos) is not None


def is_prompt_ready(raw_text: str) -> bool:
    """Return True once 'Antigravity CLI <ver>' and the ruled '>' prompt + '? for shortcuts' have rendered."""
    stripped = strip_escapes(raw_text)
    header_matches = list(_HEADER_VERSION_RE.finditer(stripped))
    if not header_matches:
        return False
    after_header = stripped[header_matches[-1].end():]

    prompt_matches = list(_PROMPT_BETWEEN_RULES_RE.finditer(after_header))
    if not prompt_matches:
        return False
    after_prompt = after_header[prompt_matches[-1].end():]

    if not _SHORTCUTS_HINT_RE.search(after_prompt):
        return False
    if _TRUST_DIALOG_RE.search(after_prompt):
        return False
    if _SIGNING_IN_RE.search(after_prompt):
        return False
    return True


def has_panel_header(raw_text: str, after_pos: int = 0) -> bool:
    """Return True if 'Models & Quota' appears in stripped text at or after after_pos."""
    stripped = strip_escapes(raw_text)
    if after_pos >= len(stripped):
        return False
    return stripped.find("Models & Quota", after_pos) != -1


def _write_debug_dump(raw_bytes: bytes, dump_path: str | None = None) -> Path | None:
    """Write raw captured PTY bytes (escape sequences intact) when debug dump path is configured."""
    target = dump_path if dump_path is not None else os.environ.get(DEBUG_DUMP_ENV, "")
    target = target.strip()
    if not target:
        return None
    path = Path(target).expanduser()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw_bytes)
        return path
    except OSError as exc:
        sys.stderr.write(f"antigravity collector warning: failed to write debug dump to {path}: {exc}\n")
        return None


def _answer_terminal_queries(
    buf: bytearray,
    scan_pos: int,
    writer: int | Callable[[bytes], None],
) -> int:
    """Inspect newly appended PTY bytes for terminal queries and reply to them."""
    # Back up slightly so queries split across chunk boundaries are still caught.
    start = max(0, scan_pos - 8)
    window = bytes(buf[start:])
    new_pos = len(buf)

    for needle, reply in (
        (b"\x1b[6n", b"\x1b[1;1R"),
        (b"\x1b[>c", b"\x1b[>0;276;0c"),
        (b"\x1b[c", b"\x1b[?1;2c"),
    ):
        idx = 0
        while True:
            found = window.find(needle, idx)
            if found == -1:
                break
            abs_end = start + found + len(needle)
            if abs_end > scan_pos:
                try:
                    if isinstance(writer, int):
                        os.write(writer, reply)
                    else:
                        writer(reply)
                except OSError:
                    pass
            idx = found + len(needle)

    return new_pos


def _panel_complete(raw_text: str) -> bool:
    """Return True once the last 'Models & Quota' panel appears complete."""
    stripped = strip_escapes(raw_text)
    pos = stripped.rfind("Models & Quota")
    if pos == -1:
        return False
    panel = stripped[pos:]
    if not GROUP_SPECS[0][2].search(panel) or not GROUP_SPECS[1][2].search(panel):
        return False
    # Expect at least 4 percentage lines and 4 valid status lines.
    percents = _PERCENT_RE.findall(panel)
    if len(percents) < 4:
        return False
    valid_refreshes = sum(
        1 for m in _REFRESH_RE.finditer(panel) if _parse_refresh_delta(m.group(1)) is not None
    )
    statuses = valid_refreshes + len(_QUOTA_AVAILABLE_RE.findall(panel))
    return statuses >= 4


def _drive_usage_capture(
    read_chunk: Callable[[float], bytes | None],
    write_bytes: Callable[[bytes], None],
    raw_buf: bytearray,
    *,
    now_fn: Callable[[], float] = time.monotonic,
    overall_timeout: float = DEFAULT_OVERALL_TIMEOUT,
    ready_timeout: float = DEFAULT_READY_TIMEOUT,
    attempt_timeout: float = DEFAULT_ATTEMPT_TIMEOUT,
    max_attempts: int = DEFAULT_MAX_USAGE_ATTEMPTS,
    trust_settle: float = 0.3,
    trust_cooldown: float = 3.0,
    ready_settle: float = 1.0,
    banner_settle: float = 0.5,
    ready_max_settle: float = 3.0,
    esc_wait: float = 1.0,
    usage_enter_wait: float = 1.0,
    retry_esc_wait: float = 0.5,
    retry_clear_wait: float = 0.3,
    panel_settle: float = 0.5,
    panel_grace: float = 5.0,
) -> str:
    """Drive the interactive agy TUI session: accept trust dialog if shown, wait for prompt,
    dismiss startup banner with ESC, and send /usage + Enter with retries."""
    scan_pos = 0
    trust_handled_pos = 0
    last_trust_enter_at: float | None = None
    eof = False

    def _should_accept_trust(text: str, now: float) -> bool:
        if is_prompt_ready(text):
            return False
        if last_trust_enter_at is not None and (now - last_trust_enter_at) < trust_cooldown:
            return False
        return find_trust_dialog_end(text, after_pos=trust_handled_pos) is not None

    def read_until(
        deadline: float,
        stop_fn: Callable[[str, float], bool] | None = None,
        quiet_after_stop: float = 0.0,
        handle_trust: bool = False,
    ) -> None:
        nonlocal scan_pos, trust_handled_pos, last_trust_enter_at, eof
        last_read = now_fn()
        stopped_at: float | None = None

        # Handle a trust dialog that may have already been buffered before this wait began.
        if handle_trust and not eof and raw_buf:
            now = now_fn()
            initial_text = raw_buf.decode("utf-8", errors="replace")
            if _should_accept_trust(initial_text, now):
                if trust_settle > 0:
                    read_until(min(deadline, now + trust_settle), handle_trust=False)
                if not eof:
                    write_bytes(b"\r")
                    trust_handled_pos = len(strip_escapes(raw_buf.decode("utf-8", errors="replace")))
                    last_trust_enter_at = now_fn()
                    last_read = last_trust_enter_at

        while not eof:
            now = now_fn()
            if now >= deadline:
                break
            if stopped_at is not None:
                if (now - last_read) >= quiet_after_stop or (now - stopped_at) >= max(quiet_after_stop * 3.0, 1.5):
                    break

            timeout = min(0.15, max(0.01, deadline - now))
            chunk = read_chunk(timeout)
            if chunk is None:
                eof = True
                break
            if chunk:
                raw_buf.extend(chunk)
                last_read = now_fn()
                scan_pos = _answer_terminal_queries(raw_buf, scan_pos, write_bytes)
                text = raw_buf.decode("utf-8", errors="replace")

                if handle_trust and _should_accept_trust(text, last_read):
                    if trust_settle > 0:
                        read_until(min(deadline, last_read + trust_settle), handle_trust=False)
                    if not eof:
                        write_bytes(b"\r")
                        trust_handled_pos = len(strip_escapes(raw_buf.decode("utf-8", errors="replace")))
                        last_trust_enter_at = now_fn()
                        last_read = last_trust_enter_at
                    continue

                if stop_fn is not None and stopped_at is None:
                    if stop_fn(text, 0.0):
                        stopped_at = last_read
                        if quiet_after_stop <= 0:
                            break
            else:
                now = now_fn()
                if stopped_at is not None:
                    if (now - last_read) >= quiet_after_stop or (now - stopped_at) >= max(quiet_after_stop * 3.0, 1.5):
                        break
                elif stop_fn is not None:
                    text = raw_buf.decode("utf-8", errors="replace")
                    if stop_fn(text, now - last_read):
                        break

    start_time = now_fn()
    overall_deadline = start_time + overall_timeout
    ready_deadline = min(overall_deadline, start_time + ready_timeout)

    prompt_seen_at: float | None = None

    def prompt_ready_check(text: str, quiet: float = 0.0) -> bool:
        nonlocal prompt_seen_at
        if not is_prompt_ready(text):
            return False
        now = now_fn()
        if prompt_seen_at is None:
            prompt_seen_at = now
        # Give any startup banner ("esc to dismiss") a moment to finish rendering before sending ESC.
        if has_dismissible_banner(text) and quiet >= banner_settle:
            return True
        if quiet >= ready_settle:
            return True
        if (now - prompt_seen_at) >= ready_max_settle:
            return True
        return False

    # 1. Wait for header ("Antigravity CLI <ver>") and input prompt (">" between rules, "? for shortcuts").
    read_until(ready_deadline, stop_fn=prompt_ready_check, handle_trust=True)

    # 2. Send ESC once to dismiss any startup banner, then wait ~1s.
    if not eof and now_fn() < overall_deadline:
        write_bytes(b"\x1b")
        read_until(min(overall_deadline, now_fn() + esc_wait), handle_trust=True)

    # 3. Send /usage, wait ~1s, press Enter (\r), retrying up to max_attempts if panel does not appear.
    for attempt in range(1, max(1, max_attempts) + 1):
        if eof or now_fn() >= overall_deadline:
            break

        if attempt > 1:
            # Dismiss any open autocomplete/overlay and clear leftover input before retrying.
            write_bytes(b"\x1b")
            read_until(min(overall_deadline, now_fn() + retry_esc_wait), handle_trust=True)
            if eof or now_fn() >= overall_deadline:
                break
            write_bytes(b"\x15")
            read_until(min(overall_deadline, now_fn() + retry_clear_wait), handle_trust=True)
            if eof or now_fn() >= overall_deadline:
                break

        attempt_start_pos = len(strip_escapes(raw_buf.decode("utf-8", errors="replace")))

        write_bytes(b"/usage")
        read_until(min(overall_deadline, now_fn() + usage_enter_wait), handle_trust=True)
        if eof or now_fn() >= overall_deadline:
            break

        write_bytes(b"\r")

        attempt_deadline = min(overall_deadline, now_fn() + attempt_timeout)
        read_until(
            attempt_deadline,
            stop_fn=lambda text, _quiet=0.0: _panel_complete(text),
            quiet_after_stop=panel_settle,
            handle_trust=True,
        )

        current_text = raw_buf.decode("utf-8", errors="replace")
        if _panel_complete(current_text):
            break

        # If "Models & Quota" started appearing near the attempt deadline, give it a brief grace period.
        if (
            not eof
            and has_panel_header(current_text, after_pos=attempt_start_pos)
            and now_fn() < overall_deadline
        ):
            grace_deadline = min(overall_deadline, now_fn() + panel_grace)
            read_until(
                grace_deadline,
                stop_fn=lambda text, _quiet=0.0: _panel_complete(text),
                quiet_after_stop=panel_settle,
            )
            if _panel_complete(raw_buf.decode("utf-8", errors="replace")):
                break

    return raw_buf.decode("utf-8", errors="replace")


def capture_agy_usage(
    agy_bin: str = DEFAULT_AGY_BIN,
    overall_timeout: float = DEFAULT_OVERALL_TIMEOUT,
    attempt_timeout: float = DEFAULT_ATTEMPT_TIMEOUT,
    max_attempts: int = DEFAULT_MAX_USAGE_ATTEMPTS,
    cwd: str | None = None,
    debug_dump_path: str | None = None,
) -> str:
    """Spawn agy in a 50x140 PTY with cwd=$HOME, send /usage, capture output, and SIGKILL the process group."""
    if not os.path.exists(agy_bin):
        raise RuntimeError(f"agy binary not found at {agy_bin}")

    spawn_cwd = cwd if cwd is not None else (os.environ.get("HOME") or os.path.expanduser("~"))

    pid, master_fd = pty.fork()
    if pid == 0:
        if spawn_cwd:
            try:
                os.chdir(spawn_cwd)
            except OSError:
                pass
        os.environ["TERM"] = "xterm-256color"
        os.environ["COLORTERM"] = "truecolor"
        os.environ["COLUMNS"] = "140"
        os.environ["LINES"] = "50"
        os.execv(agy_bin, [agy_bin])
        os._exit(127)

    raw_buf = bytearray()

    def read_chunk(timeout: float) -> bytes | None:
        try:
            ready, _, _ = select.select([master_fd], [], [], timeout)
        except (InterruptedError, ValueError):
            return b""
        if not ready:
            return b""
        try:
            chunk = os.read(master_fd, 4096)
        except OSError as exc:
            if exc.errno == errno.EIO:
                return None
            raise
        if not chunk:
            return None
        return chunk

    def write_bytes(data: bytes) -> None:
        try:
            os.write(master_fd, data)
        except OSError:
            pass

    try:
        # Set 50 rows x 140 cols winsize.
        winsize = struct.pack("HHHH", 50, 140, 0, 0)
        fcntl.ioctl(master_fd, termios.TIOCSWINSZ, winsize)
        try:
            os.killpg(pid, signal.SIGWINCH)
        except OSError:
            pass

        return _drive_usage_capture(
            read_chunk,
            write_bytes,
            raw_buf,
            overall_timeout=overall_timeout,
            attempt_timeout=attempt_timeout,
            max_attempts=max_attempts,
        )
    finally:
        try:
            os.killpg(pid, signal.SIGKILL)
        except OSError:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        try:
            os.close(master_fd)
        except OSError:
            pass
        try:
            os.waitpid(pid, 0)
        except OSError:
            pass
        _write_debug_dump(bytes(raw_buf), dump_path=debug_dump_path)


def _parse_models_line(section: str, group_id: str) -> list[str]:
    """Extract models from 'Models within this group: ...', falling back if truncated."""
    m = re.search(r"Models\s+within\s+this\s+group:\s*([^\n]+)", section, re.IGNORECASE)
    if not m:
        return list(DEFAULT_MODELS[group_id])
    full_line = m.group(0).strip()
    raw_list = m.group(1).strip()
    if not raw_list:
        return list(DEFAULT_MODELS[group_id])
    if contains_private_feed_data(raw_list):
        return list(DEFAULT_MODELS[group_id])

    # Detect ellipsis or hard right-edge column truncation (e.g. "... , O" at col 140).
    if raw_list.endswith("...") or raw_list.endswith("…") or raw_list.endswith(","):
        return list(DEFAULT_MODELS[group_id])
    if raw_list.count("(") != raw_list.count(")"):
        return list(DEFAULT_MODELS[group_id])

    items = [part.strip() for part in raw_list.split(",") if part.strip()]
    if not items:
        return list(DEFAULT_MODELS[group_id])
    if len(items[-1]) <= 2 or len(full_line) >= 135:
        return list(DEFAULT_MODELS[group_id])
    return items


def _round_to_minute_utc(timestamp: dt.datetime) -> str:
    """Round a UTC datetime to the nearest minute and format as ISO-8601 Z."""
    utc_dt = timestamp.astimezone(dt.timezone.utc)
    seconds = utc_dt.second + utc_dt.microsecond / 1_000_000.0
    base = utc_dt.replace(second=0, microsecond=0)
    if seconds >= 30.0:
        base += dt.timedelta(minutes=1)
    return base.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_refresh_delta(text: str) -> dt.timedelta | None:
    """Parse '6d 21h 26m' / '2h 26m' / '45m' / '<1m' into a timedelta."""
    parts = _DURATION_PART_RE.findall(text)
    if not parts:
        if "<1m" in text.replace(" ", "").lower():
            return dt.timedelta(minutes=1)
        return None
    days = hours = minutes = seconds = 0
    for amount_str, unit in parts:
        amount = int(amount_str)
        u = unit.lower()
        if u == "d":
            days += amount
        elif u == "h":
            hours += amount
        elif u == "m":
            minutes += amount
        elif u == "s":
            seconds += amount
    return dt.timedelta(days=days, hours=hours, minutes=minutes, seconds=seconds)


def _clean_number(value: float) -> int | float:
    rounded = round(value, 2)
    if rounded == int(rounded):
        return int(rounded)
    return rounded


def _parse_window_block(block: str, window_id: str, label: str, now_utc: dt.datetime) -> dict[str, Any]:
    pct_match = _PERCENT_RE.search(block)
    if not pct_match:
        raise ValueError(f"Missing remaining percentage for window {window_id}")
    remaining = float(pct_match.group(1))
    if not (0.0 <= remaining <= 100.0):
        raise ValueError(f"Out-of-range percentage {remaining} for window {window_id}")

    # Check whichever status appears first after the percentage.
    after_pct = block[pct_match.end():]
    refresh_match = _REFRESH_RE.search(after_pct)
    avail_match = _QUOTA_AVAILABLE_RE.search(after_pct)

    resets_at: str | None
    if avail_match and (not refresh_match or avail_match.start() < refresh_match.start()):
        resets_at = None
    elif refresh_match:
        delta = _parse_refresh_delta(refresh_match.group(1))
        if delta is None:
            raise ValueError(f"Could not parse refresh duration in: {refresh_match.group(0)!r}")
        resets_at = _round_to_minute_utc(now_utc + delta)
    else:
        raise ValueError(f"Missing refresh time or 'Quota available' for window {window_id}")

    return {
        "id": window_id,
        "label": label,
        "remainingPercent": _clean_number(remaining),
        "resetsAt": resets_at,
    }


def _parse_group_section(section: str, group_id: str, group_name: str, now_utc: dt.datetime) -> dict[str, Any]:
    models = _parse_models_line(section, group_id)

    # Locate all window headings within this group section in order of appearance.
    found_headings: list[tuple[int, int, str, str]] = []
    for window_id, label, pattern in WINDOW_SPECS:
        matches = list(pattern.finditer(section))
        if not matches:
            raise ValueError(f"Missing {window_id} window in group {group_id}")
        # Use the last occurrence if a redraw duplicated part of the heading.
        m = matches[-1]
        found_headings.append((m.start(), m.end(), window_id, label))

    found_headings.sort(key=lambda item: item[0])

    parsed_by_id: dict[str, dict[str, Any]] = {}
    for idx, (_start, end, window_id, label) in enumerate(found_headings):
        next_start = found_headings[idx + 1][0] if idx + 1 < len(found_headings) else len(section)
        block = section[end:next_start]
        parsed_by_id[window_id] = _parse_window_block(block, window_id, label, now_utc)

    # Emit windows in canonical order: five_hour, weekly.
    ordered_windows = [parsed_by_id["five_hour"], parsed_by_id["weekly"]]
    return {
        "id": group_id,
        "name": group_name,
        "models": models,
        "windows": ordered_windows,
    }


def parse_usage_output(raw_text: str, now: dt.datetime | None = None) -> dict[str, Any]:
    """Parse the LAST 'Models & Quota' panel into the version-1 feed dict."""
    now_utc = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    stripped = strip_escapes(raw_text)

    panel_idx = stripped.rfind("Models & Quota")
    if panel_idx == -1:
        raise ValueError("Could not find 'Models & Quota' panel in output")
    panel = stripped[panel_idx:]

    # Trim panel at footer explanation / key hints if present.
    footer_match = re.search(r"Within\s+each\s+group|↑/↓", panel)
    if footer_match:
        panel = panel[:footer_match.start()]

    # Locate both group headers inside the final panel.
    group_positions: list[tuple[int, int, str, str]] = []
    for group_id, group_name, pattern in GROUP_SPECS:
        matches = list(pattern.finditer(panel))
        if not matches:
            raise ValueError(f"Missing group header for {group_id}")
        m = matches[-1]
        group_positions.append((m.start(), m.end(), group_id, group_name))

    group_positions.sort(key=lambda item: item[0])

    parsed_groups_by_id: dict[str, dict[str, Any]] = {}
    for idx, (_start, end, group_id, group_name) in enumerate(group_positions):
        next_start = group_positions[idx + 1][0] if idx + 1 < len(group_positions) else len(panel)
        section = panel[end:next_start]
        parsed_groups_by_id[group_id] = _parse_group_section(section, group_id, group_name, now_utc)

    groups = [parsed_groups_by_id["gemini"], parsed_groups_by_id["claude_gpt"]]
    payload = {
        "version": 1,
        "fetchedAt": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "groups": groups,
    }
    validate_feed(payload)
    return payload


def validate_feed(payload: dict[str, Any]) -> None:
    """Validate feed invariants before writing or publishing."""
    if not isinstance(payload, dict) or set(payload.keys()) != {"version", "fetchedAt", "groups"}:
        raise ValueError(f"Unexpected feed top-level keys: {set(payload.keys()) if isinstance(payload, dict) else type(payload)}")
    if payload.get("version") != 1:
        raise ValueError("Invalid feed version")
    if not isinstance(payload.get("fetchedAt"), str) or not payload["fetchedAt"]:
        raise ValueError("Missing fetchedAt")

    groups = payload.get("groups")
    if not isinstance(groups, list) or len(groups) != 2:
        raise ValueError("Expected exactly 2 groups")

    seen_groups = {g.get("id") for g in groups if isinstance(g, dict)}
    if seen_groups != {"gemini", "claude_gpt"}:
        raise ValueError(f"Unexpected group ids: {seen_groups}")

    for group in groups:
        if not isinstance(group, dict) or set(group.keys()) != {"id", "name", "models", "windows"}:
            raise ValueError(f"Unexpected group keys in {group!r}")
        models = group.get("models")
        if not isinstance(models, list) or not models or not all(isinstance(m, str) and m.strip() for m in models):
            raise ValueError(f"Invalid models list in group {group.get('id')}")
        windows = group.get("windows")
        if not isinstance(windows, list) or len(windows) != 2:
            raise ValueError(f"Expected 2 windows in group {group.get('id')}")
        seen_windows = {w.get("id") for w in windows if isinstance(w, dict)}
        if seen_windows != {"five_hour", "weekly"}:
            raise ValueError(f"Unexpected window ids in {group.get('id')}: {seen_windows}")
        for window in windows:
            if not isinstance(window, dict) or set(window.keys()) != {"id", "label", "remainingPercent", "resetsAt"}:
                raise ValueError(f"Unexpected window keys in {group.get('id')}: {window!r}")
            pct = window.get("remainingPercent")
            if isinstance(pct, bool) or not isinstance(pct, (int, float)) or not (0 <= pct <= 100):
                raise ValueError(f"Invalid remainingPercent: {pct}")

    serialized = format_feed_json(payload)
    if contains_private_feed_data(serialized):
        raise ValueError("Feed payload must not contain account email or plan tier information")


def format_feed_json(payload: dict[str, Any]) -> str:
    """Serialize feed JSON compactly while preserving key order."""
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False)


def _parse_iso_utc(value: str) -> dt.datetime | None:
    try:
        if value.endswith("Z"):
            value = value[:-1] + "+00:00"
        parsed = dt.datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(dt.timezone.utc)
    except ValueError:
        return None


def should_skip_publish(
    existing_json_text: str | None,
    new_payload: dict[str, Any],
    now: dt.datetime | None = None,
) -> bool:
    """Skip publish when content (ignoring fetchedAt) is unchanged and existing feed < 30m old."""
    if not existing_json_text:
        return False
    try:
        existing = json.loads(existing_json_text)
    except json.JSONDecodeError:
        return False
    if not isinstance(existing, dict):
        return False

    if existing.get("version") != new_payload.get("version"):
        return False
    if existing.get("groups") != new_payload.get("groups"):
        return False

    prev_fetched = existing.get("fetchedAt")
    if not isinstance(prev_fetched, str):
        return False
    prev_dt = _parse_iso_utc(prev_fetched)
    if prev_dt is None:
        return False

    now_utc = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    age = (now_utc - prev_dt).total_seconds()
    return 0 <= age < SKIP_FRESH_SECONDS


def _run_git(args: list[str], cwd: str | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if check and result.returncode != 0:
        # Avoid echoing raw remote URLs or credentials if anything failed.
        msg = (result.stderr or result.stdout or "").strip()
        msg = re.sub(r"https?://[^@\s]+@", "https://***@", msg)
        raise RuntimeError(f"git {' '.join(args[:2])} failed (exit {result.returncode}): {msg}")
    return result


def ensure_feed_repo(feed_dir: str, remote_url: str = DEFAULT_REMOTE_URL) -> Path:
    """Ensure a standalone clone/repo exists at feed_dir on branch antigravity-data."""
    repo_path = Path(feed_dir)
    if (repo_path / ".git").exists():
        # Make sure we are on the feed branch.
        branch = _run_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=str(repo_path), check=False)
        if branch.returncode != 0 or branch.stdout.strip() != FEED_BRANCH:
            checkout = _run_git(["checkout", FEED_BRANCH], cwd=str(repo_path), check=False)
            if checkout.returncode != 0:
                _run_git(["checkout", "--orphan", FEED_BRANCH], cwd=str(repo_path))
        return repo_path

    repo_path.parent.mkdir(parents=True, exist_ok=True)
    ls = _run_git(["ls-remote", "--heads", remote_url, FEED_BRANCH], check=False)
    if ls.returncode == 0 and ls.stdout.strip():
        _run_git(["clone", "--branch", FEED_BRANCH, "--single-branch", remote_url, str(repo_path)])
    else:
        repo_path.mkdir(parents=True, exist_ok=True)
        _run_git(["init"], cwd=str(repo_path))
        _run_git(["checkout", "--orphan", FEED_BRANCH], cwd=str(repo_path))
        _run_git(["remote", "add", "origin", remote_url], cwd=str(repo_path))
    return repo_path


def publish_feed(
    payload: dict[str, Any],
    feed_dir: str = DEFAULT_FEED_DIR,
    remote_url: str = DEFAULT_REMOTE_URL,
    now: dt.datetime | None = None,
) -> bool:
    """Write antigravity.json + README.md and force-push a single commit to antigravity-data.

    Returns True if published, False if skipped (unchanged and fresh).
    """
    validate_feed(payload)
    repo_path = ensure_feed_repo(feed_dir, remote_url=remote_url)
    feed_file = repo_path / FEED_FILENAME
    readme_file = repo_path / "README.md"

    existing_text = feed_file.read_text(encoding="utf-8") if feed_file.exists() else None
    if should_skip_publish(existing_text, payload, now=now):
        return False

    feed_file.write_text(format_feed_json(payload) + "\n", encoding="utf-8")
    readme_file.write_text(README_LINE, encoding="utf-8")

    _run_git(["add", FEED_FILENAME, "README.md"], cwd=str(repo_path))

    has_head = _run_git(["rev-parse", "--verify", "HEAD"], cwd=str(repo_path), check=False).returncode == 0
    if not has_head:
        _run_git(["commit", "-m", "Update antigravity.json"], cwd=str(repo_path))
    else:
        count_proc = _run_git(["rev-list", "--count", "HEAD"], cwd=str(repo_path))
        commit_count = int(count_proc.stdout.strip() or "0")
        if commit_count == 1:
            _run_git(["commit", "--amend", "--no-edit", "--date=now"], cwd=str(repo_path))
        else:
            # Squash back down to a single orphan commit.
            _run_git(["checkout", "--orphan", "_antigravity_tmp"], cwd=str(repo_path))
            _run_git(["add", FEED_FILENAME, "README.md"], cwd=str(repo_path))
            _run_git(["commit", "-m", "Update antigravity.json"], cwd=str(repo_path))
            _run_git(["branch", "-M", "_antigravity_tmp", FEED_BRANCH], cwd=str(repo_path))

    _run_git(["push", "--force", "origin", FEED_BRANCH], cwd=str(repo_path))
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Collect Antigravity quota usage into Token Maxx JSON feed.")
    parser.add_argument("--selftest", metavar="FILE", help="Parse a captured usage text file instead of running agy.")
    parser.add_argument("--out", metavar="PATH", help="Write JSON output to PATH instead of stdout.")
    parser.add_argument("--publish", action="store_true", help="Publish feed to the antigravity-data branch.")
    parser.add_argument("--feed-dir", default=DEFAULT_FEED_DIR, help=argparse.SUPPRESS)
    parser.add_argument("--remote-url", default=DEFAULT_REMOTE_URL, help=argparse.SUPPRESS)
    parser.add_argument("--agy-bin", default=DEFAULT_AGY_BIN, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    try:
        if args.selftest:
            raw_text = Path(args.selftest).read_text(encoding="utf-8", errors="replace")
        else:
            raw_text = capture_agy_usage(agy_bin=args.agy_bin)

        now_utc = dt.datetime.now(dt.timezone.utc)
        payload = parse_usage_output(raw_text, now=now_utc)
        serialized = format_feed_json(payload)

        if args.out:
            Path(args.out).write_text(serialized + "\n", encoding="utf-8")
        elif not args.publish:
            sys.stdout.write(serialized + "\n")

        if args.publish:
            published = publish_feed(
                payload,
                feed_dir=args.feed_dir,
                remote_url=args.remote_url,
                now=now_utc,
            )
            ts = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
            status = "published" if published else "skipped (unchanged and <30m old)"
            sys.stdout.write(f"[{ts}] antigravity collector: {status}\n")
        return 0
    except Exception as exc:
        ts = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        sys.stderr.write(f"[{ts}] antigravity collector error: {exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
