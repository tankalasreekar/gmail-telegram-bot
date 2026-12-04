# Private Gmail assistant for Telegram

A single-user bot you host yourself. It triages your unread mail every day, answers questions
about your inbox in plain English, and drafts replies that are sent only after you confirm.

## What it does
| You | The bot |
|---|---|
| (daily, or `/triage`) | Trashes confident junk (with Undo), lists what needs action, groups newsletters |
| "what did my bank send this week?" | Searches and reads mail, answers |
| "draft a reply to Sam: Friday works" | Shows the full reply with **Send… / Save draft / Discard** |
| "clear out those LinkedIn emails" | Lists them and waits for your tap |
| `/unread` `/search` `/cleanup` | Lists with buttons; bulk clean with preview |
| `/new` `/log` | Reset the conversation; see recent actions |

## How it is built
```
Telegram  <── long polling ──  bot (your server, Docker)  ──>  Gmail API
                                        │
                                        └──>  Claude API
```
| File | Role |
|---|---|
| `app/bot.py` | Telegram handlers. The only code that changes or sends mail |
| `app/assistant.py` | Plain-English loop; the model can only read and propose |
| `app/triage.py` | Classification and the rules for what may be auto-trashed |
| `app/gmail.py` | Gmail calls and safe reply construction |
| `app/security.py` | Log redaction, text cleaning, token encryption |
| `app/store.py` | SQLite: buttons, limits, action log |

## Security design
The main risk is **prompt injection**: anyone can email you text aimed at the AI.

- The model has no send, trash or settings tool. It proposes; your tap executes.
- Replies go only to the address on the original email (with a warning if Reply-To differs
  from the sender). No new recipients, CC, BCC, forwarding or attachments.
- You see the complete body before sending. Send takes two taps, expires after 15 minutes,
  runs at most once and has a daily limit.
- Triage classifies one email per request, so one email can't influence another's verdict.
- Auto-trash needs high confidence and never touches starred, important or protected mail.
  Failed classification leaves mail alone. Nothing is permanently deleted by the bot.
- Only your user ID, in your private chat. Link previews are off and links in AI text are defanged.
- Gmail token encrypted on disk; secrets redacted from logs; container is non-root, read-only,
  with no open ports; dependencies pinned by hash.

### Limits you should know
- The Gmail `modify` permission **technically allows sending**. The confirm step is enforced by
  this code, not by Google. Someone who takes over your server has that access.
- The encryption key is in `.env` on the same server. It protects a copied data folder or
  disk snapshot of it alone, not a fully compromised server.
- Telegram bot chats are **not end-to-end encrypted**. Subjects, summaries, answers and drafts
  pass through Telegram. Turn on Telegram two-step verification: your account controls the bot.
- Email content is sent to the Anthropic API.
- The AI can still be wrong or be talked into a bad *suggestion*. Read previews before tapping.

## Costs (rough estimates; set a spend limit in the Anthropic console)
Daily triage of 40 emails on Haiku 5.5 is well under $1 a month. Questions depend on
`ASSISTANT_MODEL`; at about 10 a day:

| `ASSISTANT_MODEL` | Approx. per month | Notes |
|---|---|---|
| `claude-opus-5-5` (default) | $15–30 | Best answers and drafts |
| `claude-sonnet-5-5` | $7–15 | Good middle ground |
| `claude-haiku-5-5` | about $1 | Cheapest; weaker judgement on tricky mail |

## Setup (on your computer)
Get the code first:
```bash
git clone https://github.com/tankalasreekar/gmail-telegram-bot.git && cd gmail-telegram-bot
```

1. **Telegram:** message @BotFather, `/newbot`, copy the token. Get your numeric ID from @userinfobot.
   In BotFather also run `/setjoingroups` → Disable.
2. **Anthropic:** create an API key at console.anthropic.com and set a monthly spend limit.
3. **Google Cloud:** new project → enable **Gmail API** → OAuth consent screen (External, add
   yourself) → **Publish app** (in "Testing" the login expires every 7 days) → Credentials →
   OAuth client ID → **Desktop app** → save as `credentials.json` here.
4. Install and configure:
```bash
python3 -m venv .venv && . .venv/bin/activate && pip install --require-hashes -r requirements.txt
```
```bash
cp .env.example .env
```
   Fill in the required values. Optional: `cp triage_rules.txt.example triage_rules.txt`.
5. Authorize Gmail (writes `data/token.enc` and the encryption key):
```bash
python auth.py
```
6. Try it locally, then send `/triage` to your bot:
```bash
python -m app
```
Stop the local copy before deploying; two running copies conflict.

Start cautiously: for the first week use `AUTO_TRASH_CONFIDENCE=0.99` (or `1.01` to disable
auto-trash) and check what it would have removed.

## Deploy
See [DEPLOY.md](DEPLOY.md).

## Tests
```bash
pip install pytest && python -m pytest -q
```

## License
[MIT](LICENSE)
