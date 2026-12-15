# Waifu Telegram Mini App

Flask mini app connected to a Telegram bot.

## Run & Operate

- `python app.py` — run the Flask web app on port 5000
- Open `/setup` on first run to configure MongoDB and the Telegram bot
- `/healthz` — health check endpoint
- Required setup values: `MONGO_URI`, `BOT_TOKEN`, and `OWNER_ID`
- Keep `SESSION_SECRET` in environment secrets, not source control

## Stack

- Python 3.12, Flask and MongoDB via PyMongo
- Local JSON storage for development when MongoDB is not configured
- Telegram Mini App and Telegram login support

## Where things live

- `app.py` — Flask routes and application startup
- `templates/` — page templates and shared navigation
- `static/css/style.css` — shared theme and responsive layout
- `static/js/app.js` — Telegram Mini App initialization and shared UI helpers
- `db.py` — MongoDB/local JSON data access layer
- `config_store.py` — configuration loaded from environment, shared MongoDB when `MONGO_URI` is set, or local `data/config.json` for no-Mongo development

## Product and safety

- Telegram login, owner Admin, and the remaining games are retained.
- Market, Auction, Harem and Wallet pages and web transfers are removed. The
  underlying user accounts, balances, cards, listings and transaction records
  are retained; no production data is deleted by these code changes.
- Existing auctions will not settle via the removed Auction page. Review active
  listings before deployment. An owner can explicitly cancel a listing through
  Admin; this returns its card and refunds the highest bid. No listing is
  cancelled automatically.
- Admin is available only to the configured owner. Do not commit bot tokens,
  MongoDB URIs, API keys or other secrets.

See `README.md` for deployment and Telegram bot connection details.
