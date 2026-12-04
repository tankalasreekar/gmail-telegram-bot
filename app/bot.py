"""Telegram interface. Every state-changing action goes through this file."""
import asyncio
import html
import logging
import re
import urllib.request
from datetime import datetime
from email.utils import parseaddr

import anthropic
from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Update
from telegram.constants import ParseMode
from telegram.ext import (
    AIORateLimiter,
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    Defaults,
    MessageHandler,
    TypeHandler,
    filters,
)

from app import triage
from app.assistant import Assistant
from app.config import Config
from app.gmail import MESSAGE_ID, Gmail, sender_address
from app.security import defang, one_line, setup_logging
from app.store import Store

log = logging.getLogger(__name__)

WEEK = 7 * 86400
SEND_TTL = 15 * 60
CLEANUP_CAP = 500
CLEANUP_RULES = {
    "promotions": "category:promotions older_than:7d in:inbox",
    "social": "category:social older_than:7d in:inbox",
    "updates": "category:updates older_than:30d in:inbox",
}
HELP = (
    "Ask me anything about your mail in plain English, e.g.\n"
    "• what did my bank send this week?\n"
    "• draft a reply to Sam saying Friday works\n\n"
    "/triage – AI triage of unread mail\n/unread – unread list\n"
    "/search <query> – Gmail search\n/cleanup – bulk-clean preview\n"
    "/new – forget the current conversation\n/log – recent actions"
)


def esc(text: str, limit: int) -> str:
    return html.escape(one_line(text)[:limit])


def keyboard(*rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(label, callback_data=data) for label, data in row] for row in rows]
    )


def email_buttons(mid: str) -> InlineKeyboardMarkup:
    return keyboard([("🗑 Trash", f"t:{mid}"), ("✅ Mark read", f"r:{mid}")])


