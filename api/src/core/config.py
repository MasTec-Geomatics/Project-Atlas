from pathlib import Path
from typing import Literal

from pydantic import Field, PositiveInt, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import URL

# api/src/core/config.py -> repository root, where .env lives.
REPO_ROOT = Path(__file__).resolve().parents[3]

# SQLAlchemy dialect and driver for both databases: PostgreSQL through psycopg 3.
DATABASE_DRIVER = "postgresql+psycopg"

type AppEnv = Literal["development", "production"]
type LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]

# PostgreSQL's TLS modes (libpq's sslmode). verify-full checks the server's certificate
# and host name; prefer uses TLS when the server offers it and checks nothing.
type SslMode = Literal["disable", "allow", "prefer", "require", "verify-ca", "verify-full"]

# The root logger's level for each APP_ENV when LOG_LEVEL is empty. Production keeps INFO
# so the JSON log file records what the API was doing; stderr shows warnings and up there.
DEFAULT_LOG_LEVELS: dict[AppEnv, LogLevel] = {
    "development": "DEBUG",
    "production": "INFO",
}


def tls_options(sslmode: SslMode, sslrootcert: Path | None) -> dict[str, str]:
    """Return the TLS options for a database URL, as libpq names them.

    Args:
        sslmode: The TLS mode, such as ``verify-full``.
        sslrootcert: The CA certificate that signs the server's certificate, if set.

    Returns:
        ``sslmode``, plus ``sslrootcert`` when a certificate is set.
    """
    options: dict[str, str] = {"sslmode": sslmode}
    if sslrootcert is not None:
        options["sslrootcert"] = str(sslrootcert)
    return options


