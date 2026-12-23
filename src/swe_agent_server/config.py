from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import URL

from .agent.config import SessionConfig


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", env_nested_delimiter="__")

    postgres_user: str = "swe_agent"
    postgres_password: SecretStr = Field(min_length=1)
    postgres_db: str = "swe_agent"
    postgres_host: str = "127.0.0.1"
    postgres_port: int = 5432
    redis_host: str = "127.0.0.1"
    redis_port: int = 6379
    jwt_secret: SecretStr = Field(min_length=32)

    daily_task_limit: int = Field(default=20, gt=0)
    active_task_limit: int = Field(default=2, gt=0)
    messages_per_minute: int = Field(default=30, gt=0)

    worker_concurrency: int = Field(default=4, gt=0)
    sandbox_image: str = Field(default="swe-agent-server-tools:dev", min_length=1)

    session_defaults: SessionConfig = Field(default_factory=SessionConfig)

    @property
    def database_url(self) -> URL:
        return URL.create(
            "postgresql+asyncpg",
            username=self.postgres_user,
            password=self.postgres_password.get_secret_value(),
            host=self.postgres_host,
            port=self.postgres_port,
            database=self.postgres_db,
        )

    @property
    def redis_url(self) -> str:
        return f"redis://{self.redis_host}:{self.redis_port}"


settings = Settings()
