"""
Pydantic configuration models — loaded from config/config.yaml
"""
from __future__ import annotations

from typing import Annotated, List, Optional, Literal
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
    require_https: bool = False


class DiscoveryConfig(BaseModel):
    enabled: bool = True
    model: str = ""  # Blank inherits Codex config.toml, then the CLI default.
    reasoning_effort: Literal["none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"] | None = None
    codex_command: str = "codex"  # Command on PATH or full executable path.
    codex_timeout: int = Field(default=180, ge=1, le=600)
    max_steps: int = Field(default=15, ge=1, le=50)
    timeout: int = Field(default=30, ge=1, le=120)
    headless: bool = True


class FinanceFolder(BaseModel):
    name: str = Field(default="Finance Reports", min_length=1)
    parent_id: str = Field(default="root", pattern=r"^[\w-]+$")


class FinanceConfig(BaseModel, extra="forbid"):
    enabled: bool = False
    folder: FinanceFolder = Field(default_factory=FinanceFolder)
    processed_label: str = Field(default="FinanceReportsProcessed", pattern=r"^[\w/-]+$")
    lookback_days: int = Field(default=31, ge=1)


class AppConfig(BaseModel):
    finance_reports: FinanceConfig = Field(default_factory=FinanceConfig)
    gmail: GmailConfig = Field(default_factory=GmailConfig)
    email: EmailConfig = Field(default_factory=EmailConfig)
    drive: DriveConfig
    naming: NamingConfig = Field(default_factory=NamingConfig)
    notifications: NotificationsConfig = Field(default_factory=NotificationsConfig)
    error_handling: ErrorHandlingConfig = Field(default_factory=ErrorHandlingConfig)
    processing: ProcessingConfig = Field(default_factory=ProcessingConfig)
    vendors: VendorsConfig = Field(default_factory=VendorsConfig)
    discovery: DiscoveryConfig = Field(default_factory=DiscoveryConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)
