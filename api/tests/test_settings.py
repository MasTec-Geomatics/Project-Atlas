"""Tests for the API's settings.

Each test reads the settings in its own Python process with the environment it needs, so
values set here never leak into the rest of the test run.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

API_DIR = Path(__file__).resolve().parents[1]

# Test passwords long enough for the settings' minimum, with characters that have to be
# escaped inside a URL.
ATLAS_CREDENTIAL = "atlas-p@ss/w:rd%7-test"
REFERENCE_CREDENTIAL = "reference-r3f#er?ence-test"

DATABASE_ENV = {
    "DATABASE_HOST": "db.example.com",
    "DATABASE_PORT": "6543",
    "DATABASE_USER": "atlas_app",
    "DATABASE_PASSWORD": ATLAS_CREDENTIAL,
    "DATABASE_NAME": "atlas",
    "REFERENCE_DATABASE_HOST": "ref.example.com",
    "REFERENCE_DATABASE_PORT": "5433",
    "REFERENCE_DATABASE_USER": "reference_app",
    "REFERENCE_DATABASE_PASSWORD": REFERENCE_CREDENTIAL,
    "REFERENCE_DATABASE_NAME": "reference",
    # Fixed here so TLS settings in the shell or .env can't change what the tests see.
    "DATABASE_SSLMODE": "prefer",
    "DATABASE_SSLROOTCERT": "",
    "REFERENCE_DATABASE_SSLMODE": "prefer",
    "REFERENCE_DATABASE_SSLROOTCERT": "",
    "REFERENCE_DATABASE_CONNECT_TIMEOUT": "15",
}

# Prints the parts of both database URLs the settings build, as JSON.
URL_PARTS_CODE = """
import json

from src.core.config import settings

def parts(url):
    return {
        "drivername": url.drivername,
        "host": url.host,
        "port": url.port,
        "username": url.username,
        "password": url.password,
        "database": url.database,
    }

print(json.dumps({
    "atlas": parts(settings.database_url),
    "reference": parts(settings.reference_database_url),
}))
"""

# Prints the TLS options each database URL carries, as JSON.
URL_QUERY_CODE = """
import json

from src.core.config import settings

print(json.dumps({
    "atlas": dict(settings.database_url.query),
    "reference": dict(settings.reference_database_url.query),
}))
"""

# Prints the settings object and the built URLs, and logs the settings object.
PRINT_SETTINGS_CODE = """
import structlog

import src.app
from src.core.config import settings

print(repr(settings))
print(settings)
print(settings.database_url)
print(settings.reference_database_url)
structlog.get_logger("tests.child").warning("settings_logged", settings=settings)
"""


def read_settings(code: str, log_dir: Path, **env: str) -> subprocess.CompletedProcess[str]:
    """Run the code in a new Python process with the test database settings.

    Args:
        code: The Python code to run.
        log_dir: Folder for the JSON log file.
        **env: More environment values for this run, or replacements for the defaults.

    Returns:
        The finished process, with its stdout and stderr captured as text.
    """
    child_env = (
        os.environ
        | DATABASE_ENV
        | {"APP_ENV": "development", "LOG_DIR": str(log_dir), "LOG_LEVEL": ""}
        | env
    )
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=API_DIR,
        env=child_env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_database_urls_are_built_from_their_parts(tmp_path: Path) -> None:
    """Each database URL comes from its host, port, user, password, and name settings."""
    result = read_settings(URL_PARTS_CODE, tmp_path)

    assert result.returncode == 0, result.stderr
    urls = json.loads(result.stdout)
    assert urls["atlas"] == {
        "drivername": "postgresql+psycopg",
        "host": "db.example.com",
        "port": 6543,
        "username": "atlas_app",
        "password": ATLAS_CREDENTIAL,
        "database": "atlas",
    }
    assert urls["reference"] == {
        "drivername": "postgresql+psycopg",
        "host": "ref.example.com",
        "port": 5433,
        "username": "reference_app",
        "password": REFERENCE_CREDENTIAL,
        "database": "reference",
    }


def test_passwords_never_print(tmp_path: Path) -> None:
    """Printing the settings or the built URLs never shows a password."""
    result = read_settings(PRINT_SETTINGS_CODE, tmp_path)

    assert result.returncode == 0, result.stderr
    assert "db.example.com" in result.stdout
    for password in (ATLAS_CREDENTIAL, REFERENCE_CREDENTIAL):
        assert password not in result.stdout


def test_passwords_never_reach_the_logs(tmp_path: Path) -> None:
    """Logging the settings object puts no password on stderr or in the JSON log file."""
    result = read_settings(PRINT_SETTINGS_CODE, tmp_path)

    assert result.returncode == 0, result.stderr
    log_file = (tmp_path / "atlas-api.log.jsonl").read_text()
    assert "settings_logged" in log_file
    for password in (ATLAS_CREDENTIAL, REFERENCE_CREDENTIAL):
        assert password not in result.stderr
        assert password not in log_file


def test_empty_password_stops_startup(tmp_path: Path) -> None:
    """An empty database password stops the API from starting."""
    result = read_settings(URL_PARTS_CODE, tmp_path, DATABASE_PASSWORD="")

    assert result.returncode != 0
    assert "database_password" in result.stderr


def test_short_password_never_appears_in_the_error(tmp_path: Path) -> None:
    """A password shorter than the minimum stops startup without printing the password."""
    for setting in ("DATABASE_PASSWORD", "REFERENCE_DATABASE_PASSWORD"):
        short = "short-pw-7f3a"
        result = read_settings(URL_PARTS_CODE, tmp_path, **{setting: short})

        assert result.returncode != 0
        assert setting.lower() in result.stderr
        assert short not in result.stderr


def test_database_urls_default_to_prefer_tls(tmp_path: Path) -> None:
    """With no TLS settings, each database URL asks for TLS when the server offers it."""
    result = read_settings(URL_QUERY_CODE, tmp_path)

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "atlas": {"sslmode": "prefer"},
        "reference": {"sslmode": "prefer", "connect_timeout": "15"},
    }


def test_database_urls_carry_tls_settings(tmp_path: Path) -> None:
    """Each database's TLS mode and root certificate go into its URL."""
    result = read_settings(
        URL_QUERY_CODE,
        tmp_path,
        DATABASE_SSLMODE="verify-full",
        DATABASE_SSLROOTCERT="/etc/atlas/atlas-ca.crt",
        REFERENCE_DATABASE_SSLMODE="require",
        REFERENCE_DATABASE_CONNECT_TIMEOUT="20",
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "atlas": {"sslmode": "verify-full", "sslrootcert": "/etc/atlas/atlas-ca.crt"},
        "reference": {"sslmode": "require", "connect_timeout": "20"},
    }


