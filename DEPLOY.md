# Deploy

The bot makes only outbound connections, so any small Linux server works.

## Choosing a server
Prices came from third-party pages in December 2026; check the provider before buying.

| Option | Approx. monthly | Trade-off |
|---|---|---|
| **DigitalOcean Basic, 1 GB** (recommended) | $6 | Simple, predictable |
| OVHcloud VPS-1 | $4.50–5.50 | More memory for the price; reviews of consistency are mixed |
| Google Cloud e2-micro | $3.65 or more | VM is free in us-west1/central1/east1, the public IPv4 isn't; pick a *standard* disk |

Use **Ubuntu 24.04**, add your **SSH key** when creating it, and turn on the provider's billing alert.

## First deployment
Finish the setup in README.md first, so you have `.env` and `data/token.enc`.
Use `root@IP` (DigitalOcean) or a user with passwordless sudo (`ubuntu@IP`).

1. Copy the app:
```bash
./deploy.sh root@SERVER_IP --token
```
2. Harden the server and install Docker (once):
```bash
ssh -t root@SERVER_IP "cd gmail-bot && sudo bash setup-vm.sh"
```
3. Start it:
```bash
./deploy.sh root@SERVER_IP --token
```
You should get "✅ Gmail assistant online" in Telegram.

`credentials.json` never goes to the server.

## Reliability
- Restarts automatically after crashes and reboots; security updates reboot at 04:00 server time.
  Don't set `DIGEST_TIME` to that moment: a digest missed while down is skipped.
- Buttons, limits and counters survive restarts. The chat conversation does not.
- Messages sent while the bot is down are ignored, on purpose.
- Create a free check at healthchecks.io, set `HEALTHCHECK_URL` (period 5 min, grace 10 min),
  and you'll be alerted if the bot goes silent.

## Operating
| Task | Command |
|---|---|
| Update code or settings | `./deploy.sh root@SERVER_IP` |
| After re-running `auth.py` | `./deploy.sh root@SERVER_IP --token` |
| Logs | `ssh root@SERVER_IP "cd gmail-bot && sudo docker compose logs --tail 100"` |
| Stop | `ssh root@SERVER_IP "cd gmail-bot && sudo docker compose down"` |

To update dependencies, edit `requirements.in`, run
`pip-compile --generate-hashes --strip-extras -o requirements.txt requirements.in`, test, deploy.

## If something leaks
1. Stop the bot.
2. Revoke Gmail access at myaccount.google.com/permissions.
3. Revoke the bot token in @BotFather and delete the Anthropic key.
4. Check Gmail's Sent folder and filters, rebuild the server, create new secrets.
