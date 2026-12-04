import asyncio
import base64
import email
import logging
from datetime import time
from types import SimpleNamespace as NS
from zoneinfo import ZoneInfo

import pytest
from telegram import Update
from telegram.ext import ApplicationHandlerStop

from app import security, triage
from app.assistant import TOOLS, Assistant
from app.bot import Bot, build_app
from app.config import Config
from app.gmail import build_reply, parse_message
from app.store import Store

OWNER = 42
TOKEN = "123456789:" + "A" * 35


def mail(**kw):
    base = {"id": "a" * 16, "thread_id": "t1", "from": "Sam <sam@example.com>", "reply_to": "",
            "subject": "Lunch", "date": "", "message_id": "<m@x>", "references": "",
            "snippet": "hi", "labels": [], "body": "hi"}
    return {**base, **kw}


class FakeGmail:
    def __init__(self):
        self.calls = []

    def get(self, mid, body_limit=0):
        return mail(id=mid)

    def search(self, q, limit, body_limit=0):
        return [mail()], 1

    def __getattr__(self, name):
        if name in ("send", "trash", "restore", "mark_read", "save_draft", "create_trash_filter"):
            return lambda *a: self.calls.append((name, a))
        raise AttributeError(name)


def config(tmp_path, **kw):
    values = dict(
        bot_token=TOKEN, owner_id=OWNER, anthropic_key="k", token_key=security.new_key(),
        data_dir=tmp_path, tz=ZoneInfo("UTC"), digest_time=time(20, 0, tzinfo=ZoneInfo("UTC")),
        triage_model="claude-haiku-5-5", assistant_model="claude-opus-5-5", triage_max=10,
        max_items=5, auto_trash_confidence=0.95, protected=("bank.com",), enable_filters=True,
        filter_suggest_after=3, enable_assistant=True, enable_send=True,
        daily_question_limit=5, daily_send_limit=1, healthcheck_url="", rules="")
    return Config(**{**values, **kw})


def make_bot(tmp_path, **kw):
    gmail = FakeGmail()
    return Bot(config(tmp_path, **kw), Store(":memory:"), gmail, None), gmail


class Query:
    def __init__(self, data):
        self.data, self.replies, self.markups, self.edits = data, [], [], []
        self.message = NS(reply_text=self._reply, reply_markup=None)

    async def answer(self, *a):
        pass

    async def _reply(self, text, **kw):
        self.replies.append(text)

    async def edit_message_reply_markup(self, markup):
        self.markups.append(markup)

    async def edit_message_text(self, text, **kw):
        self.edits.append(text)


def press(bot, data):
    q = Query(data)
    asyncio.run(bot.on_button(NS(callback_query=q), NS(bot=None)))
    return q


def update(user, chat, kind):
    return NS(effective_user=NS(id=user), effective_chat=NS(id=chat, type=kind))


@pytest.mark.parametrize("user,chat,kind", [(7, 7, "private"), (OWNER, -100, "group"), (7, OWNER, "private")])
def test_strangers_and_groups_are_blocked(tmp_path, user, chat, kind):
    bot, _ = make_bot(tmp_path)
    with pytest.raises(ApplicationHandlerStop):
        asyncio.run(bot.gate(update(user, chat, kind), None))


def test_owner_private_chat_allowed(tmp_path):
    bot, _ = make_bot(tmp_path)
    asyncio.run(bot.gate(update(OWNER, OWNER, "private"), None))


def test_application_builds_with_gate_first(tmp_path):
    bot, _ = make_bot(tmp_path, healthcheck_url="https://example.com/ping")
    app = build_app(bot.cfg, bot)
    assert min(app.handlers) == -1
    assert app.bot.defaults.link_preview_options.is_disabled


def reply_key(bot):
    return bot.store.add("reply", build_reply(mail(), "Friday works"), 60)


def test_send_needs_two_taps_and_runs_once(tmp_path):
    bot, gmail = make_bot(tmp_path)
    key = reply_key(bot)
    press(bot, f"s1:{key}")
    assert gmail.calls == []
    press(bot, f"s2:{key}")
    press(bot, f"s2:{key}")
    assert [c[0] for c in gmail.calls] == ["send"]


def test_daily_send_limit_and_disable_switch(tmp_path):
    bot, gmail = make_bot(tmp_path)
    press(bot, f"s2:{reply_key(bot)}")
    press(bot, f"s2:{reply_key(bot)}")
    assert len(gmail.calls) == 1
    off, gmail2 = make_bot(tmp_path, enable_send=False)
    press(off, f"s2:{reply_key(off)}")
    assert gmail2.calls == []


