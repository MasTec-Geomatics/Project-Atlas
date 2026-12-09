import atexit
import copy
import importlib.util
import io
import logging
import logging.config
import logging.handlers
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import TextIO

import structlog
import structlog.tracebacks
from structlog.typing import EventDict, ExceptionRenderer, Processor, WrappedLogger

from src.core.config import AppEnv, LogLevel

LOG_FILE_NAME = "atlas-api.log.jsonl"
LOG_FILE_MAX_BYTES = 10 * 1024 * 1024  # start a new file at 10 MB
LOG_FILE_BACKUP_COUNT = 5  # keep the 5 newest old files

# stderr's level for each APP_ENV. In production the JSON file keeps the full record and
# stderr shows only what needs attention.
STDERR_LEVELS: dict[AppEnv, LogLevel] = {
    "development": "DEBUG",
    "production": "WARNING",
}

RESET = "\x1b[0m"
GREEN = "\x1b[32m"
CYAN = "\x1b[36m"
DIM = "\x1b[2m"
LEVEL_COLORS = {
    "debug": "\x1b[34m",  # blue
    "info": "\x1b[1m",  # bold
    "warning": "\x1b[33;1m",  # bold yellow
    "error": "\x1b[31;1m",  # bold red
    "critical": "\x1b[41;1m",  # bold on red
}

# Keys the stderr line shows in its own columns, or that only structlog uses internally.
# Every other key in the event is printed after the message as key=value.
STDERR_COLUMN_KEYS = {"timestamp", "level", "logger", "func_name", "lineno", "event"}
STDERR_HIDDEN_KEYS = {"_record", "_from_structlog", "exc_info", "exception", "stack_info"}


class StructlogQueueHandler(logging.handlers.QueueHandler):
    """A ``QueueHandler`` that hands records to the queue without formatting them first.

    The standard ``QueueHandler.prepare`` formats each record and replaces its message with
    the result. Records from structlog carry the event as a dict that the handlers behind
    the queue format, so this keeps the record as it is and leaves formatting to them.

    Standard-library records (Uvicorn, SQLAlchemy, httpx) are formatted on the queue's
    background thread, which can't see the values bound with ``structlog.contextvars`` on
    the thread that logged them. Those values are copied onto the record here, while still
    on that thread, and ``ExtraAdder`` adds them to the event.
    """

    def prepare(self, record: logging.LogRecord) -> logging.LogRecord:
        """Return a copy of the record, unformatted, for the queue.

        Args:
            record: The record being logged.

        Returns:
            A shallow copy of the record, so later changes to it don't reach the queue. A
            standard-library record also carries the bound contextvars, except any whose
            name the record already uses.
        """
        record = copy.copy(record)
        if not isinstance(record.msg, dict):
            for key, value in structlog.contextvars.get_contextvars().items():
                record.__dict__.setdefault(key, value)
        return record


def use_colors(stream: TextIO) -> bool:
    """Decide whether stderr gets color codes.

    ``FORCE_COLOR`` turns colors on and ``NO_COLOR`` turns them off, following the common
    conventions at force-color.org and no-color.org. Otherwise, colors are on only when the
    stream is a terminal, so files and log collectors get plain text.

    Args:
        stream: The stream the log lines go to.

    Returns:
        ``True`` if the lines should carry color codes.
    """
    if os.environ.get("FORCE_COLOR"):
        return True
    if "NO_COLOR" in os.environ:
        return False
    return stream.isatty()


def stderr_timestamp(iso_timestamp: str) -> str:
    """Turn the ISO timestamp from structlog into ``YYYY-MM-DD HH:MM:SS.mmmZ``.

    Args:
        iso_timestamp: The UTC timestamp from ``TimeStamper``, such as
            ``2026-12-03T20:05:00.123456Z``.

    Returns:
        The same moment to the millisecond, such as ``2026-12-03 20:05:00.123Z``.
    """
    moment = datetime.fromisoformat(iso_timestamp)
    return moment.strftime("%Y-%m-%d %H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def stamp_record_time(
    _logger: WrappedLogger, _method_name: str, event_dict: EventDict
) -> EventDict:
    """Stamp a standard-library record with the time it was logged.

    These records are formatted on the queue's background thread, so the current time
    there is when the record is written, which can be later. ``LogRecord.created`` is when
    the record was logged. The format matches ``TimeStamper(fmt="iso", utc=True)``.

    Args:
        _logger: The wrapped logger, unused.
        _method_name: The logging method's name, unused.
        event_dict: The event being formatted, with its record under ``_record``.

    Returns:
        The event, with ``timestamp`` set from the record.
    """
    record = event_dict.get("_record")
    if isinstance(record, logging.LogRecord):
        moment = datetime.fromtimestamp(record.created, tz=UTC)
        event_dict["timestamp"] = moment.isoformat(timespec="microseconds").replace("+00:00", "Z")
    return event_dict


