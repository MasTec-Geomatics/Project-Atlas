"""Tests for the API's logging setup.

Each test starts the API in its own Python process with the environment it needs, logs one
message at each level, and checks what reached stderr and the JSON log file. A separate
process gives every test a fresh logging setup, the same way the API gets one when it starts.
"""

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

API_DIR = Path(__file__).resolve().parents[1]
LOG_FILE_NAME = "atlas-api.log.jsonl"
ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;]*m")

# Runs in the child process: importing src.app sets up logging, then main() logs one
# message at each level. Logging from a function puts "main" in the call-site details.
CHILD_CODE = """
import structlog

import src.app

def main():
    log = structlog.get_logger("tests.child")
    log.debug("debug_event")
    log.info("info_event")
    log.warning("warning_event")
    log.error("error_event")

main()
"""


def start_api(log_dir: Path, **env: str) -> subprocess.CompletedProcess[str]:
    """Start the API in a new Python process with these environment values and log once per level.

    ``LOG_LEVEL`` is set to an empty string unless the test gives it, so a value from
    ``.env`` or CI can't override the level that ``APP_ENV`` picks. ``NO_COLOR`` is removed
    when the test sets ``FORCE_COLOR``, so the two can't conflict.

    Args:
        log_dir: Folder for the JSON log file.
        **env: Environment values to set for this run, such as ``APP_ENV``.

    Returns:
        The finished process, with its stderr captured as text.
    """
    child_env = os.environ | {"LOG_DIR": str(log_dir), "LOG_LEVEL": ""} | env
    if "FORCE_COLOR" in env:
        child_env.pop("NO_COLOR", None)
    return subprocess.run(  # noqa: S603  # runs this test's own fixed code with this Python
        [sys.executable, "-c", CHILD_CODE],
        cwd=API_DIR,
        env=child_env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def file_records(log_dir: Path) -> list[dict[str, Any]]:
    """Return every line of the JSON log file, parsed.

    Args:
        log_dir: Folder the API wrote the log file to.

    Returns:
        One dict per log line, in the order they were written.
    """
    lines = (log_dir / LOG_FILE_NAME).read_text().splitlines()
    return [json.loads(line) for line in lines]


def file_events(log_dir: Path) -> list[str]:
    """Return the ``event`` of every line in the JSON log file.

    Args:
        log_dir: Folder the API wrote the log file to.

    Returns:
        The event names, in the order they were written.
    """
    return [record["event"] for record in file_records(log_dir)]


def test_unknown_app_env_stops_startup(tmp_path: Path) -> None:
    """An ``APP_ENV`` other than development or production stops the API from starting."""
    result = start_api(tmp_path, APP_ENV="staging")

    assert result.returncode != 0
    assert "APP_ENV" in result.stderr


def test_development_logs_debug_to_stderr(tmp_path: Path) -> None:
    """In development, stderr shows every level from debug up."""
    result = start_api(tmp_path, APP_ENV="development")

    assert result.returncode == 0, result.stderr
    for event in ("debug_event", "info_event", "warning_event", "error_event"):
        assert event in result.stderr


def test_development_logs_debug_to_file(tmp_path: Path) -> None:
    """In development, the JSON log file gets every level from debug up."""
    result = start_api(tmp_path, APP_ENV="development")

    assert result.returncode == 0, result.stderr
    events = file_events(tmp_path)
    for event in ("debug_event", "info_event", "warning_event", "error_event"):
        assert event in events


def test_production_stderr_shows_warnings_and_errors_only(tmp_path: Path) -> None:
    """In production, stderr shows warnings and errors, but not debug or info."""
    result = start_api(tmp_path, APP_ENV="production")

    assert result.returncode == 0, result.stderr
    assert "debug_event" not in result.stderr
    assert "info_event" not in result.stderr
    assert "warning_event" in result.stderr
    assert "error_event" in result.stderr


def test_production_file_keeps_info_and_up(tmp_path: Path) -> None:
    """In production, the JSON log file gets info and up, but not debug."""
    result = start_api(tmp_path, APP_ENV="production")

    assert result.returncode == 0, result.stderr
    events = file_events(tmp_path)
    assert "debug_event" not in events
    for event in ("info_event", "warning_event", "error_event"):
        assert event in events


def test_log_level_overrides_app_env(tmp_path: Path) -> None:
    """``LOG_LEVEL`` replaces the level that ``APP_ENV`` would pick."""
    result = start_api(tmp_path, APP_ENV="production", LOG_LEVEL="DEBUG")

    assert result.returncode == 0, result.stderr
    assert "debug_event" in file_events(tmp_path)


def test_file_lines_carry_level_utc_time_and_call_site(tmp_path: Path) -> None:
    """Each JSON line has the level, a UTC timestamp, the logger name, function, and line."""
    result = start_api(tmp_path, APP_ENV="development")

    assert result.returncode == 0, result.stderr
    warning = next(r for r in file_records(tmp_path) if r["event"] == "warning_event")
    assert warning["level"] == "warning"
    assert warning["timestamp"].endswith("Z")
    assert warning["logger"] == "tests.child"
    assert warning["func_name"] == "main"
    assert isinstance(warning["lineno"], int)


def test_stderr_line_reads_time_level_location_message(tmp_path: Path) -> None:
    """A stderr line reads ``time | LEVEL | logger:function:line - message``, like Loguru."""
    result = start_api(tmp_path, APP_ENV="development")

    assert result.returncode == 0, result.stderr
    lines = ANSI_ESCAPE.sub("", result.stderr).splitlines()
    line = next(line for line in lines if "warning_event" in line)
    pattern = (
        r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3}Z"  # 2026-12-03 20:05:00.123Z
        r" \| WARNING +"  # level, padded
        r" \| tests\.child:main:\d+"  # logger:function:line
        r" - warning_event"  # message
    )
    assert re.match(pattern, line), line


def test_stderr_is_color_coded(tmp_path: Path) -> None:
    """With colors forced on, stderr lines carry color codes."""
    result = start_api(tmp_path, APP_ENV="development", FORCE_COLOR="1")

    assert result.returncode == 0, result.stderr
    line = next(line for line in result.stderr.splitlines() if "warning_event" in line)
    assert ANSI_ESCAPE.search(line), line
