import base64
import binascii
import re
from functools import lru_cache
from pathlib import Path
from typing import Literal
from uuid import UUID

from cryptography.fernet import Fernet
from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime configuration loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_file="../.env", env_prefix="APP_", extra="ignore", hide_input_in_errors=True
    )
    environment: str = "development"
    instagram_hashtag_live_probe_enabled: bool = False
    instagram_hashtag_probe_credentials: Path | None = None
    youtube_trends_enabled: bool = False
    youtube_trends_policy_ready: bool = False
    youtube_api_key: SecretStr | None = Field(default=None, repr=False)
    legal_onboarding_enabled: bool = False
    closed_team_test_enabled: bool = False
    temporary_pilot_enabled: bool = False
    real_user_pilot_enabled: bool = False
    real_user_pilot_ingress_enabled: bool = False
    real_user_pilot_rate_key: SecretStr | None = None
    real_user_pilot_role: Literal["api", "worker", "dispatcher", "vision", "studio", "operator"] = (
        "api"
    )
    temporary_pilot_synthetic_only: bool = False
    temporary_pilot_rate_key: SecretStr | None = None
    recommendation_fixture_enabled: bool = False
    database_url: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/postgres"
    redis_url: str = "redis://localhost:6379/0"
    temporal_target: str = "localhost:7233"
    temporal_namespace: str = "default"
    token_vault_master_key: SecretStr | None = None
    s3_endpoint_url: str = "http://localhost:9000"
    s3_access_key: str = "minioadmin"
    s3_secret_key: str = "minioadmin"
    s3_bucket: str = "creator-assets"
    media_download_max_bytes: int = Field(default=100 * 1024 * 1024, gt=0)
    instagram_app_id: str | None = None
    instagram_integration_mode: Literal["disabled", "mock", "real"] = "disabled"
    instagram_contract_verified: bool = False
    instagram_refresh_enabled: bool = False
    instagram_auth_enabled: bool = False
    instagram_auth_signup_enabled: bool = False
    instagram_login_subject_verified: bool = False
    instagram_identity_probe_enabled: bool = False
    instagram_experimental_contract_probe_enabled: bool = False
    instagram_mock_account_id: str | None = None
    content_import_max_items: int = Field(default=10, ge=1, le=50)
    content_import_max_pages: int = Field(default=5, ge=1, le=10)
    content_import_page_size: int = Field(default=5, ge=1, le=20)
    instagram_app_secret: SecretStr | None = None
    instagram_redirect_uri: str | None = None
    instagram_graph_api_version: str = "v25.0"
    instagram_authorization_url: str | None = None
    instagram_token_url: str = "https://api.instagram.com/oauth/access_token"
    instagram_graph_base_url: str = "https://graph.instagram.com"
    oauth_state_ttl_seconds: int = Field(default=600, ge=60, le=600)
    development_auth_enabled: bool = True
    creator_auth_key: SecretStr | None = None
    creator_auth_ttl_seconds: int = Field(default=3600, ge=300, le=3600)
    web_origin: str | None = None
    session_dev_cookie_enabled: bool = False
    dev_auth_bypass_enabled: bool = False
    pilot_email_allowlist: list[str] = Field(default_factory=list, repr=False)
    mail_adapter: Literal["capture", "ses"] = "capture"
    email_sender_address: str | None = None
    ses_region: str | None = None
    auth_challenge_ttl_seconds: int = Field(default=600, ge=60, le=600)
    auth_email_start_limit: int = Field(default=3, ge=1, le=100)
    auth_source_start_limit: int = Field(default=20, ge=1, le=1000)
    auth_complete_limit: int = Field(default=5, ge=1, le=100)
    auth_rate_window_seconds: int = Field(default=600, ge=60, le=3600)
    dev_mail_capture_port: int = Field(default=8000, ge=1, le=65535)
    llm_provider: str = "ollama"
    ollama_base_url: str = "http://localhost:11434"
    ollama_model: str = "qwen3:14b"
    ollama_timeout_seconds: float = 120.0
    read_only_enabled: bool = False
    read_only_media_root: Path | None = None
    canary_auth_enabled: bool = False
    creator_studio_read_enabled: bool = False
    creator_studio_enabled: bool = False
    creator_studio_multi_user_enabled: bool = False
    creator_processing_enabled: bool = False
    creator_studio_tunnel_enabled: bool = False
    creator_studio_owner_id: UUID | None = None
    creator_studio_ollama_url: Literal[
        "http://127.0.0.1:11434", "http://localhost:11434", "http://host.docker.internal:11434"
    ] = "http://127.0.0.1:11434"
    creator_studio_timeout_seconds: float = Field(default=180, ge=10, le=300)
    creator_studio_resource_dir: Path = Path("/tmp/silver-bullet-studio")
    creator_studio_speech_model_path: Path | None = None
    creator_studio_tessdata_dir: Path | None = None
    media_analysis_local_root: Path | None = None
    media_analysis_timeout_seconds: float = Field(default=30.0, gt=0)
    media_analysis_deadline_seconds: float = Field(default=60.0, gt=0)
    stt_executable: str = "whisper-cli"
    stt_model_path: Path | None = None
    stt_model_id: str = "whisper.cpp-tiny.en"
    stt_config_version: str = "v1-sns-cpu"
    stt_extraction_timeout_seconds: float = Field(default=60.0, gt=0)
    stt_inference_timeout_seconds: float = Field(default=300.0, gt=0)

    @property
    def restricted_pilot_enabled(self) -> bool:
        return self.temporary_pilot_enabled or self.real_user_pilot_enabled

    @property
    def pilot_rate_key(self) -> SecretStr | None:
        return (
            self.real_user_pilot_rate_key
            if self.real_user_pilot_enabled
            else self.temporary_pilot_rate_key
        )

    @field_validator("media_analysis_local_root", mode="before")
    @classmethod
    def empty_media_analysis_local_root_is_disabled(cls, value: object) -> object:
        return None if value == "" else value

    @model_validator(mode="after")
    def validate_creator_auth(self) -> "Settings":
        if self.legal_onboarding_enabled and (
            self.read_only_enabled or self.restricted_pilot_enabled
        ):
            raise ValueError("Legal onboarding requires a separate writable deployment")
        from urllib.parse import urlsplit

        closed_pilot = self.environment == "closed-pilot"
        if self.closed_team_test_enabled and (
            not closed_pilot
            or self.legal_onboarding_enabled
            or not self.creator_studio_multi_user_enabled
        ):
            raise ValueError("Internal team testing requires an explicit closed multi-user pilot")
        onboarding_ready = self.legal_onboarding_enabled or self.closed_team_test_enabled
        if self.creator_studio_multi_user_enabled and (
            not closed_pilot
            or not onboarding_ready
            or self.read_only_enabled
            or self.restricted_pilot_enabled
        ):
            raise ValueError("Multi-user Studio requires the separate legal closed pilot")
        if closed_pilot and (
            "database_url" not in self.model_fields_set
            or not onboarding_ready
            or self.restricted_pilot_enabled
            or self.real_user_pilot_ingress_enabled
            or self.development_auth_enabled
            or self.dev_auth_bypass_enabled
            or self.session_dev_cookie_enabled
            or self.creator_auth_key is not None
            or self.pilot_email_allowlist
            or self.mail_adapter != "capture"
            or self.instagram_integration_mode == "mock"
            or self.instagram_refresh_enabled
            or self.instagram_identity_probe_enabled
            or self.instagram_experimental_contract_probe_enabled
            or self.instagram_hashtag_live_probe_enabled
            or self.youtube_trends_enabled
            or self.creator_processing_enabled
            or self.llm_provider != "disabled"
            or self.recommendation_fixture_enabled
            or self.creator_studio_owner_id is None
            or urlsplit(self.web_origin or "").scheme != "https"
        ):
            raise ValueError(
                "Closed pilot requires secure Instagram sessions without legacy execution"
            )

        if self.canary_auth_enabled:
            from sqlalchemy.engine import make_url

            database = make_url(self.database_url)
            if (
                not self.read_only_enabled
                or database.host != "db"
                or database.database != "sb_view_copy"
                or database.username != "sb_view_copy"
            ):
                raise ValueError("Canary authentication requires the isolated read-only copy")

        if self.read_only_enabled and (
            not self.real_user_pilot_enabled
            or self.real_user_pilot_role != "api"
            or self.real_user_pilot_ingress_enabled
            or self.creator_studio_owner_id is None
            or self.creator_studio_enabled
            or self.creator_processing_enabled
            or self.creator_studio_tunnel_enabled
            or self.instagram_integration_mode != "disabled"
            or self.token_vault_master_key is not None
            or self.instagram_app_secret is not None
            or self.instagram_app_id is not None
            or self.instagram_redirect_uri is not None
            or self.instagram_authorization_url is not None
            or urlsplit(self.web_origin or "").hostname not in {"localhost", "127.0.0.1"}
        ):
            raise ValueError(
                "Read-only requires a closed local owner API without execution secrets"
            )
        studio_tunnel = self.creator_studio_tunnel_enabled
        if studio_tunnel and (
            not (
                closed_pilot
                or (self.real_user_pilot_enabled and self.real_user_pilot_ingress_enabled)
            )
            or self.creator_studio_owner_id is None
            or not re.fullmatch(r"https://[a-z0-9-]+\.trycloudflare\.com", self.web_origin or "")
        ):
            raise ValueError("Studio tunnel requires an explicit real-pilot owner and HTTPS origin")
        if (
            self.creator_studio_read_enabled
            or self.creator_studio_enabled
            or self.creator_processing_enabled
        ) and (
            self.creator_studio_owner_id is None
            or self.temporary_pilot_enabled
            or self.environment not in {"development", "real-user-pilot", "closed-pilot"}
            or (self.real_user_pilot_ingress_enabled and not studio_tunnel)
            or self.llm_provider != "disabled"
            or (
                not studio_tunnel
                and self.web_origin is not None
                and urlsplit(self.web_origin).hostname not in {"localhost", "127.0.0.1"}
            )
            or not self.creator_studio_resource_dir.is_absolute()
        ):
            raise ValueError("Creator Studio requires an authorized local owner profile")

        if self.real_user_pilot_enabled:
            origin = urlsplit(self.web_origin or "")
            provider_role = (
                self.real_user_pilot_role in {"api", "worker"} and not self.read_only_enabled
            )
            if (
                self.environment != "real-user-pilot"
                or self.temporary_pilot_enabled
                or self.temporary_pilot_synthetic_only
                or self.temporary_pilot_rate_key is not None
                or "database_url" not in self.model_fields_set
                or origin.scheme != "https"
                or not origin.hostname
                or origin.netloc != origin.hostname + (f":{origin.port}" if origin.port else "")
                or (
                    self.real_user_pilot_role == "api"
                    and (
                        self.real_user_pilot_rate_key is None
                        or len(self.real_user_pilot_rate_key.get_secret_value()) < 43
                    )
                )
                or self.development_auth_enabled
                or self.dev_auth_bypass_enabled
                or self.session_dev_cookie_enabled
                or self.creator_auth_key is not None
                or self.instagram_integration_mode != ("real" if provider_role else "disabled")
                or (provider_role and not self.instagram_contract_verified)
                or self.instagram_auth_enabled
                or self.instagram_auth_signup_enabled
                or self.instagram_refresh_enabled
                or self.instagram_identity_probe_enabled
                or self.instagram_experimental_contract_probe_enabled
                or self.pilot_email_allowlist
                or self.recommendation_fixture_enabled
                or self.llm_provider != "disabled"
                or self.mail_adapter != "capture"
                or self.content_import_max_items > (50 if self.creator_processing_enabled else 10)
                or self.content_import_max_pages > (10 if self.creator_processing_enabled else 5)
                or self.content_import_page_size > (20 if self.creator_processing_enabled else 5)
            ):
                raise ValueError("Invalid real-user pilot configuration")
            if provider_role and self.token_vault_master_key is None:
                raise ValueError("Real-user pilot requires a new encrypted vault")
            if not provider_role and any(
                (
                    self.instagram_app_secret,
                    self.token_vault_master_key,
                    self.instagram_app_id,
                    self.instagram_redirect_uri,
                    self.instagram_authorization_url,
                )
            ):
                raise ValueError("Non-provider pilot roles must not receive provider secrets")
            if self.token_vault_master_key is not None:
                try:
                    key = base64.urlsafe_b64decode(self.token_vault_master_key.get_secret_value())
                except (ValueError, binascii.Error):
                    raise ValueError("Invalid real-user pilot vault key") from None
                if len(key) != 32:
                    raise ValueError("Invalid real-user pilot vault key")
        elif (
            self.environment == "real-user-pilot"
            or self.real_user_pilot_ingress_enabled
            or self.real_user_pilot_rate_key is not None
        ):
            raise ValueError("Real-user pilot requires explicit enablement")

        if self.temporary_pilot_enabled:
            origin = urlsplit(self.web_origin or "")
            if (
                self.environment != "pilot"
                or not self.temporary_pilot_synthetic_only
                or "database_url" not in self.model_fields_set
                or origin.scheme != "https"
                or not origin.hostname
                or origin.netloc != origin.hostname + (f":{origin.port}" if origin.port else "")
                or self.temporary_pilot_rate_key is None
                or len(self.temporary_pilot_rate_key.get_secret_value()) < 43
                or self.development_auth_enabled
                or self.dev_auth_bypass_enabled
                or self.session_dev_cookie_enabled
                or self.creator_auth_key is not None
                or self.instagram_integration_mode != "disabled"
                or self.instagram_auth_enabled
                or self.instagram_auth_signup_enabled
                or self.instagram_refresh_enabled
                or self.instagram_identity_probe_enabled
                or self.instagram_experimental_contract_probe_enabled
                or self.instagram_app_id is not None
                or self.instagram_app_secret is not None
                or self.token_vault_master_key is not None
                or self.pilot_email_allowlist
                or self.recommendation_fixture_enabled
                or self.llm_provider != "disabled"
                or self.mail_adapter != "capture"
            ):
                raise ValueError("Invalid temporary synthetic pilot configuration")
        elif (
            self.environment == "pilot"
            or self.temporary_pilot_synthetic_only
            or self.temporary_pilot_rate_key is not None
        ):
            raise ValueError("Temporary pilot configuration requires explicit enablement")

        if self.instagram_experimental_contract_probe_enabled:
            if self.environment != "development" or self.instagram_integration_mode != "real":
                raise ValueError("Experimental contract probe requires development real mode")
            if (
                self.instagram_auth_enabled
                or self.instagram_auth_signup_enabled
                or self.instagram_identity_probe_enabled
            ):
                raise ValueError(
                    "Experimental contract probe must run without authentication probes"
                )
            if (
                not self.instagram_app_id
                or not self.instagram_app_id.strip()
                or self.instagram_app_secret is None
                or not self.instagram_app_secret.get_secret_value().strip()
                or not self.instagram_authorization_url
                or not self.instagram_authorization_url.strip()
            ):
                raise ValueError(
                    "Experimental contract probe requires nonblank private configuration"
                )
        if self.instagram_identity_probe_enabled and (
            self.instagram_auth_enabled or self.instagram_auth_signup_enabled
        ):
            raise ValueError("Instagram probe cannot issue login sessions or create users")
        if self.instagram_identity_probe_enabled and (
            self.environment != "development" or self.instagram_integration_mode != "real"
        ):
            raise ValueError("Instagram identity probe requires development real mode")
        if (self.instagram_auth_enabled or self.instagram_auth_signup_enabled) and not (
            self.instagram_integration_mode == "real"
            and self.instagram_login_subject_verified
            and self.instagram_auth_enabled
            and self.instagram_app_id
            and self.instagram_app_id.strip()
            and len(self.instagram_app_id) <= 255
        ):
            raise ValueError("Instagram authentication requires verified real login subject")
        if self.dev_auth_bypass_enabled and self.environment != "development":
            raise ValueError("Development auth bypass requires development environment")
        if self.dev_auth_bypass_enabled and not self.web_origin:
            raise ValueError("Development auth bypass requires explicit web_origin")
        if self.instagram_integration_mode == "mock" and (
            self.environment != "development" or not self.instagram_mock_account_id
        ):
            raise ValueError("Mock authorization requires development and a test account")
        if self.instagram_integration_mode != "disabled":
            if not self.web_origin or self.instagram_redirect_uri != (
                self.web_origin + "/connect/instagram/callback"
            ):
                raise ValueError("Social callback must exactly match the configured web origin")
            callback = urlsplit(self.instagram_redirect_uri)
            if callback.scheme != "https" and not (
                self.environment == "development"
                and callback.scheme == "http"
                and callback.hostname in {"localhost", "127.0.0.1", "::1"}
            ):
                raise ValueError("Social callback requires HTTPS except local development")
            if self.token_vault_master_key is None and not (
                self.instagram_experimental_contract_probe_enabled
                and not self.instagram_contract_verified
            ):
                raise ValueError("Social authorization requires an encrypted vault")
        if self.instagram_integration_mode == "real":
            if not all(
                (
                    self.instagram_app_id,
                    self.instagram_app_secret,
                    self.instagram_authorization_url,
                    self.instagram_contract_verified
                    or self.instagram_experimental_contract_probe_enabled
                    or self.instagram_auth_enabled,
                )
            ):
                raise ValueError(
                    "Real social authorization requires an attested purpose and configuration"
                )
            if self.instagram_identity_probe_enabled and not self.instagram_contract_verified:
                raise ValueError("Identity probe requires verified contract")
            if (
                self.instagram_token_url != "https://api.instagram.com/oauth/access_token"
                or self.instagram_graph_base_url != "https://graph.instagram.com"
                or not re.fullmatch(r"v[0-9]+\.0", self.instagram_graph_api_version)
            ):
                raise ValueError("Invalid real social provider endpoints or version")
        if self.creator_auth_key is not None:
            try:
                Fernet(self.creator_auth_key.get_secret_value().encode())
            except (ValueError, TypeError) as error:
                raise ValueError("creator_auth_key must be a Fernet key") from error
        if self.environment == "production":
            if self.session_dev_cookie_enabled:
                raise ValueError("production forbids development session cookies")
            if self.development_auth_enabled or self.creator_auth_key is None:
                raise ValueError("production requires creator auth and disabled development auth")
            if not self.web_origin or not self.web_origin.startswith("https://"):
                raise ValueError("production requires an explicit HTTPS web_origin")
            if "database_url" not in self.model_fields_set:
                raise ValueError("production requires an explicit database_url")
        if self.session_dev_cookie_enabled and self.environment != "development":
            raise ValueError("development session cookies require development environment")
        if self.web_origin is not None:
            from urllib.parse import urlsplit

            origin = urlsplit(self.web_origin)
            if (
                origin.scheme not in ("http", "https")
                or not origin.hostname
                or "*" in origin.netloc
                or origin.username
                or origin.password
                or origin.path
                or origin.query
                or origin.fragment
            ):
                raise ValueError("web_origin must be a single HTTP(S) origin without a path")
            if self.environment != "development" and origin.scheme != "https":
                raise ValueError("HTTPS web_origin is required outside development")
            try:
                _ = origin.port
            except ValueError:
                raise ValueError("Invalid web_origin port") from None
        from app.identity.security import normalize_email

        try:
            self.pilot_email_allowlist = list(
                dict.fromkeys(normalize_email(email) for email in self.pilot_email_allowlist)
            )
            if self.email_sender_address is not None:
                self.email_sender_address = normalize_email(self.email_sender_address)
        except ValueError:
            raise ValueError("Invalid configured email address") from None
        if any("*" in email for email in self.pilot_email_allowlist):
            raise ValueError("Pilot admission requires exact email addresses")
        if (
            self.mail_adapter == "capture"
            and self.environment != "development"
            and not closed_pilot
            and not self.restricted_pilot_enabled
        ):
            raise ValueError("Capture mail requires development environment")
        if self.mail_adapter == "ses" and (not self.email_sender_address or not self.ses_region):
            raise ValueError("SES requires sender address and region")
        if self.ses_region is not None and not re.fullmatch(
            r"[a-z]{2}(?:-[a-z]+)+-[0-9]+", self.ses_region
        ):
            raise ValueError("Invalid SES region")
        if self.environment == "production" and (
            not self.pilot_email_allowlist or self.mail_adapter != "ses"
        ):
            raise ValueError("production requires exact pilot allowlist and SES delivery")
        if self.pilot_email_allowlist:
            try:
                key = base64.urlsafe_b64decode(
                    self.token_vault_master_key.get_secret_value()
                    if self.token_vault_master_key
                    else ""
                )
            except (ValueError, binascii.Error):
                raise ValueError("Email delivery requires a valid runtime vault key") from None
            if len(key) != 32:
                raise ValueError("Email delivery requires a valid runtime vault key")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
