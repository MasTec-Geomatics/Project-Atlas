import os
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict, Field, PostgresDsn, field_validator

# api/src/core/config.py -> repository root, where .env lives.
REPO_ROOT = Path(__file__).resolve().parents[3]

type AppEnv = Literal["development", "production"]
type LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]

# The root logger's level for each APP_ENV when LOG_LEVEL is empty. Production keeps INFO
# so the JSON log file records what the API was doing; stderr shows warnings and up there.
DEFAULT_LOG_LEVELS: dict[AppEnv, LogLevel] = {
    "development": "DEBUG",
    "production": "INFO",
}


class Settings(BaseModel):
    """Settings the API reads from the environment and ``.env`` at startup.

    Attributes:
        app_env: ``development`` or ``production``; any other value stops startup.
        log_level: Overrides the level ``app_env`` picks; empty means no override.
        log_dir: Folder for the rotating JSON log file.
    """

    model_config = ConfigDict(frozen=True)

    app_env: AppEnv = Field(alias="APP_ENV")
    database_url: PostgresDsn = Field(alias="DATABASE_URL")
    reference_database_url: PostgresDsn = Field(alias="REFERENCE_DATABASE_URL")
    reference_work_dir: Path = Field(alias="REFERENCE_WORK_DIR")
    api_host: str = Field(alias="API_HOST")
    api_port: int = Field(alias="API_PORT")
    log_level: LogLevel | None = Field(default=None, alias="LOG_LEVEL")
    log_dir: Path = Field(alias="LOG_DIR")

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


_ = load_dotenv(REPO_ROOT / ".env")
settings = Settings.model_validate(os.environ)
