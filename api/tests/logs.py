"""Read what the app really logged during a test, from pytest's log capture.

The app's structlog loggers hand each event to the standard library's logging, so
pytest's ``caplog`` fixture receives every event the code logged, with its values.
"""

from typing import Any

import pytest


def logged(caplog: pytest.LogCaptureFixture) -> list[dict[str, Any]]:
    """Return every event the app logged during the test, in order.

    Args:
        caplog: pytest's log capture for the test.

    Returns:
        Each event's values: its name under ``event``, its ``level``, the values bound
        to the logger and passed with the event, and ``exc_info`` when it carried the
        exception being handled.
    """
    return [record.msg for record in caplog.records if isinstance(record.msg, dict)]


def events(caplog: pytest.LogCaptureFixture) -> list[str]:
    """Return the name of every event the app logged during the test, in order.

    Args:
        caplog: pytest's log capture for the test.

    Returns:
        The event names.
    """
    return [record["event"] for record in logged(caplog)]


def find(caplog: pytest.LogCaptureFixture, event: str) -> dict[str, Any]:
    """Return the one event with this name the app logged during the test.

    Args:
        caplog: pytest's log capture for the test.
        event: The event's name, such as ``load_failed``.

    Returns:
        The event's values.
    """
    [record] = [record for record in logged(caplog) if record["event"] == event]
    return record
