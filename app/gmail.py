"""Gmail access. All calls are blocking; the bot runs them in worker threads."""
import base64
import json
import re
import threading
from email.message import EmailMessage
from email.utils import getaddresses, parseaddr
from html.parser import HTMLParser

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

from app.security import clean_text, one_line, read_encrypted, write_encrypted

MESSAGE_ID = re.compile(r"[0-9a-fA-F]{10,32}")
ADDRESS = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+")


class _Text(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts, self.skip = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "head"):
            self.skip += 1

    def handle_endtag(self, tag):
        if tag in ("script", "style", "head") and self.skip:
            self.skip -= 1

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def extract_body(payload: dict, limit: int) -> str:
    found: dict[str, str] = {}

    def walk(part):
        mime = part.get("mimeType", "")
        data = part.get("body", {}).get("data")
        if data and mime in ("text/plain", "text/html") and not part.get("filename"):
            raw = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))
            found.setdefault(mime, raw.decode("utf-8", "ignore"))
        for child in part.get("parts") or []:
            walk(child)

    walk(payload)
    text = found.get("text/plain", "")
    if not text.strip() and "text/html" in found:
        parser = _Text()
        parser.feed(found["text/html"])
        text = " ".join(parser.parts)
    return one_line(text)[:limit]


def parse_message(msg: dict, body_limit: int = 0) -> dict:
    headers = {}
    for h in msg["payload"].get("headers", []):
        headers.setdefault(h["name"].lower(), h["value"])
    email = {
        "id": msg["id"],
        "thread_id": msg.get("threadId", ""),
        "from": one_line(headers.get("from", "")),
        "reply_to": one_line(headers.get("reply-to", "")),
        "subject": one_line(headers.get("subject", "")) or "(no subject)",
        "date": one_line(headers.get("date", "")),
        "message_id": one_line(headers.get("message-id", "")),
        "references": one_line(headers.get("references", "")),
        "snippet": one_line(msg.get("snippet", "")),
        "labels": msg.get("labelIds", []),
    }
    if body_limit:
        email["body"] = extract_body(msg["payload"], body_limit) or email["snippet"]
    return email


def sender_address(email: dict) -> str:
    return parseaddr(email["from"])[1].lower()


def build_reply(original: dict, body: str) -> dict:
    """Build a reply. The recipient comes from the original email, never from the AI."""
    source = original["reply_to"] or original["from"]
    addresses = [a for _, a in getaddresses([source]) if a]
    if len(addresses) != 1 or not ADDRESS.fullmatch(addresses[0]):
        raise ValueError("That email has no single, valid reply address.")
    to = addresses[0]
    subject = original["subject"]
    if not subject.lower().startswith("re:"):
        subject = f"Re: {subject}"
    body = clean_text(body).strip()

    mime = EmailMessage()
    mime["To"] = to
    mime["Subject"] = subject[:300]
    if original["message_id"]:
        mime["In-Reply-To"] = original["message_id"]
        mime["References"] = f"{original['references']} {original['message_id']}".strip()[-900:]
    mime.set_content(body)
    sender = sender_address(original)
    return {
        "to": to,
        "subject": subject[:300],
        "body": body,
        "thread_id": original["thread_id"],
        "raw": base64.urlsafe_b64encode(mime.as_bytes()).decode(),
        "redirected_from": sender if sender and sender != to.lower() else "",
    }


class Gmail:
    def __init__(self, token_path, key: str, scopes: list[str]):
        self.path, self.key, self.scopes = token_path, key, scopes
        self.lock = threading.Lock()
        self.creds = None

    def _credentials(self):
        with self.lock:
            if self.creds is None:
                if not self.path.exists():
                    raise SystemExit(f"{self.path} not found. Run auth.py on your computer.")
                info = json.loads(read_encrypted(self.path, self.key))
                missing = set(self.scopes) - set(info.get("scopes") or [])
                if missing:
                    raise SystemExit("Gmail token is missing permissions. Run auth.py again.")
                self.creds = Credentials.from_authorized_user_info(info, self.scopes)
            if not self.creds.valid:
                self.creds.refresh(Request())
                write_encrypted(self.path, self.creds.to_json(), self.key)
            return self.creds

    def _users(self):
        # A fresh service per call: the underlying HTTP client is not thread-safe.
        return build("gmail", "v1", credentials=self._credentials(), cache_discovery=False).users()

    def check(self) -> str:
        return self._users().getProfile(userId="me").execute(num_retries=3)["emailAddress"]

    def search_ids(self, query: str, limit: int) -> tuple[list[str], int]:
        users, ids, page, estimate = self._users(), [], None, 0
        while len(ids) < limit:
            res = users.messages().list(
                userId="me", q=query, maxResults=min(500, limit - len(ids)), pageToken=page
            ).execute(num_retries=3)
            estimate = estimate or res.get("resultSizeEstimate", 0)
            ids += [m["id"] for m in res.get("messages", [])]
            page = res.get("nextPageToken")
            if not page:
                break
        return ids, max(estimate, len(ids))

    def get(self, message_id: str, body_limit: int = 0) -> dict:
        if not MESSAGE_ID.fullmatch(message_id):
            raise ValueError("Invalid message id")
        kwargs = {"format": "full"} if body_limit else {
            "format": "metadata",
            "metadataHeaders": ["From", "Reply-To", "Subject", "Date", "Message-ID", "References"],
        }
        msg = self._users().messages().get(userId="me", id=message_id, **kwargs).execute(
            num_retries=3
        )
        return parse_message(msg, body_limit)

    def search(self, query: str, limit: int, body_limit: int = 0) -> tuple[list[dict], int]:
        ids, total = self.search_ids(query, limit)
        return [self.get(i, body_limit) for i in ids], total

    def _modify(self, ids: list[str], add: list[str], remove: list[str]) -> None:
        for i in range(0, len(ids), 1000):
            self._users().messages().batchModify(
                userId="me",
                body={"ids": ids[i : i + 1000], "addLabelIds": add, "removeLabelIds": remove},
            ).execute(num_retries=3)

    def trash(self, ids):
        self._modify(ids, ["TRASH"], ["INBOX"])

    def restore(self, ids):
        self._modify(ids, ["INBOX", "UNREAD"], ["TRASH"])

    def mark_read(self, ids):
        self._modify(ids, [], ["UNREAD"])

    def send(self, draft: dict) -> None:
        # No automatic retries: a retry after a timeout could send the email twice.
        self._users().messages().send(
            userId="me", body={"raw": draft["raw"], "threadId": draft["thread_id"]}
        ).execute(num_retries=0)

    def save_draft(self, draft: dict) -> None:
        self._users().drafts().create(
            userId="me",
            body={"message": {"raw": draft["raw"], "threadId": draft["thread_id"]}},
        ).execute(num_retries=0)

    def create_trash_filter(self, address: str) -> None:
        self._users().settings().filters().create(
            userId="me",
            body={"criteria": {"from": address}, "action": {"addLabelIds": ["TRASH"]}},
        ).execute(num_retries=0)
