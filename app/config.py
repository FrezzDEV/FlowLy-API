from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_name: str = "FlowLy API"
    environment: str = "development"
    database_url: str = "sqlite:///./flowly.db"
    jwt_secret: str = "change-this-in-production"
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 43200
    cors_origins: str = "http://localhost:3000"
    downloads_enabled: bool = False
    admin_token: str = ""
    deezer_api_base_url: str = "https://api.deezer.com"
    lastfm_api_key: str = ""
    lrclib_api_base_url: str = "https://lrclib.net"
    ytmusic_language: str = "ru"
    ytmusic_location: str = "UA"
    music_cache_ttl_days: int = 14

    model_config = SettingsConfigDict(env_file=".env", case_sensitive=False, extra="ignore")

    @property
    def cors_origin_list(self) -> list[str]:
        return [x.strip() for x in self.cors_origins.split(",") if x.strip()]

    def validate_security(self) -> None:
        if self.environment.lower() in {"production", "prod"} and self.jwt_secret == "change-this-in-production":
            raise RuntimeError("JWT_SECRET must be set to a strong secret in production")


settings = Settings()
settings.validate_security()
