"""
Pydantic configuration models — loaded from config/config.yaml
"""
from __future__ import annotations

from typing import Annotated, Dict, List, Optional, Literal
from pydantic import BaseModel, Field


class GmailConfig(BaseModel):
    credentials_secret: str = "GOOGLE_OAUTH_CLIENT_JSON"
    bws_config_file: str = "bws.json"  # Relative to the application config file.
    token_secret: str = "GOOGLE_OAUTH_AUTHORIZED_USER_JSON"
    token_bws_config_file: str = "bws-google-auth.json"


class TimeRangeConfig(BaseModel):
    enabled: bool = True
    days_back: int = 30
    start_date: Optional[str] = None
    end_date: Optional[str] = None


class EmailConfig(BaseModel):
    labels: List[str] = Field(default_factory=list)
    include_labels: List[str] = Field(default_factory=list)
    include_senders: List[str] = Field(default_factory=list)
    exclude_senders: List[str] = Field(default_factory=list)
    subject_keywords: List[str] = Field(default_factory=list)
    max_threads_per_run: int = 50
    mark_as_processed: bool = True
    processed_label: str = "receipts/processed"
    time_range: TimeRangeConfig = Field(default_factory=TimeRangeConfig)


class DriveConfig(BaseModel):
    base_folder_id: str
    create_year_folders: bool = True
    allowed_file_types: List[str] = Field(default_factory=lambda: ["application/pdf"])
    max_file_size_mb: int = 25


class NamingConfig(BaseModel):
    template: str = "{VENDOR}_{YYYY}_{MM}.pdf"
    max_length: int = Field(default=160, ge=60, le=240)
    sender_domain: bool = True
    sanitize_pattern: str = r'[^\w\-_. ]'


class EmailNotificationConfig(BaseModel):
    to_email: str = ""
    from_email: str = ""  # A sender on a Resend-verified domain.
    api_key_secret: str = Field(default="RESEND_API_KEY", min_length=1)
    bws_config_file: str = "bws.json"  # Relative to the application config file.
    timeout: int = Field(default=30, ge=1, le=120)


class TelegramConfig(BaseModel):
    chat_id: int | str = ""
    bot_token_secret: str = Field(default="TELEGRAM_BOT_TOKEN", min_length=1)
    bws_config_file: str = "bws.json"  # Relative to the application config file.
    timeout: int = Field(default=30, ge=1, le=120)


class NotificationsConfig(BaseModel):
    send_notifications: bool = True
    email: EmailNotificationConfig = Field(default_factory=EmailNotificationConfig)
    telegram: TelegramConfig = Field(default_factory=TelegramConfig)
    # Compatibility for deployments that have not moved thresholds into vendor YAML yet.
    recurring_bill_days: dict[str, Annotated[int, Field(ge=1, le=366)]] | None = None


class ErrorHandlingConfig(BaseModel):
    skip_failed_emails: bool = True
    max_consecutive_errors: int = 10


class ProcessingConfig(BaseModel):
    duplicate_check: bool = True


class AutoDetectionRule(BaseModel):
    name: str
    # Regex searched in the email body; capture group 1 is the value to process.
    url_pattern: str
    # Whether capture group 1 is Base64-encoded (decode before further processing).
    url_is_base64: bool = False
    # Regex to extract a UUID from the decoded / captured string.
    uuid_pattern: Optional[str] = None
    # Regex to extract the subdomain from the decoded / captured string.
    # Used when api_endpoint contains the {SUBDOMAIN} placeholder.
    subdomain_pattern: Optional[str] = None
    # API endpoint template; {UUID} and {SUBDOMAIN} are replaced at runtime.
    # When omitted the captured (or decoded) value is used directly as the PDF URL.
    api_endpoint: Optional[str] = None
    # Approved initial and redirect hosts for inline rules.
    allowed_hosts: List[str] = Field(default_factory=list)
    expected_content_type: str = "application/pdf"
    headers: Dict[str, str] = Field(default_factory=dict)
    timeout: int = 30
    max_retries: int = 3
    retry_delay: int = 2


class AutoDetectionConfig(BaseModel):
    enabled: bool = True
    rules: List[AutoDetectionRule] = Field(default_factory=list)


class LogFileConfig(BaseModel):
    enabled: bool = True
    path: str = "logs/receipt_scraper.log"
    max_bytes: int = 10_485_760  # 10 MB
    backup_count: int = 5


class LoggingConfig(BaseModel):
    level: str = "INFO"
    console: bool = True
    file: LogFileConfig = Field(default_factory=LogFileConfig)


class VendorsConfig(BaseModel):
    enabled: bool = True
    directory: str = "vendors"  # Relative to the application config file.


class DiscoveryConfig(BaseModel):
    enabled: bool = True
    model: str = ""  # Blank inherits Codex config.toml, then the CLI default.
    reasoning_effort: Literal["none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"] | None = None
    codex_command: str = "codex"  # Command on PATH or full executable path.
    codex_timeout: int = Field(default=180, ge=1, le=600)
    max_steps: int = Field(default=15, ge=1, le=50)
    timeout: int = Field(default=30, ge=1, le=120)
    headless: bool = True


class AppConfig(BaseModel):
    gmail: GmailConfig = Field(default_factory=GmailConfig)
    email: EmailConfig = Field(default_factory=EmailConfig)
    drive: DriveConfig
    naming: NamingConfig = Field(default_factory=NamingConfig)
    notifications: NotificationsConfig = Field(default_factory=NotificationsConfig)
    error_handling: ErrorHandlingConfig = Field(default_factory=ErrorHandlingConfig)
    processing: ProcessingConfig = Field(default_factory=ProcessingConfig)
    auto_detection: AutoDetectionConfig = Field(default_factory=AutoDetectionConfig)
    vendors: VendorsConfig = Field(default_factory=VendorsConfig)
    discovery: DiscoveryConfig = Field(default_factory=DiscoveryConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)
