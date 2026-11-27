from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    bot_token: str = ""
    admin_id: int = 0
    webapp_url: str = ""
    mini_app_url: str = ""
    api_public_url: str = "http://127.0.0.1:8000"
    site_origins: str = "http://127.0.0.1:8000,http://localhost:8000"
    database_url: str = "sqlite:///./data/warex.db"
    upload_dir: str = "./data/uploads"
    init_data_max_age_seconds: int = 86400
    support_username: str = "Warex_shop"
    log_level: str = "INFO"

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    @property
    def allowed_origins(self) -> list[str]:
        return [origin.strip().rstrip("/") for origin in self.site_origins.split(",") if origin.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
