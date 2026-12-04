from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import URL

# api/src/core/config.py -> repository root, where .env lives.
REPO_ROOT = Path(__file__).resolve().parents[3]

# SQLAlchemy dialect and driver for both databases: PostgreSQL through psycopg3.
DATABASE_DRIVER = "postgresql+psycopg"

type AppEnv = Literal["development", "production"]
type LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]

# The root logger's leve for each APP_ENV when LOG_LEVE is empty. Production keeps INFO
# so the JSON log file records what the API was doing; stderr shows warnings and up there.
DEFAULT_LOG_LEVELS: dict[AppEnv, LogLevel] = {
    "development": "DEBUG",
    "production": "INFO",
}


class Settings(BaseSettings):
    """Settings the API reads from the environment and ``.env`` at startup.

    Each field reads the environment variable with the same name, in any letter case, so
    ``database_host`` reads ``DATABASE_HOST``. A variable set in the environment wins over
    the same one in ``.env``. Passwords are ``SecretStr``, so they print as ``**********``.

    Attributes:
        app_env: ``development`` or ``production``; any other value stops startup.
        database_host: Server the atlas database is on.
        database_port: Port of the atlas database server.
        database_user: User the API connects to the atlas database as.
        database_password: That user's password.
        database_name: Name of the atlas database.
        reference_database_host: Server the reference database is on.
        reference_database_port: Port of the reference database server.
        reference_database_user: User the API connects to the reference database as.
        reference_database_password: That user's password.
        reference_database_name: Name of the reference database.
        reference_work_dir: Folder where reference loads download and unzip source files.
        api_host: Address the API listens on.
        api_port: Port the API listens on.
        log_level: Overrides the level ``app_env`` picks; empty means no override.
        log_dir: Folder for the rotating JSON log file.
    """

    model_config = SettingsConfigDict(
        env_file=REPO_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        frozen=True,
    )

    app_env: AppEnv
    database_host: str
    database_port: int = 5432
    database_user: str
    database_password: SecretStr = Field(min_length=18)
    database_name: str
    reference_database_host: str
    reference_database_port: int = 5432
    reference_database_user: str
    reference_database_password: SecretStr = Field(min_length=18)
    reference_database_name: str
    reference_work_dir: Path
    api_host: str
    api_port: int
    log_level: LogLevel | None = None
    log_dir: Path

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

    @property
    def root_log_level(self) -> LogLevel:
        """The root logger's level: ``LOG_LEVEL`` if set, otherwise the default for ``APP_ENV``."""
        return self.log_level or DEFAULT_LOG_LEVELS[self.app_env]

    @property
    def database_url(self) -> URL:
        """The atlas database URL, built from its parts.

        SQLAlchemy prints a ``URL`` with the password as ``*****``.
        """
        return URL.create(
            DATABASE_DRIVER,
            username=self.database_user,
            password=self.database_password.get_secret_value(),
            host=self.database_host,
            port=self.database_port,
            database=self.database_name,
        )

    @property
    def reference_database_url(self) -> URL:
        """The reference database URL, built from hits parts.

        SQLAlchemy prints a ``URL`` with the password as ``*****``.
        """
        return URL.create(
            DATABASE_DRIVER,
            username=self.reference_database_user,
            password=self.reference_database_password.get_secret_value(),
            host=self.reference_database_host,
            port=self.reference_database_port,
            database=self.reference_database_name,
        )


settings = Settings.model_validate({})