class Bot:
    def __init__(self, cfg: Config, store: Store, gmail: Gmail, ai):
        self.cfg, self.store, self.gmail, self.ai = cfg, store, gmail, ai
        self.assistant = Assistant(ai, gmail, cfg.assistant_model, cfg.tz, asyncio.to_thread)

    def today(self) -> str:
        return datetime.now(self.cfg.tz).date().isoformat()

    # ---------- access control ----------

    def is_owner(self, update: Update) -> bool:
        user, chat = update.effective_user, update.effective_chat
        return bool(
            user and chat and user.id == self.cfg.owner_id
            and chat.type == "private" and chat.id == self.cfg.owner_id
        )

    async def gate(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        """Runs before every handler: anything not from you, in your private chat, stops here."""
        if not self.is_owner(update):
            raise ApplicationHandlerStop

    # ---------- listing and triage ----------

    async def send_list(self, bot, query: str, title: str):
        emails, total = await asyncio.to_thread(self.gmail.search, query, self.cfg.max_items)
        chat = self.cfg.owner_id
        if not emails:
            await bot.send_message(chat, f"{title}: nothing found 🎉")
            return
        await bot.send_message(chat, f"{title}: showing {len(emails)} of ~{total}")
        for e in emails:
            await bot.send_message(
                chat,
                f"<b>{esc(e['subject'], 100)}</b>\n{esc(e['from'], 60)}\n<i>{esc(e['snippet'], 120)}</i>",
                parse_mode=ParseMode.HTML, reply_markup=email_buttons(e["id"]),
            )
        ids = [e["id"] for e in emails if not triage.is_protected(e, self.cfg.protected)]
        if ids:
            key = self.store.add("bulk", {"ids": ids}, WEEK)
            await bot.send_message(
                chat, "Done reviewing? (starred, important and protected mail is kept)",
                reply_markup=keyboard([(f"🗑 Trash {len(ids)} of these", f"ta:{key}")]),
            )

    async def run_triage(self, bot):
        chat = self.cfg.owner_id
        emails, total = await asyncio.to_thread(
            self.gmail.search, "is:unread in:inbox", self.cfg.triage_max, 1500
        )
        if not emails:
            await bot.send_message(chat, "📭 No unread emails. Inbox zero 🎉")
            return
        verdicts = await triage.classify(self.ai, self.cfg.triage_model, self.cfg.rules, emails)
        g = triage.sort_emails(emails, verdicts, self.cfg.protected, self.cfg.auto_trash_confidence)
        junk, news = g["junk"], g["news"]
        if junk:
            await asyncio.to_thread(self.gmail.trash, [e["id"] for e in junk])
            self.store.audit("auto_trash", f"{len(junk)} emails")

        header = (
            f"📬 <b>Triage</b>: {len(emails)} unread → 🗑 {len(junk)} junk trashed · "
            f"❗ {len(g['action'])} need attention · 📖 {len(g['read'])} to read · "
            f"📰 {len(news)} newsletters"
        )
        failed = len(emails) - len(verdicts)
        if failed:
            header += f"\n⚠️ {failed} could not be classified and were left untouched."
        if total > len(emails):
            header += "\n(Older unread mail not included.)"
        await bot.send_message(chat, header, parse_mode=ParseMode.HTML)

        # The undo list goes first, so it arrives even if a later message fails.
        if junk:
            for start in range(0, len(junk), 25):
                part = junk[start : start + 25]
                key = self.store.add("undo", {"ids": [e["id"] for e in part]}, 30 * 86400)
                lines = "\n".join(
                    f"{n}. {esc(e['subject'], 50)} — {esc(parseaddr(e['from'])[0] or sender_address(e), 25)}"
                    for n, e in enumerate(part, 1)
                )
                buttons = [(f"↩️ {n}", f"u:{e['id']}") for n, e in enumerate(part, 1)]
                rows = [buttons[i : i + 5] for i in range(0, len(buttons), 5)]
                await bot.send_message(
                    chat, f"🗑 <b>Auto-trashed</b> (tap a number to restore)\n{lines}",
                    parse_mode=ParseMode.HTML,
                    reply_markup=keyboard(*rows, [("↩️ Undo all", f"ua:{key}")]),
                )

        for e in g["action"] + g["read"]:
            await bot.send_message(
                chat,
                f"{e['icon']} <b>{esc(e['subject'], 100)}</b>\n{esc(e['from'], 60)}\n"
                f"{html.escape(defang(one_line(e['summary'])))}",
                parse_mode=ParseMode.HTML, reply_markup=email_buttons(e["id"]),
            )
        if news:
            key = self.store.add("bulk", {"ids": [e["id"] for e in news]}, WEEK)
            lines = "\n".join(f"• {esc(e['subject'], 70)}" for e in news[:15])
            more = f"\n…and {len(news) - 15} more" if len(news) > 15 else ""
            await bot.send_message(
                chat, f"📰 <b>Newsletters</b>\n{lines}{more}", parse_mode=ParseMode.HTML,
                reply_markup=keyboard([(f"🗑 Trash all {len(news)} newsletters", f"ta:{key}")]),
            )

    # ---------- commands ----------

    async def start(self, update, ctx):
        await update.message.reply_text(HELP)

    async def cmd_triage(self, update, ctx):
        await update.message.reply_text("🔎 Reading your unread emails…")
        await self.run_triage(ctx.bot)

    async def cmd_unread(self, update, ctx):
        await self.send_list(ctx.bot, "is:unread in:inbox", "Unread")

    async def cmd_search(self, update, ctx):
        query = " ".join(ctx.args)[:500]
        if not query:
            await update.message.reply_text("Usage: /search from:boss newer_than:3d")
            return
        await self.send_list(ctx.bot, query, "Search")

    def cleanup_query(self, rule: str) -> str:
        keep = "".join(f' -from:"{p}"' for p in self.cfg.protected)
        return f"{CLEANUP_RULES[rule]} -is:starred -is:important{keep}"

    async def cmd_cleanup(self, update, ctx):
        for name in CLEANUP_RULES:
            ids, _ = await asyncio.to_thread(
                self.gmail.search_ids, self.cleanup_query(name), CLEANUP_CAP
            )
            if not ids:
                await update.message.reply_text(f"{name}: nothing to clean ✨")
                continue
            samples = [await asyncio.to_thread(self.gmail.get, i) for i in ids[:5]]
            listing = "\n".join(f"• {esc(e['subject'], 60)}" for e in samples)
            # Store the exact ids: confirming can never trash mail that arrived later.
            key = self.store.add("bulk", {"ids": ids}, 3600)
            await update.message.reply_text(
                f"<b>{name}</b>: {len(ids)} emails (starred, important and protected excluded)\n"
                f"Examples:\n{listing}",
                parse_mode=ParseMode.HTML,
                reply_markup=keyboard([(f"🗑 Trash these {len(ids)}", f"ta:{key}")]),
            )

    async def cmd_new(self, update, ctx):
        self.assistant.reset()
        await update.message.reply_text("🧹 Started a new conversation.")

    async def cmd_log(self, update, ctx):
        rows = self.store.recent_audit()
        text = "\n".join(
            f"{datetime.fromtimestamp(ts, self.cfg.tz):%m-%d %H:%M} {event} {detail}"
            for ts, event, detail in rows
        )
        await update.message.reply_text(text[:4000] or "No actions yet.")

    # ---------- plain English ----------

    async def on_text(self, update, ctx):
        if not self.cfg.enable_assistant:
            await update.message.reply_text(HELP)
            return
        if not self.store.use_quota("question", self.today(), self.cfg.daily_question_limit):
            await update.message.reply_text("Daily question limit reached. Commands still work.")
            return
        await ctx.bot.send_chat_action(self.cfg.owner_id, "typing")
        answer, proposals = await self.assistant.ask(update.message.text)
        answer = defang(answer)
        for i in range(0, min(len(answer), 12000), 4000):
            await update.message.reply_text(answer[i : i + 4000])
        for proposal in proposals:
            await self.show_proposal(ctx.bot, proposal)

    def reply_keyboard(self, key: str) -> InlineKeyboardMarkup:
        row = [("📤 Send…", f"s1:{key}")] if self.cfg.enable_send else []
        return keyboard(row + [("💾 Save draft", f"sd:{key}"), ("✖ Discard", f"sx:{key}")])

    async def show_proposal(self, bot, proposal: dict):
        chat = self.cfg.owner_id
        if proposal["kind"] == "reply":
            d = proposal["draft"]
            key = self.store.add("reply", d, SEND_TTL)
            warning = (
                f"⚠️ Replies go to a different address than the sender "
                f"({html.escape(d['redirected_from'])}). Check it.\n\n"
                if d["redirected_from"] else ""
            )
            # Plain, complete body: what you read here is exactly what gets sent.
            await bot.send_message(
                chat,
                f"{warning}✉️ <b>To:</b> {html.escape(d['to'])}\n"
                f"<b>Subject:</b> {html.escape(d['subject'])}\n\n"
                f"<pre>{html.escape(d['body'])}</pre>\n<i>Not sent. Expires in 15 minutes.</i>",
                parse_mode=ParseMode.HTML, reply_markup=self.reply_keyboard(key),
            )
            return
        emails, action = proposal["emails"], proposal["action"]
        key = self.store.add(action, {"ids": [e["id"] for e in emails]}, 3600)
        lines = "\n".join(
            f"• {'⭐ ' if triage.is_protected(e, self.cfg.protected) else ''}"
            f"{esc(e['subject'], 60)} — {esc(sender_address(e), 40)}"
            for e in emails
        )
        label = "🗑 Trash" if action == "trash" else "✅ Mark read"
        await bot.send_message(
            chat, f"Proposed (⭐ = protected):\n{lines}", parse_mode=ParseMode.HTML,
            reply_markup=keyboard([(f"{label} {len(emails)}", f"{'pt' if action == 'trash' else 'pr'}:{key}")]),
        )

    # ---------- buttons ----------

    async def on_button(self, update, ctx):
        q = update.callback_query
        action, _, arg = (q.data or "").partition(":")
        await q.answer()
        handler = {
            "t": self.btn_one, "r": self.btn_one, "u": self.btn_restore_one,
            "ua": self.btn_restore_all, "ta": self.btn_bulk, "pt": self.btn_bulk,
            "pr": self.btn_bulk, "s1": self.btn_send_ask, "s2": self.btn_send,
            "sb": self.btn_send_back, "sd": self.btn_save, "sx": self.btn_discard,
            "f": self.btn_filter,
        }.get(action)
        if handler:
            await handler(q, ctx, action, arg)

    async def expired(self, q):
        await q.edit_message_reply_markup(None)
        await q.message.reply_text("That button has expired or was already used.")

    async def btn_one(self, q, ctx, action, mid):
        if not MESSAGE_ID.fullmatch(mid):
            return
        email = await asyncio.to_thread(self.gmail.get, mid)
        if action == "r":
            await asyncio.to_thread(self.gmail.mark_read, [mid])
        else:
            await asyncio.to_thread(self.gmail.trash, [mid])
        self.store.audit("trash" if action == "t" else "mark_read", "1 email")
        self.store.drop_from_bulk(mid)
        if action == "r":
            await q.edit_message_text(f"✅ Marked read: {one_line(email['subject'])[:100]}")
            return
        await q.edit_message_text(
            f"🗑 Trashed: {one_line(email['subject'])[:100]}",
            reply_markup=keyboard([("↩️ Undo", f"u:{mid}")]),
        )
        await self.offer_filter(ctx.bot, sender_address(email))

    async def offer_filter(self, bot, sender: str):
        if not (self.cfg.enable_filters and sender):
            return
        if any(p in sender for p in self.cfg.protected):
            return
        if self.store.bump(f"sender:{sender}") != self.cfg.filter_suggest_after:
            return
        key = self.store.add("filter", {"address": sender}, WEEK)
        await bot.send_message(
            self.cfg.owner_id,
            f"You've trashed {self.cfg.filter_suggest_after} emails from {sender}. "
            "Create a Gmail filter so they go straight to Trash?",
            reply_markup=keyboard([("✅ Create filter", f"f:{key}")]),
        )

    async def btn_restore_one(self, q, ctx, action, mid):
        if not MESSAGE_ID.fullmatch(mid):
            return
        await asyncio.to_thread(self.gmail.restore, [mid])
        self.store.audit("restore", "1 email")
        self.store.drop_from_bulk(mid)
        markup = q.message.reply_markup
        rows = [[b for b in row if b.callback_data != q.data] for row in markup.inline_keyboard]
        rows = [r for r in rows if r]
        await q.edit_message_reply_markup(InlineKeyboardMarkup(rows) if rows else None)
        await q.message.reply_text("↩️ Restored to your inbox.")

    async def btn_restore_all(self, q, ctx, action, key):
        data = self.store.take(key, "undo")
        if not data:
            return await self.expired(q)
        await asyncio.to_thread(self.gmail.restore, data["ids"])
        self.store.audit("restore", f"{len(data['ids'])} emails")
        await q.edit_message_text(f"↩️ Restored {len(data['ids'])} emails (as unread)")

    async def btn_bulk(self, q, ctx, action, key):
        kind = {"ta": "bulk", "pt": "trash", "pr": "mark_read"}[action]
        data = self.store.take(key, kind)
        if not data:
            return await self.expired(q)
        ids = data["ids"]
        if kind == "mark_read":
            await asyncio.to_thread(self.gmail.mark_read, ids)
            self.store.audit("mark_read", f"{len(ids)} emails")
            await q.edit_message_text(f"✅ Marked {len(ids)} emails read")
            return
        await asyncio.to_thread(self.gmail.trash, ids)
        self.store.audit("trash", f"{len(ids)} emails")
        undo = self.store.add("undo", {"ids": ids}, 30 * 86400)
        await q.edit_message_text(
            f"🗑 Trashed {len(ids)} emails", reply_markup=keyboard([("↩️ Undo", f"ua:{undo}")])
        )

    async def btn_send_ask(self, q, ctx, action, key):
        draft = self.store.get(key, "reply")
        if not draft or not self.cfg.enable_send:
            return await self.expired(q)
        await q.edit_message_reply_markup(
            keyboard([(f"✅ Confirm send to {draft['to']}"[:60], f"s2:{key}")], [("⬅ Back", f"sb:{key}")])
        )

    async def btn_send_back(self, q, ctx, action, key):
        if not self.store.get(key, "reply"):
            return await self.expired(q)
        await q.edit_message_reply_markup(self.reply_keyboard(key))

    async def btn_send(self, q, ctx, action, key):
        if not self.cfg.enable_send:
            return await self.expired(q)
        draft = self.store.take(key, "reply")
        if not draft:
            return await self.expired(q)
        if not self.store.use_quota("send", self.today(), self.cfg.daily_send_limit):
            await q.edit_message_reply_markup(None)
            await q.message.reply_text("Daily send limit reached. Nothing was sent.")
            return
        await q.edit_message_reply_markup(None)
        self.store.audit("send_attempt", draft["to"])
        try:
            await asyncio.to_thread(self.gmail.send, draft)
        except Exception as exc:
            log.error("send failed: %s", type(exc).__name__)
            await q.message.reply_text(
                "⚠️ Sending failed or timed out. Check Gmail's Sent folder before trying again."
            )
            return
        self.store.audit("sent", draft["to"])
        await q.message.reply_text(f"📤 Sent to {draft['to']}")

    async def btn_save(self, q, ctx, action, key):
        draft = self.store.take(key, "reply")
        if not draft:
            return await self.expired(q)
        await asyncio.to_thread(self.gmail.save_draft, draft)
        self.store.audit("draft_saved", draft["to"])
        await q.edit_message_reply_markup(None)
        await q.message.reply_text("💾 Saved to Gmail drafts.")

    async def btn_discard(self, q, ctx, action, key):
        self.store.take(key, "reply")
        await q.edit_message_text("✖ Draft discarded.")

    async def btn_filter(self, q, ctx, action, key):
        data = self.store.take(key, "filter")
        if not data or not self.cfg.enable_filters:
            return await self.expired(q)
        await asyncio.to_thread(self.gmail.create_trash_filter, data["address"])
        self.store.audit("filter_created", data["address"])
        await q.edit_message_text(f"✅ Email from {data['address']} now goes straight to Trash")

    # ---------- jobs and errors ----------

    async def daily(self, ctx):
        self.store.purge()
        try:
            await self.run_triage(ctx.bot)
        except Exception as exc:
            log.exception("daily triage failed")
            await ctx.bot.send_message(self.cfg.owner_id, self.failure_text(exc))

    async def heartbeat(self, ctx):
        """Optional dead-man switch: an outside service alerts you if these pings stop."""
        try:
            await asyncio.to_thread(
                lambda: urllib.request.urlopen(self.cfg.healthcheck_url, timeout=10).close()
            )
        except Exception as exc:
            log.warning("heartbeat failed: %s", type(exc).__name__)

    @staticmethod
    def failure_text(exc: BaseException) -> str:
        # Only the error type: messages can contain URLs, ids or email content.
        name = type(exc).__name__
        if name == "RefreshError":
            return "⚠️ Gmail access expired. Run auth.py again and redeploy the token."
        return f"⚠️ Something went wrong ({name}). Details are in the server log."

    async def on_error(self, update, ctx):
        log.error("handler failed", exc_info=ctx.error)
        await ctx.bot.send_message(self.cfg.owner_id, self.failure_text(ctx.error))

    async def on_start(self, app: Application):
        await app.bot.send_message(
            self.cfg.owner_id,
            f"✅ Gmail assistant online. Daily triage at {self.cfg.digest_time:%H:%M} ({self.cfg.tz.key}).",
        )

    def register(self, app: Application):
        app.add_handler(TypeHandler(Update, self.gate), group=-1)
        private = filters.User(self.cfg.owner_id) & filters.ChatType.PRIVATE
        for name, fn in (
            (["start", "help"], self.start), ("triage", self.cmd_triage),
            ("unread", self.cmd_unread), ("search", self.cmd_search),
            ("cleanup", self.cmd_cleanup), ("new", self.cmd_new), ("log", self.cmd_log),
        ):
            app.add_handler(CommandHandler(name, fn, filters=private))
        app.add_handler(MessageHandler(
            private & filters.TEXT & ~filters.COMMAND & ~filters.FORWARDED
            & filters.UpdateType.MESSAGE, self.on_text
        ))
        app.add_handler(CallbackQueryHandler(self.on_button))
        app.add_error_handler(self.on_error)
        app.job_queue.run_daily(self.daily, time=self.cfg.digest_time)
        if self.cfg.healthcheck_url:
            app.job_queue.run_repeating(self.heartbeat, interval=300, first=10)


def build_app(cfg: Config, bot: Bot) -> Application:
    app = (
        Application.builder()
        .token(cfg.bot_token)
        # Link previews would make Telegram fetch URLs, a way to leak data.
        .defaults(Defaults(link_preview_options=LinkPreviewOptions(is_disabled=True)))
        .rate_limiter(AIORateLimiter(max_retries=3))
        .post_init(bot.on_start)
        .build()
    )
    bot.register(app)
    return app


def main():
    load_dotenv()
    cfg = Config.load()
    setup_logging((cfg.bot_token, cfg.anthropic_key, cfg.token_key, cfg.healthcheck_url))
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    gmail = Gmail(cfg.data_dir / "token.enc", cfg.token_key, cfg.scopes)
    gmail.check()  # fail fast if Gmail access is broken
    store = Store(cfg.data_dir / "bot.db")
    store.purge()
    ai = anthropic.AsyncAnthropic(api_key=cfg.anthropic_key, timeout=120, max_retries=3)
    app = build_app(cfg, Bot(cfg, store, gmail, ai))
    # Ignore anything queued while offline, so stale taps and messages never replay.
    app.run_polling(
        allowed_updates=[Update.MESSAGE, Update.CALLBACK_QUERY], drop_pending_updates=True
    )