def traceback_formatter(colors: bool) -> ExceptionRenderer:
    """Pick the traceback formatter for stderr, never showing local variable values.

    Rich's formatter shows local variables by default, and those can hold passwords or
    other secrets, so they're turned off. Without Rich, the plain formatter is used, which
    doesn't show them.

    Args:
        colors: Whether the traceback gets color codes.

    Returns:
        A function that writes a traceback to a stream.
    """
    if importlib.util.find_spec("rich") is None:
        return structlog.dev.plain_traceback
    return structlog.dev.RichTracebackFormatter(
        color_system="truecolor" if colors else None,
        show_locals=False,
    )


def capture_exc_info(_logger: WrappedLogger, _method_name: str, event_dict: EventDict) -> EventDict:
    """Replace ``exc_info=True`` or an exception with the full exception tuple.

    Records are written on the queue's background thread, where the exception being handled
    is no longer available, so it has to be captured on the thread that logged it.

    Args:
        _logger: The wrapped logger, unused.
        _method_name: The logging method's name, unused.
        event_dict: The event being logged.

    Returns:
        The event, with ``exc_info`` as ``(type, value, traceback)`` when there is one.
    """
    exc_info = event_dict.get("exc_info")
    if isinstance(exc_info, BaseException):
        event_dict["exc_info"] = (type(exc_info), exc_info, exc_info.__traceback__)
    elif exc_info and not isinstance(exc_info, tuple):
        event_dict["exc_info"] = sys.exc_info()
    return event_dict


class LoguruStyleRenderer:
    """Render an event as one Loguru-style line: ``time | LEVEL | logger:function:line - message``.

    Values bound to the logger follow the message as ``key=value``. When the event has an
    exception, its traceback follows on the next lines.

    Attributes:
        colors: Whether to add color codes.
    """

    def __init__(self, colors: bool) -> None:
        """Set up the renderer.

        Args:
            colors: Whether to add color codes.
        """
        self.colors = colors
        self._format_exception = traceback_formatter(colors)

    def paint(self, color: str, text: str) -> str:
        """Wrap text in a color code when colors are on.

        Args:
            color: The color code.
            text: The text to color.

        Returns:
            The text, colored or plain.
        """
        return f"{color}{text}{RESET}" if self.colors else text

    def __call__(self, _logger: WrappedLogger, _method_name: str, event_dict: EventDict) -> str:
        """Render one event.

        Args:
            _logger: The wrapped logger, unused.
            _method_name: The logging method's name, unused.
            event_dict: The event to render.

        Returns:
            The finished line, with any traceback after it.
        """
        level = str(event_dict.get("level", "info")).lower()
        level_color = LEVEL_COLORS.get(level, "")
        location = (
            f"{event_dict.get('logger', '?')}:"
            f"{event_dict.get('func_name', '?')}:"
            f"{event_dict.get('lineno', '?')}"
        )
        extras = " ".join(
            f"{key}={value!r}"
            for key, value in event_dict.items()
            if key not in STDERR_COLUMN_KEYS and key not in STDERR_HIDDEN_KEYS
        )

        line = (
            f"{self.paint(GREEN, stderr_timestamp(event_dict['timestamp']))}"
            f" | {self.paint(level_color, f'{level.upper():<8}')}"
            f" | {self.paint(CYAN, location)}"
            f" - {self.paint(level_color, str(event_dict.get('event', '')))}"
        )
        if extras:
            line += f" {self.paint(DIM, extras)}"

        exc_info = event_dict.get("exc_info")
        if isinstance(exc_info, tuple) and isinstance(exc_info[1], BaseException):
            error = exc_info[1]
            traceback = io.StringIO()
            self._format_exception(traceback, (type(error), error, error.__traceback__))
            line += "\n" + traceback.getvalue().rstrip()
        return line


