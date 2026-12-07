from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PositiveInt = Annotated[int, Field(gt=0)]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    bot_token: SecretStr
    database_url: str = "sqlite:////data/media.sqlite3"
    temp_dir: Path = Path("/tmp/media")
    log_file: Path = Path("/data/bot.log")
    max_concurrent_downloads: PositiveInt = 2
    max_concurrent_encodes: PositiveInt = 1
    download_timeout_sec: PositiveInt = 900
    encode_timeout_sec: PositiveInt = 900
    x264_preset: Literal[
        "ultrafast", "superfast", "veryfast", "faster", "fast",
        "medium", "slow", "slower", "veryslow", "placebo",
    ] = "medium"
    target_size_mb: int = Field(default=45, ge=1, le=45)
    max_download_size_mb: PositiveInt = 100
    cookies_file: Path | None = None
    premium_user_ids: set[PositiveInt] = Field(default_factory=set)
    # Existing deployments can migrate these IDs to PREMIUM_USER_IDS at their next update.
    allowed_user_ids: set[PositiveInt] = Field(default_factory=set)
    admin_user_id: PositiveInt | None = None
    caption_exempt_user_ids: set[PositiveInt] = Field(default_factory=set)

    def has_premium(self, user_id: int) -> bool:
        return (
            user_id == self.admin_user_id or user_id in self.premium_user_ids
            or user_id in self.allowed_user_ids or user_id in self.caption_exempt_user_ids
        )

    @field_validator("cookies_file", mode="before")
    @classmethod
    def empty_cookie_path(cls, value):
        return value or None

    @property
    def database_path(self) -> Path:
        prefix = "sqlite:///"
        if not self.database_url.startswith(prefix) or not self.database_url[len(prefix):]:
            raise ValueError("DATABASE_URL must be sqlite:///path")
        return Path(self.database_url[len(prefix):])

    @property
    def target_bytes(self) -> int:
        return self.target_size_mb * 1024**2

    @property
    def max_download_bytes(self) -> int:
        return self.max_download_size_mb * 1024**2
