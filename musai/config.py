from pydantic_settings import BaseSettings, EnvSettingsSource, SettingsConfigDict
from pydantic import field_validator

from musai import paths
from musai.version import VERSION

_DESKTOP = paths.MODE == paths.DESKTOP
_LOCAL_DB = f"sqlite:///{paths.DATABASE.as_posix()}" if _DESKTOP else "sqlite:///./musai_dev.db"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    @classmethod
    def settings_customise_sources(cls, settings_cls, init_settings, env_settings,
                                   dotenv_settings, file_secret_settings):
        """The desktop app reads no `.env` and only variables that start with MUSAI_.

        It runs on a professor's own computer, where a DATABASE_URL or GEMINI_API_KEY belongs to
        some other program: picking those up would open the wrong database or spend their key.
        """
        if _DESKTOP:
            return init_settings, EnvSettingsSource(settings_cls, env_prefix="MUSAI_")
        return init_settings, env_settings, dotenv_settings, file_secret_settings

    # Database — Replit injects DATABASE_URL automatically for its native Postgres.
    # Locally: set DATABASE_URL in .env, or leave blank to fall back to SQLite dev DB.
    # The desktop app keeps its own file in its data folder (musai/paths.py).
    database_url: str = _LOCAL_DB
    database_url_readonly: str = _LOCAL_DB

    # UACH credentials
    uach_username: str = ""
    uach_password: str = ""
    sega_username: str = ""
    sega_password: str = ""

    # Moodle hosts
    moodle_base_url_staging: str = "https://capacitacion.uach.mx"
    moodle_base_url_prod: str = "https://campusvirtual.uach.mx"
    moodle_development_space_enabled: bool = False
    sega_base_url: str = "https://sega.uach.mx/usuarios/sign_in"

    # Gemini — PAID key (the owner's own, no-train). Cost discipline lives in musai/ai/.
    gemini_api_key: str = ""
    # flash-lite: $0.30/1M in, $2.50/1M out — ~5x cheaper in / ~3x cheaper out than a full
    # Flash, and MUSAI's assistant work is lookups + short summaries, not reasoning.
    gemini_model: str = "gemini-3.5-flash-lite"

    # Workbook vision is a separate, UI-ready policy surface.  It defaults to the cheap model
    # benchmarked for MUSAI, caches structured evidence by content hash, and asks for a person
    # only on exceptions (uncertainty, an unreadable/wrong page, or an identity mismatch).
    workbook_ai_enabled: bool = True
    workbook_ai_model: str = "gemini-3.5-flash-lite"
    workbook_ai_cache_enabled: bool = True
    workbook_ai_cache_dir: str = str(paths.CACHE / "workbook-vision")
    #: The small cloud the desktop app signs in through.
    cloud_url: str = "https://musai-uach.replit.app"
    workbook_review_policy: str = "exceptions"  # exceptions | uncertain | all

    # Cost ceilings. Everything is counted in TOKENS, which we can measure exactly; dollars
    # are only estimated if the two price fields below are filled in from the billing console
    # (left at 0.0 = "report tokens, don't guess money").
    gemini_price_in_per_mtok: float = 0.0    # USD per 1M input tokens
    gemini_price_out_per_mtok: float = 0.0   # USD per 1M output tokens

    # SUSAI's daily limits, for each phone number. The owner's is higher but not endless: a faulty tool can loop
    # there too. Professors have no daily limit, only the month's usage below.
    ai_daily_tokens_admin: int = 1_500_000
    ai_daily_tokens_user: int = 600_000
    ai_daily_requests_admin: int = 400
    ai_daily_requests_user: int = 80

    # What each approved professor may use in a month, in millionths of a USD, tax and margin included
    # (musai/metering.py; the owner's decision, December 23, 2026). It starts again on `metering.RESET_DAY`.
    # At zero, AI actions are refused; courses and grades never are.
    usage_monthly_micro_usd: int = 1_500_000   # $1.50
    # On the desktop the cloud keeps the count.
    usage_enforce: bool = not _DESKTOP
    # New professors wait for the owner's approval before they can use the cockpit
    # (musai/access.py). Turning this off lets every verified professor in, as before.
    # On the desktop the cloud reviews who may sign in.
    access_review: bool = not _DESKTOP

    # The once-a-minute loop for scheduled grading and late windows kept the database awake
    # between visits. Off by default: the checks run after signed-in requests instead
    # (musai.coursedates.late_windows.maybe_check_on_request). An always-on runner may turn it on.
    background_loop: bool = False

    # Extra Chromium flags for every browser MUS+AI launches, space-separated. Empty locally.
    # The cloud sets CHROMIUM_ARGS="--disable-gpu": its servers have no graphics hardware, and
    # Chromium spent minutes retrying a GPU process that could not start (December 14, 2026).
    # Applied by musai.automation.browser_flags.install(). On the desktop it saves memory and
    # processor time for the same work (measured December 21, 2026).
    chromium_args: str = "--disable-gpu" if _DESKTOP else ""
    # An installed browser to drive instead of Playwright's own: "msedge" or "chrome". The desktop
    # app uses the Edge every Windows has, and falls back to Playwright's if Edge won't start.
    browser_channel: str = "msedge" if _DESKTOP else ""

    # Approved professors may create and change content in their own courses on a Moodle host
    # (aulas#, virtual#) through the Course Assistant: new content is hidden, removals take two
    # confirmations. COURSE_AUTHORING=false switches it off everywhere except the owner's
    # local Capacitación space (December 13, 2026).
    course_authoring: bool = True
    # Campus Virtual's portal (campusvirtual.uach.mx) is down (December 14, 2026). Settings still
    # lists it, unticked, with a note; MOODLE_PORTAL_DOWN=false removes the note when it is back.
    moodle_portal_down: bool = True

    # WhatsApp / Meta (SUSAI)
    whatsapp_verify_token: str = ""
    whatsapp_access_token: str = ""
    whatsapp_phone_number_id: str = ""
    whatsapp_app_secret: str = ""
    graph_api_version: str = "v23.0"
    # The owner's own WhatsApp number → recognized as the coordinator/admin (read-only analytics
    # over all his groups). Any form; matched canonically. Empty = no admin recognized.
    susai_admin_phone: str = ""

    # Google sign-in (professor identity). Empty client id/secret = auth NOT configured;
    # the cockpit then refuses to serve rather than falling open (see musai/web/auth.py).
    google_client_id: str = ""
    google_client_secret: str = ""
    # Signs the session cookie. MUST be overridden in .env / Replit Secrets:
    #   python -c "import secrets;print(secrets.token_urlsafe(32))"
    session_secret: str = ""
    # 🔴 The gate. The owner's instruction, 2026-08-13: only @uach.mx accounts, no exceptions
    # and no bypass list — a permissive rail is worse than none. Google's `hd` parameter only
    # hints the account chooser; this value is what actually refuses, server-side.
    allowed_email_domain: str = "uach.mx"
    admin_email: str = "" if _DESKTOP else "professor@uach.mx"
    admin_panel_password_hash: str = ""

    # 🔴 Recovery addresses — the answer to "the university owns my admin account, not me".
    # Comma-separated EXACT addresses (never a domain — `gmail.com` here would open MUSAI to
    # the planet). They pass the gate and are issued a session **as `admin_email`**: they are
    # aliases for the owner, not extra accounts. Signing in under a second identity would
    # create a second `Professor` row owning zero courses — a successful login into an empty
    # cockpit, which is not recovery — `auth._session_user()` is what prevents it.
    #
    # ⚠️ This is the allow-list escape hatch `auth._gate()` deliberately did NOT have between
    # 2026-08-13 and 2026-08-16. It exists now by the owner's explicit instruction, and it is
    # narrow on purpose: exact addresses, still requiring a Google-verified email.
    admin_recovery_emails: str = ""
    # Empty locally (the request's own base_url is used); the public origin in prod.
    app_base_url: str = ""

    # 🔴 Encrypts every professor's stored Moodle/SEGA password (musai/security/vault.py).
    # Empty = the vault refuses to store or read ANYTHING; it never falls back to plaintext.
    # Generate with:
    #   python -c "from musai.security.vault import generate_key; print(generate_key())"
    # Rotating it makes every already-stored password unreadable — they are re-entered, not
    # recovered. That is deliberate: the DB alone must never be enough to log in as someone.
    credential_key: str = ""

    # App
    # The version each job and error record carries. On a server: an optional deployment label or commit.
    diagnostics_release: str = VERSION if _DESKTOP else ""
    cockpit_password: str = "changeme"
    app_secret_key: str = "changeme-dev-key"
    timezone: str = "America/Chihuahua"
    # This setting is used by the legacy bulk messaging runner.
    dry_run: bool = True

    @property
    def auth_configured(self) -> bool:
        if _DESKTOP:  # signing in happens through the cloud, which holds the Google credentials
            return bool(self.session_secret)
        return bool(self.google_client_id and self.google_client_secret and self.session_secret)

    @property
    def owner_email(self) -> str:
        """The one identity every admin path resolves to. Courses are scoped to this row."""
        return (self.admin_email or "").strip().lower()

    @property
    def recovery_addresses(self) -> tuple[str, ...]:
        """Exact addresses that may sign in as the owner. Empty by default."""
        return tuple(
            part.strip().lower()
            for part in (self.admin_recovery_emails or "").split(",")
            if part.strip()
        )

    def is_recovery_address(self, email: str) -> bool:
        return (email or "").strip().lower() in self.recovery_addresses

    def is_admin_email(self, email: str) -> bool:
        """Admin = the owner's address, or an alias for it. Never self-grantable."""
        addr = (email or "").strip().lower()
        return bool(addr) and (addr == self.owner_email or self.is_recovery_address(addr))

    @field_validator("sega_username", mode="before")
    @classmethod
    def _default_sega_user(cls, v, info):
        if not v:
            return info.data.get("uach_username", "")
        return v

    @field_validator("sega_password", mode="before")
    @classmethod
    def _default_sega_pass(cls, v, info):
        if not v:
            return info.data.get("uach_password", "")
        return v

    @field_validator("workbook_review_policy")
    @classmethod
    def _valid_workbook_review_policy(cls, value: str):
        normalized = str(value or "").strip().lower()
        if normalized not in {"exceptions", "uncertain", "all"}:
            raise ValueError(
                "WORKBOOK_REVIEW_POLICY must be exceptions, uncertain, or all.")
        return normalized


settings = Settings()
