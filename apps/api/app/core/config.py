from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import PositiveFloat
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_name: str = "MangaFinder"
    database_url: str = "sqlite:///./data/mangafinder.db"
    cors_origins: str = "http://localhost:5173"
    poll_interval_seconds: float = 2.0
    max_job_attempts: int = 3
    worker_enabled: bool = True
    catalog_auto_discovery_enabled: bool = False
    catalog_discovery_interval_minutes: int = 1440
    catalog_provider_retry_base_minutes: int = 15
    catalog_provider_retry_max_minutes: int = 360
    catalog_detail_cache_ttl_hours: int = 168
    catalog_detail_max_fetches_per_run: int = 8
    catalog_identity_cache_ttl_hours: int = 168
    catalog_recent_scan_overlap_pages: int = 2
    catalog_deep_scan_max_pages_per_run: int = 3
    catalog_deep_reconcile_interval_runs: int = 6
    catalog_deep_reconcile_interval_hours: int = 168
    downloads_dir: Path = Path("./data/downloads")
    downloads_max_bytes: int = 0
    downloads_cleanup_target_ratio: float = 0.8
    cover_cache_dir: Path = Path("./data/cover-cache")
    he_manager_base_url: str = ""
    he_manager_token: str = ""
    komga_base_url: str = ""
    komga_api_key: str = ""
    komga_library_id: str = ""
    kavita_base_url: str = ""
    kavita_api_key: str = ""
    kavita_library_id: str = ""
    integration_timeout_seconds: float = 15.0
    wnacg_base_urls: str = (
        "https://www.wnacg.com,https://www.wn08.cfd,"
        "https://www.wn07.cfd,https://www.wn08.shop,https://www.wn07.shop"
    )
    wnacg_cookie: str = ""
    wnacg_max_search_pages: int = 5
    wnacg_search_timeout_seconds: PositiveFloat = 30.0
    nhentai_enabled: bool = True
    nhentai_base_url: str = "https://nhentai.net"
    nhentai_proxy_url: str = ""
    nhentai_cookie: str = ""
    nhentai_api_key: str = ""
    nhentai_max_search_pages: int = 10
    agent_enabled: bool = False
    agent_provider: str = "openai_compatible"
    agent_base_url: str = "http://host.docker.internal:11434/v1"
    agent_model: str = ""
    agent_api_key: str = ""
    agent_temperature: float = 0.0
    agent_timeout_seconds: float = 60.0
    agent_max_reviews_per_run: int = 20
    agent_review_after_discovery: bool = False
    agent_auto_apply: bool = False
    agent_auto_apply_threshold: float = 0.98
    agent_allow_cloud_images: bool = False
    agent_prompt_version: str = "v8"
    social_enabled: bool = False
    social_collector_base_url: str = "http://social-collector:8010"
    social_collector_token: str = ""
    social_collector_batch_budget_seconds: float = 65.0
    social_collector_request_timeout_seconds: float = 95.0
    x_session_dir: Path = Path("./data/x-session")
    x_proxy_url: str = ""
    x_user_agent: str = ""
    social_sync_interval_minutes: int = 120
    social_event_sync_interval_minutes: int = 30
    social_initial_backfill_days: int = 90
    social_max_posts_per_sync: int = 100
    social_agent_enabled: bool = True
    social_agent_prompt_version: str = "social-zh-v2"
    social_auto_confirm_threshold: float = 0.92
    social_candidate_threshold: float = 0.60
    social_media_dir: Path = Path("./data/social-media")
    social_media_cache_max_bytes: int = 10 * 1024 * 1024 * 1024
    social_media_cache_target_ratio: float = 0.8
    social_media_max_dimension: int = 1600
    social_media_webp_quality: int = 80
    social_media_max_pixels: int = 40_000_000
    social_media_decode_concurrency: int = 2
    social_ocr_enabled: bool = True
    social_ocr_max_posts_per_sync: int = 12
    social_ocr_timeout_seconds: float = 30.0
    social_ocr_max_image_bytes: int = 32 * 1024 * 1024
    social_ocr_max_image_pixels: int = 40_000_000
    social_ocr_concurrency: int = 2
    social_post_delete_confirm_hours: int = 24
    social_daily_digest_enabled: bool = True
    social_daily_digest_hour: int = 20
    social_daily_digest_timezone: str = "Asia/Shanghai"
    social_daily_digest_initial_lookback_days: int = 7
    social_daily_digest_min_importance: str = "normal"
    social_daily_digest_max_authors: int = 20
    social_daily_digest_max_items_per_author: int = 3
    public_base_url: str = "http://localhost:8000"
    qq_bot_enabled: bool = False
    qq_bot_app_id: str = ""
    qq_bot_client_secret: str = ""
    qq_bot_user_openid: str = ""
    qq_bot_api_base_url: str = "https://api.sgroup.qq.com"
    qq_bot_token_url: str = "https://bots.qq.com/app/getAppAccessToken"
    webhook_enabled: bool = False
    webhook_url: str = ""
    webhook_secret: str = ""
    webhook_timeout_seconds: float = 15.0
    system_secret_key_file: Path = Path("./data/system-secret.key")
    admin_session_hours: int = 12
    admin_cookie_secure: bool = False
    static_dir: Path = Path(__file__).resolve().parents[3] / "web" / "dist"
    user_agent: str = "MangaFinder/0.1 (+https://github.com/local/mangafinder)"

    model_config = SettingsConfigDict(
        env_file=".env", env_prefix="MANGAFINDER_", extra="ignore"
    )

    @property
    def cors_origin_list(self) -> list[str]:
        return [item.strip() for item in self.cors_origins.split(",") if item.strip()]

    @property
    def wnacg_base_url_list(self) -> list[str]:
        return [
            item.strip().rstrip("/")
            for item in self.wnacg_base_urls.split(",")
            if item.strip()
        ]

    @property
    def agent_configured(self) -> bool:
        return bool(self.agent_enabled and self.agent_model.strip())

    @property
    def social_agent_configured(self) -> bool:
        return bool(self.social_agent_enabled and self.agent_configured)

    @property
    def qq_bot_configured(self) -> bool:
        return bool(
            self.qq_bot_enabled
            and self.qq_bot_app_id.strip()
            and self.qq_bot_client_secret.strip()
            and self.qq_bot_user_openid.strip()
        )

    @property
    def webhook_configured(self) -> bool:
        url = urlsplit(self.webhook_url.strip())
        return bool(
            self.webhook_enabled
            and url.scheme in {"http", "https"}
            and url.hostname
            and url.username is None
            and url.password is None
            and self.webhook_secret.strip()
        )


@lru_cache
def get_settings() -> Settings:
    return Settings()