def test_expired_and_forged_buttons_do_nothing(tmp_path):
    bot, gmail = make_bot(tmp_path)
    old = bot.store.add("reply", build_reply(mail(), "x"), -1)
    for data in (f"s2:{old}", "ta:nope", "pt:nope", "f:nope", "t:../../x", "zz:1"):
        press(bot, data)
    assert gmail.calls == []


def test_buttons_survive_restart(tmp_path):
    key = Store(tmp_path / "db").add("undo", {"ids": ["1"]}, 60)
    assert Store(tmp_path / "db").take(key, "undo") == {"ids": ["1"]}


def test_action_kinds_cannot_be_swapped(tmp_path):
    bot, gmail = make_bot(tmp_path)
    key = bot.store.add("mark_read", {"ids": ["a" * 16]}, 60)
    press(bot, f"pt:{key}")
    assert gmail.calls == []


def test_reply_recipient_comes_from_email_only():
    d = build_reply(mail(reply_to="other@evil.example"), "ok")
    assert d["to"] == "other@evil.example" and d["redirected_from"] == "sam@example.com"
    sent = email.message_from_bytes(base64.urlsafe_b64decode(d["raw"]))
    assert sent["To"] == "other@evil.example" and sent["Cc"] is None and sent["Bcc"] is None
    for bad in ("a@x.com, b@y.com", "not-an-address", ""):
        with pytest.raises(ValueError):
            build_reply(mail(**{"from": bad}), "ok")


def test_header_injection_is_neutralised():
    parsed = parse_message({"id": "1", "payload": {"headers": [
        {"name": "Subject", "value": "hi\r\nBcc: evil@x.com"}]}})
    d = build_reply(mail(subject=parsed["subject"]), "ok")
    assert email.message_from_bytes(base64.urlsafe_b64decode(d["raw"]))["Bcc"] is None


def test_html_only_email_is_readable():
    data = base64.urlsafe_b64encode(b"<style>x{}</style><p>Pay <b>now</b></p>").decode()
    parsed = parse_message({"id": "1", "payload": {"mimeType": "text/html", "headers": [],
                                                   "body": {"data": data}}}, 100)
    assert parsed["body"] == "Pay now"


def test_logs_redact_secrets():
    record = logging.LogRecord("x", logging.INFO, "", 0,
                               f"POST https://api.telegram.org/bot{TOKEN}/x sk-ant-abcdefghijkl", (), None)
    out = security.RedactingFormatter(()).format(record)
    assert TOKEN not in out and "sk-ant-abc" not in out


def test_token_encryption_roundtrip(tmp_path):
    key, path = security.new_key(), tmp_path / "token.enc"
    security.write_encrypted(path, "refresh-me", key)
    assert b"refresh-me" not in path.read_bytes() and path.stat().st_mode & 0o777 == 0o600
    assert security.read_encrypted(path, key) == "refresh-me"
    with pytest.raises(SystemExit):
        security.read_encrypted(path, security.new_key())


def test_only_confident_unprotected_junk_is_trashed():
    emails = [mail(id="1"), mail(id="2", labels=["STARRED"]), mail(id="3", **{"from": "a@bank.com"}),
              mail(id="4"), mail(id="5")]
    junk = lambda c: {"category": "junk", "confidence": c, "summary": ""}
    verdicts = {"1": junk(0.99), "2": junk(0.99), "3": junk(0.99), "4": junk(0.5)}
    groups = triage.sort_emails(emails, verdicts, ("bank.com",), 0.95)
    assert [e["id"] for e in groups["junk"]] == ["1"]
    assert [e["id"] for e in groups["action"]] == ["5"]


def block(**kw):
    return NS(**kw)


class FakeAI:
    def __init__(self, *responses):
        self.responses, self.requests = list(responses), []
        create = self._create
        self.messages = NS(create=create)
        self.beta = NS(messages=NS(create=create))

    async def _create(self, **kw):
        self.requests.append(kw)
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def test_classification_skips_thinking_blocks_and_fails_safe():
    ok = NS(stop_reason="end_turn", content=[block(type="thinking"), block(
        type="text", text='{"category":"junk","confidence":0.99,"summary":"ad"}')])
    cut = NS(stop_reason="max_tokens", content=[])
    assert asyncio.run(triage.classify_one(FakeAI(ok), "m", "", mail()))["category"] == "junk"
    assert asyncio.run(triage.classify_one(FakeAI(cut), "m", "", mail())) is None
    assert asyncio.run(triage.classify_one(FakeAI(RuntimeError()), "m", "", mail())) is None


