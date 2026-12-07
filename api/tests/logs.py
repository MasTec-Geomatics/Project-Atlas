"""A stand-in for a module's structlog logger, so tests can read what it logged."""

from typing import Any


class RecordingLogger:
    """Record every event logged through it, with the values bound to it.

    ``bind`` returns a logger that adds its values to every event and records into the
    same list, the way a structlog bound logger does.

    Attributes:
        records: Every logged event: its name, level, values, and whether it carried
            the exception being handled.
    """

    def __init__(self, records: list[dict[str, Any]] | None = None, **bound: Any) -> None:
        self.records: list[dict[str, Any]] = [] if records is None else records
        self._bound = bound

    def bind(self, **values: Any) -> RecordingLogger:
        """Return a logger that adds ``values`` to every event."""
        return RecordingLogger(self.records, **self._bound, **values)

    def _record(self, level: str, event: str, *, exc_info: bool, **values: Any) -> None:
        self.records.append(
            {"event": event, "level": level, "exc_info": exc_info, **self._bound, **values}
        )

    def debug(self, event: str, **values: Any) -> None:
        """Record a debug event."""
        self._record("debug", event, exc_info=False, **values)

    def info(self, event: str, **values: Any) -> None:
        """Record an info event."""
        self._record("info", event, exc_info=False, **values)

    def warning(self, event: str, **values: Any) -> None:
        """Record a warning event."""
        self._record("warning", event, exc_info=False, **values)

    def error(self, event: str, **values: Any) -> None:
        """Record an error event."""
        self._record("error", event, exc_info=False, **values)

    def exception(self, event: str, **values: Any) -> None:
        """Record an error event with the exception being handled."""
        self._record("error", event, exc_info=True, **values)

    def events(self) -> list[str]:
        """Return the name of every recorded event, in order."""
        return [record["event"] for record in self.records]

    def find(self, event: str) -> dict[str, Any]:
        """Return the one recorded event with this name."""
        [record] = [record for record in self.records if record["event"] == event]
        return record
