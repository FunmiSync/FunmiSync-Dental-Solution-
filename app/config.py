from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic import Field, field_validator
from decimal import Decimal
from urllib.parse import urlsplit

class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file='.env', env_file_encoding='utf-8', case_sensitive=False)
    database_username: str = Field(...)
    database_password: str = Field(...)
    database_hostname: str = Field(...)
    database_portname: str = Field(...)
    database_name: str = Field(...)
    secret_key: str = Field(...)
    algorithm: str = Field(...)
    access_token_expire_minutes: int = Field(...)
    refresh_token_expire_days: int = Field(...)
    encryption_key: str = Field(...)
    hash_key: str | None = Field(default=None)
    invite_ttl_hours: int = Field(...)
    redis_url: str = Field(...)
    backend_base_url: str = Field(...)
    google_client_id: str = Field(...)
    toroforge_network: str = Field(...)
    toroforge_base_url: str = Field(...)
    toroforge_connectw_url: str = Field(...)
    toroforge_payment_url: str = Field(default='https://www.toronet.org')
    toroforge_deployer_url: str = Field(...)
    toroforge_admin: str = Field(...)
    toroforge_adminpwd: str = Field(...)
    # Where every card top-up is paid: FumiSync's own project wallet at ToroForge (owner,
    # 2026-12-10). Customers' wallets are balances in FumiSync's ledger, not ToroForge wallets.
    # Empty means the admin address above, which is that wallet.
    toroforge_project_address: str = ""
    cors_origins: list[str] = ['https://www.fumisync.com']
    # Every FumiSync email goes through one provider's SMTP server (Resend, SendGrid, Gmail...),
    # sent by the worker only (services.account_emails, services.alert_emails), never the API.
    # Leave SMTP_HOST unset and no email is sent; in-app notifications still are.
    smtp_host: str | None = Field(default=None)
    smtp_port: int = Field(default=587)  # 587 STARTTLS, 465 TLS
    smtp_username: str | None = Field(default=None)
    smtp_password: str | None = Field(default=None)
    # Who emails come from, e.g. "FumiSync <notifications@notify.fumisync.com>", and where replies
    # go, e.g. support@fumisync.com. EMAIL_FROM falls back to ALERT_EMAIL_FROM (its old name).
    email_from: str | None = Field(default=None)
    email_reply_to: str | None = Field(default=None)
    alert_email_from: str | None = Field(default=None)
    # Clinic alert emails stay off until this is true, even once SMTP is set up for sign-up codes
    # and invites (owner, 2026-12-08: no live alerts for now). In-app alerts are not affected.
    alert_emails_enabled: bool = Field(default=False)
    frontend_base_url: str = Field(default="https://www.fumisync.com")  # linked from emails
    # Seconds between two calls to one OpenDental database, at least, across every FumiSync
    # process: OpenDental takes one a second per customer key (0.5 with its Enterprise plan).
    # 0 sends at once (the tests only).
    opendental_pace_seconds: float = Field(default=1.0, ge=0)
    # FumiSync's fee on a wallet top-up, paid by the customer on top of the amount (owner,
    # 2026-12-09; services.billing.funding_fees). Both 0, so no fee, until switched on.
    funding_card_fee_rate: Decimal = Field(default=Decimal("0"), ge=0, le=1)  # 0.003 is 0.3%
    funding_bank_fee_usd: Decimal = Field(default=Decimal("0"), ge=0)         # 1.00 is $1 a bank top-up
    @field_validator("cors_origins")
    @classmethod
    def trusted_origins(cls, origins):
        cleaned = []
        for origin in origins:
            parsed = urlsplit(origin)
            if (parsed.scheme not in {"http", "https"} or not parsed.netloc
                or parsed.username or parsed.password or parsed.path not in {"", "/"}
                or parsed.query or parsed.fragment or "*" in origin):
                raise ValueError("CORS origins must be explicit HTTP(S) origins")
            cleaned.append(origin.rstrip("/"))
        return cleaned

settings = Settings()
