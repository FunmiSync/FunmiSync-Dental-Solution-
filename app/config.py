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
    # Two Redis servers (app/infrastructure/queue.py). REDIS_URL: the work that must not be lost
    # (job queues, pacing, rate limits, sign-in attempts); its server evicts nothing. REDIS_CACHE_URL:
    # what can be built again (page caches, live screen updates); its server evicts the entries
    # that have a lifetime when full (volatile-lru). Empty: both are the server at REDIS_URL.
    redis_url: str = Field(...)
    redis_cache_url: str = Field(default="")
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
    # NexHealth's Synchronizer API: how FumiSync reaches Dentrix, Eaglesoft and Dentrix Enterprise
    # (integrations.practice.nexhealth). One key for FumiSync, not one per clinic: the sandbox key
    # while testing, the production key only where real clinics run (owner, 2026-12-16). Sandbox
    # and production share the base URL; the key alone decides which one is reached. Empty: those
    # systems cannot be reached, and their clinics wait.
    nexhealth_api_key: str = Field(default="")
    nexhealth_base_url: str = Field(default="https://nexhealth.info")
    # NexHealth's webhooks (owner, 2026-12-16: the clinics' changes and our bookings' results come
    # by webhook; a read every 30 minutes catches what one missed). The endpoint is made once
    # (tools.installed_systems webhook-endpoint), which shows its id and secret once: the id to
    # subscribe each practice, the secret to check every message's signature. Empty: messages are
    # turned away and no practice is subscribed; the 30-minute read still brings the changes.
    nexhealth_webhook_endpoint_id: str = Field(default="")
    nexhealth_webhook_secret: str = Field(default="")
    # Stedi, the clearinghouse that carries FumiSync's insurance eligibility checks to the insurers
    # (integrations.eligibility.stedi). One key for FumiSync, for every clinic (owner, 2026-12-15).
    # A test key (it starts "test_") takes only Stedi's own mock patients and costs nothing; a
    # production key reaches real insurers and every answer is paid for, so it goes only where real
    # clinics run. Empty: no check is sent, and each one says FumiSync is not connected yet.
    stedi_api_key: str = Field(default="")
    stedi_base_url: str = Field(default="https://healthcare.us.stedi.com/2026-06-01")
    # Stedi's list of the insurers it reaches (its Payer Network), an older part of the same API.
    stedi_payers_url: str = Field(default="https://healthcare.us.stedi.com/2024-04-01")
    # The US national NPI registry's public API (integrations.npi.nppes): read when a clinic's admin
    # types the clinic's NPI, to show the name insurers know it by. No key: it is a public list.
    npi_registry_url: str = Field(default="https://npiregistry.cms.hhs.gov/api/")
    # How long a row a dental system sent that FumiSync could not read is kept for our team, at
    # most (services.quarantine; owner, 2026-12-16: 14 days). Our team is told before it goes.
    quarantine_keep_days: int = Field(default=14, ge=1, le=90)
    # Where a clinic's IT downloads the sync program, linked from the settings page and the install
    # key email. Empty: no link is shown; FumiSync's team sends it with the key.
    sync_program_download_url: str = Field(default="")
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