def test_empty_root_certificate_means_none(tmp_path: Path) -> None:
    """An empty root certificate setting leaves ``sslrootcert`` out of the URL."""
    result = read_settings(
        URL_QUERY_CODE, tmp_path, DATABASE_SSLROOTCERT="", REFERENCE_DATABASE_SSLROOTCERT=""
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "atlas": {"sslmode": "prefer"},
        "reference": {"sslmode": "prefer", "connect_timeout": "15"},
    }


def test_unknown_tls_mode_stops_startup(tmp_path: Path) -> None:
    """A TLS mode PostgreSQL doesn't have stops the API from starting."""
    result = read_settings(URL_QUERY_CODE, tmp_path, DATABASE_SSLMODE="always")

    assert result.returncode != 0
    assert "database_sslmode" in result.stderr


# Prints the reference load limits, as JSON.
LOAD_LIMITS_CODE = """
import json

from src.core.config import settings

print(json.dumps({
    "max": settings.reference_max_loads,
    "per_host": settings.reference_loads_per_host,
    "hosts": settings.reference_host_load_limits,
    "timeout": settings.reference_load_timeout,
}))
"""


def test_host_load_limits_are_read_as_json(tmp_path: Path) -> None:
    """``REFERENCE_HOST_LOAD_LIMITS`` is JSON, by host name."""
    result = read_settings(
        LOAD_LIMITS_CODE,
        tmp_path,
        REFERENCE_MAX_LOADS="6",
        REFERENCE_LOADS_PER_HOST="2",
        REFERENCE_HOST_LOAD_LIMITS='{"mft.rrc.texas.gov": 1, "www2.census.gov": 5}',
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "max": 6,
        "per_host": 2,
        "hosts": {"mft.rrc.texas.gov": 1, "www2.census.gov": 5},
        "timeout": 21600,
    }


def test_host_load_limit_below_one_stops_startup(tmp_path: Path) -> None:
    """A host limit of 0 would never let a load through, so it stops the API from starting."""
    result = read_settings(
        LOAD_LIMITS_CODE, tmp_path, REFERENCE_HOST_LOAD_LIMITS='{"mft.rrc.texas.gov": 0}'
    )

    assert result.returncode != 0
    assert "reference_host_load_limits" in result.stderr


def test_load_timeout_of_zero_stops_startup(tmp_path: Path) -> None:
    """A load deadline of 0 seconds would fail every load, so it stops the API from starting."""
    result = read_settings(LOAD_LIMITS_CODE, tmp_path, REFERENCE_LOAD_TIMEOUT="0")

    assert result.returncode != 0
    assert "reference_load_timeout" in result.stderr
