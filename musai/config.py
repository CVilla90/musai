from pydantic_settings import BaseSettings, EnvSettingsSource, SettingsConfigDict
from pydantic import field_validator

from musai import paths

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
    #: The Windows installer's address. Empty: the public page says the download is coming soon.
    desktop_download_url: str = ""
    workbook_review_policy: str = "exceptions"  # exceptions | uncertain | all

    # Cost ceilings. Everything is counted in TOKENS, which we can measure exactly; dollars
    # are only estimated if the two price fields below are filled in from the billing console
    # (left at 0.0 = "report tokens, don't guess money").
    gemini_price_in_per_mtok: float = 0.0    # USD per 1M input tokens
    gemini_price_out_per_mtok: float = 0.0   # USD per 1M output tokens

    # Daily budgets, per actor per day. The admin cap is high but NOT infinite: a runaway
    # tool loop in the owner's own session is exactly the failure this is here to stop.
    ai_daily_tokens_admin: int = 1_500_000
    # A Course Assistant proposal in a real course sends about 13,000 input tokens (the course
    # outline and its activity list), so 50,000 allowed only ~4 requests a day (measured December
    # 13, 2026). 600,000 is ~45 proposals, about $0.20 a day on flash-lite; the one-time
    # pilot credit (metering) still caps the total.
    ai_daily_tokens_user: int = 600_000
    ai_daily_requests_admin: int = 400
    #: On the desktop one group's grading can be a hundred requests; the relay's credit is the limit.
    ai_daily_requests_user: int = 400 if _DESKTOP else 80
    #: The relay counts every trip to Google, and one question can take several.
    ai_daily_relay_calls: int = 1500

    # Monthly free MUSAI usage per professor, in millionths of a USD. $0.10 buys roughly 100
    # assistant questions or 8 course restores — see musai/metering.py for the arithmetic.
    # 🔴 Not enforced by default. The durations behind the estimate have never been measured
    # over a real month, and refusing a colleague's restore on a guess is worse than an
    # overspend of a few cents. The DAILY token budget already stops a runaway loop, which is
    # the failure that actually burns money. Flip this on once the ledger has real rows.
    usage_free_micro_usd: int = 100_000      # $0.10
    # Pilot credit (the owner's decision, December 13, 2026): a ONE-TIME allowance per account,
    # $1 for an accepted professor and $10 for the owner. Recorded usage plus the 15% safety
    # cushion draws it down. At zero, AI actions are refused; courses and grades never are.
    credit_user_micro_usd: int = 1_000_000     # $1.00
    credit_admin_micro_usd: int = 10_000_000   # $10.00
    # On the desktop the cloud keeps the credit; the daily token limits above still apply there.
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
    diagnostics_release: str = ""  # Optional deployment label or Git commit SHA for diagnostics.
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