class Settings(BaseSettings):
    """Settings the API reads from the environment and ``.env`` at startup.

    Each field reads the environment variable with the same name, in any letter case, so
    ``database_host`` reads ``DATABASE_HOST``. A variable set in the environment wins over
    the same one in ``.env``. Passwords are ``SecretStr``, so they print as ``**********``,
    and a value that fails validation is left out of the error, so a rejected password never
    reaches stderr or the logs.

    Attributes:
        app_env: ``development`` or ``production``; any other value stops startup.
        database_host: Server the atlas database is on.
        database_port: Port of the atlas database server.
        database_user: User the API connects to the atlas database as.
        database_password: That user's password.
        database_name: Name of the atlas database.
        database_sslmode: TLS mode for the atlas database, such as ``verify-full``.
        database_sslrootcert: CA certificate that signs the atlas server's certificate.
        reference_database_host: Server the reference database is on.
        reference_database_port: Port of the reference database server.
        reference_database_user: User the API connects to the reference database as.
        reference_database_password: That user's password.
        reference_database_name: Name of the reference database.
        reference_database_sslmode: TLS mode for the reference database.
        reference_database_sslrootcert: CA certificate that signs its server's certificate.
        reference_database_connect_timeout: Seconds to wait for a new reference database connection.
        reference_work_dir: Folder where reference loads download and unzip source files.
        reference_max_loads: How many reference loads run at once, across every request.
        reference_max_heavy_loads: How many loads with a heavy source may run at once.
        reference_source_maintainer_token: Credential required to change Heavy classification.
        reference_loads_per_host: How many reference loads run at once against one
            provider's server, unless ``reference_host_load_limits`` sets its own.
        reference_host_load_limits: Provider servers with their own limit, by host name,
            such as ``{"mft.rrc.texas.gov": 1}``. Set as JSON in the environment. Every
            limit is at least 1, so a host can't be shut out by mistake.
        reference_load_timeout: Seconds a load may take, from its start to its swap. A
            load still running then is stopped and recorded as failed, so a stalled
            provider can't hold one of the load slots forever.
        api_host: Address the API listens on.
        api_port: Port the API listens on.
        log_level: Overrides the level ``app_env`` picks; empty means no override.
        log_dir: Folder for the rotating JSON log file.
        sentry_dsn: Sentry project DSN. Empty or unset disables error reporting and tracing.
        sentry_traces_sample_rate: Fraction of traces to send, from 0 to 1. Defaults to 0.
        metrics_bearer_token: Bearer token the Prometheus collector sends to scrape the API.
            An empty or unset token disables scrapes.
    """

    model_config = SettingsConfigDict(
        env_file=REPO_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        frozen=True,
        hide_input_in_errors=True,
    )

    app_env: AppEnv
    database_host: str
    database_port: int = 5432
    database_user: str
    database_password: SecretStr = Field(min_length=18)
    database_name: str
    database_sslmode: SslMode = "prefer"
    database_sslrootcert: Path | None = None
    reference_database_host: str
    reference_database_port: int = 5432
    reference_database_user: str
    reference_database_password: SecretStr = Field(min_length=18)
    reference_database_name: str
    reference_database_sslmode: SslMode = "prefer"
    reference_database_sslrootcert: Path | None = None
    reference_database_connect_timeout: int = Field(default=15, ge=2)
    reference_work_dir: Path
    reference_max_loads: PositiveInt = 4
    reference_max_heavy_loads: PositiveInt = 1
    reference_source_maintainer_token: SecretStr | None = None
    reference_loads_per_host: PositiveInt = 3
    reference_host_load_limits: dict[str, PositiveInt] = {"mft.rrc.texas.gov": 1}
    reference_load_timeout: PositiveInt = 6 * 60 * 60
    api_host: str
    api_port: int
    log_level: LogLevel | None = None
    log_dir: Path
    sentry_dsn: SecretStr | None = None
    sentry_traces_sample_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    metrics_bearer_token: SecretStr | None = None

    @field_validator("log_level", mode="before")
    @classmethod
    def empty_log_level_is_none(cls, value: object) -> object:
        """Treat an empty or blank ``LOG_LEVEL`` as no override, and accept any letter case.

        Args:
            value: The raw ``LOG_LEVEL`` value.

        Returns:
            ``None`` for an empty value, the value in upper case for text, otherwise unchanged.
        """
        if isinstance(value, str):
            return value.strip().upper() or None
        return value

    @field_validator("database_sslrootcert", "reference_database_sslrootcert", mode="before")
    @classmethod
    def empty_root_certificate_is_none(cls, value: object) -> object:
        """Treat an empty or blank root certificate setting as not set.

        Without this, an empty value would become the path ``.``.

        Args:
            value: The raw ``DATABASE_SSLROOTCERT`` or ``REFERENCE_DATABASE_SSLROOTCERT`` value.

        Returns:
            ``None`` for an empty value, otherwise the value unchanged.
        """
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @property
    def root_log_level(self) -> LogLevel:
        """The root logger's level: ``LOG_LEVEL`` if set, otherwise the default for ``APP_ENV``."""
        return self.log_level or DEFAULT_LOG_LEVELS[self.app_env]

    @property
    def database_url(self) -> URL:
        """The atlas database URL, built from its parts, with its TLS options.

        SQLAlchemy prints a ``URL`` with the password as ``***``.
        """
        return URL.create(
            DATABASE_DRIVER,
            username=self.database_user,
            password=self.database_password.get_secret_value(),
            host=self.database_host,
            port=self.database_port,
            database=self.database_name,
            query=tls_options(self.database_sslmode, self.database_sslrootcert),
        )

    @property
    def reference_database_url(self) -> URL:
        """The reference database URL, built from its parts, with its TLS options.

        SQLAlchemy prints a ``URL`` with the password as ``***``.
        """
        return URL.create(
            DATABASE_DRIVER,
            username=self.reference_database_user,
            password=self.reference_database_password.get_secret_value(),
            host=self.reference_database_host,
            port=self.reference_database_port,
            database=self.reference_database_name,
            query={
                **tls_options(self.reference_database_sslmode, self.reference_database_sslrootcert),
                "connect_timeout": str(self.reference_database_connect_timeout),
            },
        )


# Reads the environment and .env the same way Settings() does. Settings() looks to PyCharm
# like a call missing every required field, because it can't know they come from there.
settings = Settings.model_validate({})
