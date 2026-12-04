"""Log redaction, text sanitising and encryption of the Gmail token at rest."""
import logging
import os
import re
import unicodedata
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

_PATTERNS = [
    re.compile(r"\d{6,12}:[A-Za-z0-9_-]{30,}"),  # Telegram bot token
    re.compile(r"sk-ant-[A-Za-z0-9_-]{10,}"),  # Anthropic key
    re.compile(r"ya29\.[A-Za-z0-9_.-]+"),  # Google access token
    re.compile(r"1//[A-Za-z0-9_-]{20,}"),  # Google refresh token
]


def redact(text: str, secrets: tuple[str, ...] = ()) -> str:
    for secret in secrets:
        if secret:
            text = text.replace(secret, "[REDACTED]")
    for pattern in _PATTERNS:
        text = pattern.sub("[REDACTED]", text)
    return text


class RedactingFormatter(logging.Formatter):
    def __init__(self, secrets: tuple[str, ...]):
        super().__init__("%(asctime)s %(levelname)s %(name)s: %(message)s")
        self.secrets = secrets

    def format(self, record):  # covers the message and any traceback
        return redact(super().format(record), self.secrets)


def setup_logging(secrets: tuple[str, ...]) -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(RedactingFormatter(secrets))
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    # HTTP clients log full URLs, and Telegram URLs contain the bot token.
    for noisy in ("httpx", "httpx2", "httpcore", "httpcore2", "apscheduler"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def clean_text(text: str) -> str:
    """Drop control and invisible/bidirectional characters so a preview can't mislead."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return "".join(
        c for c in text if c in "\n\t" or unicodedata.category(c) not in ("Cc", "Cf", "Co", "Cs")
    )


def one_line(text: str) -> str:
    return " ".join(clean_text(text).split())


def defang(text: str) -> str:
    """Stop links in AI-written text from being tappable (guards against injected phishing)."""
    text = re.sub(r"(?i)\b(https?|ftp|tg)://", r"\1[:]//", text)
    return re.sub(r"(?i)\bwww\.", "www[.]", text)


def new_key() -> str:
    return Fernet.generate_key().decode()


def write_encrypted(path: Path, plaintext: str, key: str) -> None:
    data = Fernet(key.encode()).encrypt(plaintext.encode())
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def read_encrypted(path: Path, key: str) -> str:
    try:
        return Fernet(key.encode()).decrypt(path.read_bytes()).decode()
    except (InvalidToken, ValueError):
        raise SystemExit(
            f"Cannot decrypt {path.name}: TOKEN_ENCRYPTION_KEY does not match the one "
            "used by auth.py."
        ) from None