async def inline(fn, *args):
    return fn(*args)


def test_model_cannot_act_only_propose():
    assert {t["name"] for t in TOOLS} == {"search_emails", "read_email", "draft_reply", "propose_cleanup"}
    calls = NS(stop_reason="tool_use", content=[
        block(type="tool_use", id="1", name="draft_reply", input={"message_id": "a" * 16, "body": "ok"}),
        block(type="tool_use", id="2", name="propose_cleanup", input={"action": "trash", "message_ids": ["b" * 16]}),
        block(type="tool_use", id="3", name="send_email", input={})])
    done = NS(stop_reason="end_turn", content=[block(type="text", text="Review below.")])
    gmail, ai = FakeGmail(), FakeAI(calls, done)
    text, proposals = asyncio.run(
        Assistant(ai, gmail, "claude-opus-5-5", ZoneInfo("UTC"), inline).ask("reply and clean"))
    assert gmail.calls == [] and [p["kind"] for p in proposals] == ["reply", "cleanup"]
    assert ai.requests[1]["messages"][2]["content"][2]["is_error"]
    assert ai.requests[0]["fallbacks"] == "default"


def test_failed_turn_leaves_history_clean():
    helper = Assistant(FakeAI(RuntimeError("boom")), FakeGmail(), "claude-haiku-5-5", ZoneInfo("UTC"), inline)
    with pytest.raises(RuntimeError):
        asyncio.run(helper.ask("hi"))
    assert helper.messages == []


def test_cleanup_excludes_protected(tmp_path):
    bot, _ = make_bot(tmp_path)
    query = bot.cleanup_query("promotions")
    assert "-is:starred" in query and "-is:important" in query and '-from:"bank.com"' in query


def test_ai_links_are_not_tappable():
    assert "http://" not in security.defang("see http://evil.test and www.evil.test")


def test_handled_email_leaves_bulk_list(tmp_path):
    bot, gmail = make_bot(tmp_path)
    key = bot.store.add("bulk", {"ids": ["a" * 16, "b" * 16]}, 60)
    press(bot, f"r:{'a' * 16}")
    press(bot, f"ta:{key}")
    assert gmail.calls[-1] == ("trash", (["b" * 16],))


def test_real_sdk_accepts_our_requests():
    """Runs the real Anthropic client against a fake server to check request shapes."""
    import json

    import anthropic
    import httpx2

    seen = []

    def handler(request):
        body = json.loads(request.content)
        seen.append((body, request.headers.get("anthropic-beta", "")))
        if "tools" not in body:
            content, stop = [{"type": "text", "text": '{"category":"read","confidence":1,"summary":"s"}'}], "end_turn"
        elif len(body["messages"]) == 1:
            content, stop = [{"type": "thinking", "thinking": "", "signature": "sig"},
                             {"type": "tool_use", "id": "tu_1", "name": "search_emails",
                              "input": {"query": "x"}}], "tool_use"
        else:
            content, stop = [{"type": "text", "text": "found one"}], "end_turn"
        return httpx2.Response(200, json={
            "id": "msg_1", "type": "message", "role": "assistant", "model": body["model"],
            "content": content, "stop_reason": stop, "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1}})

    async def run():
        client = anthropic.AsyncAnthropic(
            api_key="k", http_client=anthropic.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handler)))
        assert (await triage.classify_one(client, "claude-haiku-5-5", "", mail()))["category"] == "read"
        helper = Assistant(client, FakeGmail(), "claude-opus-5-5", ZoneInfo("UTC"), inline)
        assert (await helper.ask("find x"))[0] == "found one"

    asyncio.run(run())
    assert seen[-1][0]["fallbacks"] == "default" and "server-side-fallback" in seen[-1][1]
    assert seen[-1][0]["messages"][1]["content"][0]["signature"] == "sig"


def test_gmail_client_methods_exist():
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    users = build("gmail", "v1", credentials=Credentials("x"), cache_discovery=False).users()
    users.messages().send(userId="me", body={})
    users.messages().batchModify(userId="me", body={})
    users.drafts().create(userId="me", body={})
    users.settings().filters().create(userId="me", body={})