def configure_logging(app_env: AppEnv, root_level: LogLevel, log_dir: Path) -> None:
    """Send structlog and standard-library logs (Uvicorn, SQLAlchemy, httpx) to stderr and a file.

    Every record passes through one root logger to a queue. A background thread takes
    records off the queue and writes them, so a slow disk never holds up a request:

    - stderr: one Loguru-style line per record, color-coded on a terminal. Shows debug and
      up in development, warnings and up in production.
    - ``<log_dir>/atlas-api.log.jsonl``: one JSON object per line, rotated at 10 MB with 5
      old files kept. Takes every record the root logger lets through.

    Args:
        app_env: ``development`` or ``production``; sets stderr's level.
        root_level: The root logger's level; nothing below it reaches stderr or the file.
        log_dir: Folder for the JSON log file; created if it doesn't exist.
    """
    log_dir.mkdir(parents=True, exist_ok=True)

    add_call_site = structlog.processors.CallsiteParameterAdder(
        [
            structlog.processors.CallsiteParameter.FUNC_NAME,
            structlog.processors.CallsiteParameter.LINENO,
        ]
    )

    # structlog events: these run on the thread that logged, before the queue.
    structlog_processors: list[Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        add_call_site,
        capture_exc_info,
    ]

    # Standard-library records: these run on the queue's background thread, so the time
    # and the bound contextvars come from the record instead of from that thread.
    library_processors: list[Processor] = [
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.stdlib.ExtraAdder(),
        stamp_record_time,
        add_call_site,
    ]

    logging.config.dictConfig(
        {
            "version": 1,
            "disable_existing_loggers": False,
            "formatters": {
                "stderr": {
                    "()": structlog.stdlib.ProcessorFormatter,
                    "foreign_pre_chain": library_processors,
                    "processors": [
                        structlog.stdlib.ProcessorFormatter.remove_processors_meta,
                        LoguruStyleRenderer(colors=use_colors(sys.stderr)),
                    ],
                },
                "json": {
                    "()": structlog.stdlib.ProcessorFormatter,
                    "foreign_pre_chain": library_processors,
                    "processors": [
                        structlog.stdlib.ProcessorFormatter.remove_processors_meta,
                        # Tracebacks as structured data, without local variable values,
                        # which can hold passwords or other secrets.
                        structlog.processors.ExceptionRenderer(
                            structlog.tracebacks.ExceptionDictTransformer(show_locals=False)
                        ),
                        structlog.processors.JSONRenderer(),
                    ],
                },
            },
            "handlers": {
                "stderr": {
                    "class": "logging.StreamHandler",
                    "level": STDERR_LEVELS[app_env],
                    "formatter": "stderr",
                    "stream": "ext://sys.stderr",
                },
                "file_json": {
                    "class": "logging.handlers.RotatingFileHandler",
                    "formatter": "json",
                    "filename": str(log_dir / LOG_FILE_NAME),
                    "maxBytes": LOG_FILE_MAX_BYTES,
                    "backupCount": LOG_FILE_BACKUP_COUNT,
                    "encoding": "utf-8",
                },
                "queue": {
                    "class": StructlogQueueHandler,
                    "handlers": ["stderr", "file_json"],
                    "respect_handler_level": True,
                },
            },
            "loggers": {
                # HTTPX logs complete request URLs; httpcore DEBUG includes response headers.
                "httpx": {"level": "WARNING"},
                "httpcore": {"level": "WARNING"},
                # Uvicorn installs its own handlers; send its records through the root instead.
                "uvicorn": {"handlers": [], "propagate": True},
                "uvicorn.error": {"handlers": [], "propagate": True},
                "uvicorn.access": {"handlers": [], "propagate": True},
            },
            "root": {"level": root_level, "handlers": ["queue"]},
        }
    )

    queue_handler = logging.getHandlerByName("queue")
    if isinstance(queue_handler, logging.handlers.QueueHandler) and queue_handler.listener:
        queue_handler.listener.start()
        # Write out whatever is still queued when the API stops.
        atexit.register(queue_handler.listener.stop)

    # The setup structlog provides for the standard library: stdlib BoundLogger and LoggerFactory.
    # log_level=None leaves the logging setup above untouched.
    structlog.stdlib.recreate_defaults(log_level=None)
    structlog.configure(
        processors=[
            *structlog_processors,
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        cache_logger_on_first_use=True,
    )

    structlog.get_logger(__name__).debug(
        "logging_configured",
        app_env=app_env,
        root_level=root_level,
        stderr_level=STDERR_LEVELS[app_env],
        log_file=str(log_dir / LOG_FILE_NAME),
    )
