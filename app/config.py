"""All settings come from environment variables and are validated at startup."""
import os
from dataclasses import dataclass
from datetime import time
from pathlib import Path
from zoneinfo import ZoneInfo


def gmail_scopes(enable_filters: bool) -> list[str]:
    # Note: gmail.modify also permits sending. The bot only sends after you confirm.
    scopes = ["https://www.googleapis.com/auth/gmail.modify"]
    if enable_filters:
        scopes.append("https://www.googleapis.com/auth/gmail.settings.basic")
    return scopes


def env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name, "").strip().lower()
    if not value:
        return default
    if value in ("true", "1", "yes"):
        return True
    if value in ("false", "0", "no"):
        return False
    raise SystemExit(f"{name} must be true or false")


def _number(name, default, cast, low, high):
    raw = os.getenv(name, "").strip() or str(default)
    try:
        value = cast(raw)
    except ValueError:
        raise SystemExit(f"{name} must be a number") from None
    if not low <= value <= high:
        raise SystemExit(f"{name} must be between {low} and {high}")
    return value


def _required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise SystemExit(f"Missing required setting {name} (see .env.example)")
    return value


@dataclass(frozen=True)
class Config:
    bot_token: str
    owner_id: int
    anthropic_key: str
    token_key: str
    data_dir: Path
    tz: ZoneInfo
    digest_time: time
    triage_model: str
    assistant_model: str
    triage_max: int
    max_items: int
    auto_trash_confidence: float
    protected: tuple[str, ...]
    enable_filters: bool
    filter_suggest_after: int
    enable_assistant: bool
    enable_send: bool
    daily_question_limit: int
    daily_send_limit: int
    healthcheck_url: str
    rules: str

    @property
    def scopes(self) -> list[str]:
        return gmail_scopes(self.enable_filters)

    @classmethod
    def load(cls) -> "Config":
        data_dir = Path(os.getenv("DATA_DIR", "data"))
        tz = ZoneInfo(os.getenv("TIMEZONE", "").strip() or "UTC")
        try:
            hour, minute = map(int, (os.getenv("DIGEST_TIME", "").strip() or "20:00").split(":"))
            digest = time(hour, minute, tzinfo=tz)
        except ValueError:
            raise SystemExit("DIGEST_TIME must look like 20:00") from None
        owner = _required("TELEGRAM_OWNER_ID")
        if not owner.isdigit():
            raise SystemExit("TELEGRAM_OWNER_ID must be your numeric user ID")
        health = os.getenv("HEALTHCHECK_URL", "").strip()
        if health and not health.startswith("https://"):
            raise SystemExit("HEALTHCHECK_URL must start with https://")
        rules_file = data_dir / "triage_rules.txt"
        rules = rules_file.read_text(encoding="utf-8").strip() if rules_file.exists() else ""
        return cls(
            bot_token=_required("TELEGRAM_BOT_TOKEN"),
            owner_id=int(owner),
            anthropic_key=_required("ANTHROPIC_API_KEY"),
            token_key=_required("TOKEN_ENCRYPTION_KEY"),
            data_dir=data_dir,
            tz=tz,
            digest_time=digest,
            triage_model=os.getenv("TRIAGE_MODEL", "").strip() or "claude-haiku-5-5",
            assistant_model=os.getenv("ASSISTANT_MODEL", "").strip() or "claude-opus-5-5",
            triage_max=_number("TRIAGE_MAX", 40, int, 1, 200),
            max_items=_number("MAX_ITEMS", 10, int, 1, 25),
            auto_trash_confidence=_number("AUTO_TRASH_CONFIDENCE", 0.95, float, 0.5, 1.01),
            protected=tuple(
                s.strip().lower().replace('"', "")
                for s in os.getenv("PROTECTED_SENDERS", "").split(",")
                if s.strip()
            ),
            enable_filters=env_bool("ENABLE_FILTER_SUGGESTIONS", True),
            filter_suggest_after=_number("FILTER_SUGGEST_AFTER", 3, int, 2, 100),
            enable_assistant=env_bool("ENABLE_ASSISTANT", True),
            enable_send=env_bool("ENABLE_SEND", True),
            daily_question_limit=_number("DAILY_QUESTION_LIMIT", 40, int, 1, 1000),
            daily_send_limit=_number("DAILY_SEND_LIMIT", 20, int, 0, 200),
            healthcheck_url=health,
            rules=rules,
        )
