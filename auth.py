"""One-time Gmail authorization. Run on a computer with a browser:

    python auth.py

Needs credentials.json here. Writes data/token.enc (encrypted) and, if missing,
adds TOKEN_ENCRYPTION_KEY to .env.
"""
import os
from pathlib import Path

from dotenv import load_dotenv
from google_auth_oauthlib.flow import InstalledAppFlow

from app.config import env_bool, gmail_scopes
from app.security import new_key, write_encrypted


def main():
    env = Path(".env")
    if not env.exists():
        raise SystemExit("Create .env first:  cp .env.example .env")
    load_dotenv(env)
    key = os.getenv("TOKEN_ENCRYPTION_KEY", "").strip()
    if not key:
        key = new_key()
        lines = [l for l in env.read_text().splitlines() if not l.startswith("TOKEN_ENCRYPTION_KEY=")]
        env.write_text("\n".join(lines + [f"TOKEN_ENCRYPTION_KEY={key}"]) + "\n")
        print("Added TOKEN_ENCRYPTION_KEY to .env")
    env.chmod(0o600)
    scopes = gmail_scopes(env_bool("ENABLE_FILTER_SUGGESTIONS", True))
    flow = InstalledAppFlow.from_client_secrets_file("credentials.json", scopes)
    creds = flow.run_local_server(port=0)
    data = Path("data")
    data.mkdir(mode=0o700, exist_ok=True)
    write_encrypted(data / "token.enc", creds.to_json(), key)
    print("Saved data/token.enc. Keep it and .env private.")


if __name__ == "__main__":
    main()
