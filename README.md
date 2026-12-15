# Waifu Telegram Mini App

Python 3.12 / Flask mini app for the connected Telegram catch bot.

> **Current feature changes:** The web Market, Auction, Harem and Wallet pages
> and web-based transfers have been removed. Telegram sign-in and the remaining
> games and admin features are retained. Existing accounts, balances, cards,
> listings and transaction records are not deleted. The feature descriptions
> farther down this file document earlier versions where these pages existed.
>
> Existing auctions will no longer settle automatically through the removed
> Auction page. Before deploying this change, review active listings. The owner
> can explicitly cancel listings through the retained Admin listing controls;
> cancellation returns the card to the seller and refunds the highest bid.
> No listings are cancelled automatically by this code change.

## Vercel မှာ တင်ရန်

1. Vercel → **Add New → Project** မှာ `thanhtikeaungjp01-debug/web` repo ကို import လုပ်ပါ။
2. **Root Directory** ကို repo root (`./`)၊ **Framework Preset** ကို **Flask** ထားပါ။ `artifacts/mockup-sandbox` ကို မရွေးပါနဲ့။
3. `vercel.json` က build command (`python scripts/build_vercel.py`) ကို သတ်မှတ်ထားပါတယ်။ Install Command / Output Directory overrides မထည့်ပါနဲ့။ Node / pnpm build မလိုပါ။
4. အောက်ပါ environment variables ကို **Production** မှာ ထည့်ပြီး Deploy နှိပ်ပါ။ Preview deployment စမ်းမယ်ဆိုရင် Preview environment မှာလည်း သီးသန့် test values ထည့်ပါ။

| Variable | ထည့်ရန် |
| --- | --- |
| `MONGO_URI` | Bot နဲ့အတူသုံးမယ့် MongoDB Atlas connection URI |
| `DB_NAME` | Bot သုံးတဲ့ database name (default `waifu_bot`) |
| `BOT_TOKEN` | BotFather ကရတဲ့ token |
| `BOT_USERNAME` | Bot username (`@` မပါ) |
| `OWNER_ID` | Owner ရဲ့ numeric Telegram user ID |
| `SESSION_SECRET` | အနည်းဆုံး 32 characters ရှိတဲ့ random secret; deploy တိုင်း မပြောင်းပါနဲ့ |

Secret ထုတ်ရန်: `python -c "import secrets; print(secrets.token_urlsafe(48))"`

MongoDB Atlas **Network Access** မှာ Vercel function က ချိတ်လို့ရအောင် သတ်မှတ်ပါ။ DB user ကို သက်ဆိုင်ရာ database အတွက် read/write ခွင့်ပေးပါ။ Bot HTTP API သုံးမယ်ဆိုရင် `BOT_API_URL` နဲ့ `BOT_API_KEY` ကိုပါ ထည့်ပါ။ Secrets ကို Git ထဲ မတင်ပါနဲ့။

5. Deploy ပြီးရင် `https://YOUR-PROJECT.vercel.app/healthz` မှာ `{"status":"ok"}` ရမရကြည့်ပါ။ ဒါက app liveness သာဖြစ်ပြီး MongoDB/Telegram connection ကို အတည်မပြုပါ။
6. BotFather `/setdomain` မှာ production hostname သတ်မှတ်ပါ။ `/setmenubutton` (သို့) Main Mini App URL မှာ HTTPS app URL ထည့်ပါ။ Bot ရဲ့ `MARKET_URL` ကိုလည်း ဒီ URL နဲ့ပြောင်းပါ။
7. Telegram ကနေ app ဖွင့်ပြီး login၊ balance၊ Admin → Appearance မှာ title/subtitle/logo save စမ်းပါ။ Incognito browser/နောက် device ကနေပြန်ဖွင့်ပြီး သိမ်းထားတာ ရှိနေကြောင်းစစ်ပါ။ Telegram ကနေဝင်တဲ့ production URL ကို သုံးပါ; Vercel Deployment Protection ဖွင့်ထားတဲ့ preview URL က visitors ကို ပိတ်ထားနိုင်ပါတယ်။

### Hosted deployment configuration storage (Vercel, Render, Railway)

- `MONGO_URI` သတ်မှတ်ထားတဲ့ hosted deployments တွေမှာ owner title/subtitle/Event settings အပါအဝင် runtime configuration ကို MongoDB `bot_settings` collection ရဲ့ `web_config` document မှာ သိမ်းပါတယ်။ Logo၊ welcome images နဲ့ account data လည်း MongoDB မှာပဲ သိမ်းပါတယ်။ Database တူတဲ့ deployments တွေက settings ကို အတူသုံးပါတယ်။
- Runtime configuration ကို worker တစ်ခုစီမှာ 15 စက္ကန့် cache လုပ်ထားလို့ request တိုင်း MongoDB ကို မဖတ်ပါ။ Read timeout ဖြစ်ရင် နောက်ဆုံးရရှိထားတဲ့ config (သို့) local config ကို ဆက်သုံးပြီး cache သက်တမ်းကုန်မှ ပြန်ဖတ်ပါမယ်။
- Host environment variable က အများအားဖြင့် saved setting ထက် ဦးစားပေးပါတယ်။ Admin → Event က save လုပ်ထားတဲ့ MongoDB `EVENT_CONFIG` က host ရဲ့ အဟောင်း `EVENT_CONFIG` environment value ထက် ဦးစားပေးပါတယ်။ Owner panel ကပြောင်းမယ့် `SITE_TITLE`, `SITE_SUBTITLE`, `MAINTENANCE_MODE` တွေကို Railway/Vercel/Render environment မှာ မသတ်မှတ်ပါနဲ့။ `MONGO_URI`, `DB_NAME`, `SESSION_SECRET` ကို host environment မှာသတ်မှတ်ပြီး redeploy လုပ်ပါ။
- Legacy `data/config.json` ရှိပါက MongoDB `web_config` ထဲက မရှိသေးတဲ့ setting များကို ပထမဆုံးအကြိမ် shared MongoDB ထဲသို့ migrate လုပ်ပါမယ်။ Remote values ရှိပြီးသားဖြစ်ပါက ၎င်းတို့ကို မ overwrite လုပ်ပါ။ ထို့နောက် instance-local file သို့ ပြန်မကျပါ။
- Cold start/redeploy က maintenance mode ကို မပြောင်းပါ။ MongoDB မရရင် local JSON ထဲ fallback မရေးပါ။
- Static CSS/JS/images ကို build က `public/static` ဆီကူးပြီး Vercel CDN ကပို့ပါတယ်။ Telegram media cache က `/tmp` မှာ 128 MiB အထိသာထားတဲ့ ယာယီ cache ဖြစ်ပါတယ်။
- Vercel ရဲ့ 4.5 MB request/response limit အတွက် **upload တစ်ဖိုင် 4 MiB အထိ** သာခွင့်ပြုပါတယ်။ Logo/welcome/ad upload UI က ကြိုစစ်ပေးပါတယ်။ Thumbnail ပြောင်းမည့် raster image ကို upstream မှ 12 MiB အထိဖတ်ပြီး ချုံ့ပါတယ်။ နောက်ဆုံး response နဲ့ video က 4 MiB ကျော်ရင် placeholder ပြပါတယ်။ ကြီးတဲ့ video တွေကို ဒီ proxy မှာ တိုက်ရိုက်မပို့နိုင်ပါ။
- Bot process ကို Vercel မှာ မ run ပါ။ အခု repo က mini app ဖြစ်ပြီး bot က လက်ရှိ host မှာ ဆက် run ရပါမယ်။

Official deployment references: [Flask on Vercel](https://vercel.com/docs/frameworks/backend/flask), [Python runtime](https://vercel.com/docs/functions/runtimes/python), [Function limits](https://vercel.com/docs/functions/limitations).

## Local development / persistent server

```bash
python -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
python app.py
```

`python app.py` uses exported environment variables. To load a private `.env` explicitly, use `flask --app app run` (python-dotenv is included). For local HTTP, set `SESSION_COOKIE_SECURE=0`. Without MongoDB, local development uses JSON in `data/`. For browser-based first-time setup on a persistent server, set `SETUP_KEY` and use `/setup`; blank secret fields preserve current values. On Vercel, configure the required environment variables before deploying.

Render remains supported through `render.yaml` (`pip install -r requirements.txt`, `python app.py`, health path `/healthz`). Cloudflare Workers cannot run this Flask app directly.

## Local verification

```bash
PYTHONPATH=. python scripts/verify_deployment.py
PYTHONPATH=. python scripts/test_vercel_deployment.py
PYTHONPATH=. python scripts/test_auth_security.py
PYTHONPATH=. python scripts/test_admin_branding.py
python scripts/build_vercel.py
```

These checks use synthetic fixtures; real Telegram sign-in and Atlas connectivity must also be checked after deployment.

## Authentication and local development

- Set `BOT_USERNAME` and register your deployed domain with BotFather's `/setdomain` to enable the Telegram login widget. Users can also enter through the Telegram Mini App or a short-lived bot login link.
- Keep `SESSION_SECRET` stable and random. The Render Blueprint generates it automatically; set it yourself on Vercel. Set `SESSION_COOKIE_SECURE=1` on HTTPS; leave it `0` for local HTTP. Enable `TRUST_PROXY=1` only behind a single trusted reverse proxy; the Render Blueprint enables this so Telegram callbacks use HTTPS.
- Login signatures must be recent (within 24 hours, with 30 seconds of clock tolerance). Successful login rotates the session. Logout is a CSRF-protected POST.
- Browser writes include a session CSRF token. Bot integrations continue to use a bearer API key on `/api/internal/rarity-gate`.
- Bot and web must share the same MongoDB database for login tokens. Tokens are consumed atomically; a database failure does not fall back to a duplicate JSON token. With no MongoDB configured, a locked local JSON file supports development on one host.
- `SETUP_KEY` protects first-time browser setup; environment-based configuration does not require opening the wizard. Configuration secrets and local runtime JSON files are ignored by Git.

Install Python 3.12 dependencies with `python -m pip install -r requirements.txt`, then run `python app.py`. `/` and `/setup` can be previewed without credentials; `/market` requires a configured database as before.

Run the credential-free checks from the repository root:

```bash
PYTHONPATH=. python scripts/test_auth_security.py
for test in scripts/test_*.py; do PYTHONPATH=. python "$test" || exit 1; done
python scripts/verify_deployment.py
node --check static/js/app.js
```

The authentication tests use signed synthetic Telegram data and temporary local stores. They do not substitute for checking BotFather domain registration, a real Telegram callback, and a live MongoDB connection on your deployment.

## Mini app name and logo

As the configured owner, open **Admin → Appearance**. Under **Mini App Branding**, edit **App name** (up to 40 characters) and **Subtitle** (up to 64 characters), then select **Save Branding**. A blank subtitle hides the second line.

Under **Site Logo**, upload a PNG, JPEG, GIF or WebP photo (up to 4 MiB on Vercel, 5 MiB on a persistent server). It appears beside the name on Home; **Remove** restores the default icon. Logos are resized to 512 pixels or smaller. Content fingerprints in media URLs let browsers cache unchanged logos; replacing a logo produces a new URL. Text is stored in the existing runtime configuration and the logo in the existing database settings.

## Display preferences

Open the three-dot menu on Home to select **Small / Large** and **Dark / Light / Blue**. Both choices persist on that browser/device and apply across pages. Large also expands Telegram and requests fullscreen on supported Telegram 8.0+ clients; Small exits fullscreen and uses a compact layout. Older clients support expansion only: Telegram does not expose a collapse API, so reducing its window requires a swipe. Fullscreen is requested only after a button press; a reload restores the layout preference.


## Loading, images and advertisements

- Card photos use same-origin `/media/<token>?w=640` thumbnails: non-animated raster images become WebP, at most 640 pixels on either edge. Animated GIF/WebP and video remain animated; videos load on demand.
- Telegram file IDs use stable URLs with a 30-day browser/CDN cache. Logo, welcome and uploaded ad URLs include a content fingerprint, so changing an upload changes its URL. External mutable image URLs refresh after five minutes.
- Repeat visits can reuse downloaded image bytes. First visits still download; browser storage eviction, clearing cache, or private browsing can require another download. Vercel's bounded 128 MiB `/tmp` cache is temporary and may disappear on cold starts; browser/CDN caching reduces dependence on it.
- Only public display metadata is cached in memory for 15 seconds. Owner edits invalidate the local cache immediately; another instance can take up to 15 seconds to reflect them. Balances, bids, sessions and transaction history remain fresh.
- Market views are batched for visible cards. Page navigation uses native links, a progress indicator and supported-browser view transitions. Large auction lists are paginated, 24 entries per page.
- The Market advertisement is an inline **Community spotlight** card. It loads near the viewport, supports a destination link, and remembers dismissal for that ad during the browser session. Ad videos do not autoplay.
- If Market shows Maintenance, the owner must disable **Admin → Maintenance** (and remove a `MAINTENANCE_MODE=1` environment override if set). Public welcome/ad media remain available during maintenance.

For best hosted latency, place Vercel functions near the Atlas database. On large databases, have the database administrator inspect indexes for `market_listings` (`listing_type`, `ends_at`) and transaction history (`type`, `from_id`, `ts`) before adding them. This change does not create indexes or run a data migration.

## Auction history

Open **Auction → My bids** for current participation and leading/outbid status; **Won** keeps your latest 10 completed wins. At expiry, the displayed auction page refreshes once: ended bids leave My bids, and settled wins appear in Won. Up to 25 expired auctions settle per page visit, so a large backlog can take multiple visits.

Winning history uses existing `auction_sale` transaction records. When a new auction win is recorded, older `auction_sale` records beyond the winner’s latest ten are deleted. The deletion is restricted to that winner and those older records; other transaction types, users, owned cards and balances are untouched. Existing older wins are hidden immediately and pruned on the next win. Wallet displays its latest ten transactions. Already-deleted historical transactions cannot be recovered by this update. Participant tracking starts with bids placed after this update; legacy auctions still show the current highest bidder, but earlier outbid participants may have no stored record. Filtering losing bids from the UI does not delete users, balances or unrelated MongoDB records.

Focused synthetic checks: `PYTHONPATH=. python scripts/test_loading_history.py`.


Rocket, Update and Wheel appear beneath Home's four main action buttons when their owner visibility switches are enabled. Wheel opens its existing spin modal there. Market lists only fixed-price cards (including legacy listings without a type); Auction lists only auctions. Direct Market purchase/Lucky Buy requests also reject auction cards.


## Welcome slideshow

In **Admin → Appearance → Welcome Images**, select several photos and upload them (up to five stored photos). Home automatically slides every three seconds when there are at least two photos and loops back to the first. A single photo stays still. The dots indicate the current photo. There are no manual slide or pause controls. Rotation waits while the page is hidden or the banner is off screen, then resumes when visible. Reduced-motion devices use instant transitions. Existing uploaded photos are preserved; remove one before adding more if the list is full.

## Web controls and 480p playback

- **Admin → Market → Lucky Buy Switch** hides only Lucky Buy and rejects its API requests when off. Standard Buy remains available. Remove any `LUCKY_BUY_ENABLED` environment override to let the panel control this setting.
- **Admin → Market → Reset Pool** resets the selected Lucky or Rocket pool to $0.00 after confirmation. Wallet balances are separate. Resetting Rocket during a live round reduces the pool available for cashouts.
- **Admin → System → Web Ban / Unban** accepts a Telegram user ID. A banned authenticated identity sees only `User Is Banned`; authenticated API calls are blocked too. The owner cannot ban their own account. Public media can still be cached; the bot account is not deleted or banned from Telegram.
- Each user can publish **15 auctions per UTC calendar month**. The Sandbox panel lists users at their limit. The first of the next month selects a fresh shared bucket automatically, without a scheduled job or individual reset timers. Cancelling or completing a listing does not refund the count; a failed card removal does. Common, Rare, Medium and Legend/Legendary cannot be auctioned; the remaining configured rarities (Mythical through Universal) can. Harem shows each eligible card’s allowed starting-price range. The web only creates auctions; explicit or omitted fixed-price requests are rejected for owners and users. Existing Market cards can still be purchased. The existing five-active-listings cap still applies. Counts start with new listings after this feature is deployed.
- Web bans, monthly counters and request guards live in the separate `web_controls` collection (`web_controls.json` locally). Atomic Mongo updates enforce the monthly cap and reject overlapping requests for the same user/action across function instances. Completed successful market/transfer/Rocket actions have a short 0.8-second cooldown; Wheel/Update retain their existing usage limits; abandoned request locks expire after 90 seconds. This is duplicate-click protection, not a replacement for a full transaction ledger.
- Card videos have no media source until **Play Video** is clicked. The first request converts to H.264/AAC MP4, fitting within 854×480 while preserving proportions. Browsers without H.264 support request VP9/Opus WebM instead. The output uses the existing browser/CDN/range cache; repeat playback can reuse it.
- `imageio-ffmpeg==0.6.0` includes the Linux FFmpeg executable in its wheel. Vercel installs it from `requirements.txt`; no system FFmpeg installation is required. Inputs are limited to 32 MiB and five minutes, output to 4 MiB, probing to five seconds and encoding to twenty seconds. Damaged, inaccessible, over-limit or slow-to-encode clips show a retry message. Telegram download limits still apply. Pre-encoding large originals to 480p MP4 gives the quickest first play. Cold function caches can require reconversion; permanent object storage/CDN renditions would avoid this.
- Home shows a spinning 🌸 while Telegram sign-in is pending. Authenticated Home renders its fresh profile and balance in the initial HTML; it does not wait for another profile request. Failed sign-in offers Retry. Other authenticated pages finish loading from their server-rendered data. This covers app initialization after HTML arrives, not the network wait before the first response.
- Rocket animates locally between server polls, updates existing player value nodes, and suspends polling/animation in hidden tabs. Bets and cashouts stay server-authoritative. The welcome banner shows each whole photo with overlaid indicators; Home keeps automatic-only rotation.

Synthetic feature checks: `PYTHONPATH=. python scripts/test_web_controls.py` (uses the bundled FFmpeg and temporary data, no provider credentials).

### Video switching and Rocket cashout

Only one video plays in a page at a time. Selecting another card or using native video controls pauses the previous video. The Play Video button resumes its cached source without reloading it; a late playback event cannot restart an older selection. Conversion remains 480p.

Rocket cashout is sent immediately without waiting for a pending state poll. While confirmation is pending, the personal multiplier is held on screen; the server determines the actual payout when processing the action. Confirmed personal payouts and participant rows stay frozen while the shared rocket continues, including after a stale response arrives. Round mutations and owner Rocket pool resets use a shared Mongo-backed lease across Vercel instances; repeat confirmed cashout requests return the saved result without paying again. The player page no longer shows pool balance or pool tier. Owner pool controls remain available.

Cashouts must reach the server before the crash and the pool must cover the payout; insufficient funds still return an error rather than crediting unsupported funds. Network loss can delay confirmation. Cashout commits wallet, pool and the saved bet in one MongoDB transaction. Production MongoDB must be Atlas or a replica set/sharded cluster with transaction support; standalone MongoDB is not supported for cashout. The JSON backend is for local development only. Rocket bet placement and other older flows retain their existing storage behavior.

Focused checks: `PYTHONPATH=. python scripts/test_rocket_cashout.py`, `node scripts/test_rocket_client.cjs`, `node scripts/test_video_playback.cjs`.


## Performance, per-user wheel codes and Cleaning

- The Mini App admits up to **five regular Telegram users at a time**. Additional authenticated users wait in a shared FIFO queue behind a full-screen **Guess App Is Busy** screen; the next waiter is promoted as soon as a player leaves or their 45-second heartbeat lease expires. The configured `OWNER_ID` has a separate reserved seat and does not consume one of the five player seats. Admission state is shared across Vercel instances in MongoDB; local JSON is intended only for single-process development. Actual throughput still depends on Vercel/Atlas capacity and regional latency.
- Authenticated Home includes a fresh profile/balance in its first HTML response. Card images and video posters in Harem, Market, Auction and Clean attach their media URL only near the viewport (160px margin); images further down do not download at page open. Video playback remains on demand.
- Steady Rocket state reads no longer acquire the shared mutation lease. Player names use one batched query. Transitions, bets and pool changes retain their shared lease. Cashout posts immediately, freezes the personal multiplier while confirmation is pending, retries transient errors for the same round, and leaves other players/the shared rocket running. A server-confirmed cashout stays frozen. Network transit still takes time: the server accepts cashout only before crash, with enough pool funds. The client cannot promise a payout while offline. Confirmed receipts for the last ten rounds allow a lost response to be recovered after a round changes. Future crash multipliers are no longer exposed in running-round responses.
- Wheel codes can be used **once per authenticated Telegram user**. The limit is the total number of users allowed; **0 permits unlimited users**. MongoDB conditionally claims both quota and user identity in one update, so concurrent submissions cannot exceed either limit. Existing `uses` counts are retained. Old redemption records did not store user identities; per-user tracking starts with this release.

### Clean controls and refunds

Enable **Admin → Games & Rewards → Cleaning → Visible**. The Clean icon appears on Home and the Clean button appears in Harem. Hidden blocks new cleaning batches and the page (already-confirmed unfinished batches may resume). Another Vercel instance may take up to 15 seconds to refresh button visibility; API permissions always read the saved switch.

Select cards, set each quantity (default **1**, even if you own three copies), review the total and press **Clean selected**. Only the selected number of copies is removed. Each batch permits up to 100 copies, processed sequentially as soon as each request completes, with no artificial delay between cards. All users share one persisted FIFO queue. Later users see **Wait a moment** until their turn, then **Processing…** automatically. Quantities count toward the 100-copy selection cap, enforced in the browser, API and storage layer.

| Rarity | Refund per copy |
| --- | ---: |
| Common | $0.80 |
| Rare | $1.00 |
| Medium | $1.30 |
| Legend / Legendary | $1.50 |
| Mythical | $1.80 |
| Divine | $2.50 |

All other rarities are excluded. Rates are checked on the server; submitted client prices are never used. New batches use these rates; already-confirmed batches keep their saved refund quote. Legacy delay timestamps are ignored when resuming.

The processing dialog stays centered in the viewport, blurs and blocks the background, shows completed work from 0–100%, then closes automatically and refreshes Harem data. Each card removal, wallet credit, checkpoint and global queue handoff commit in one MongoDB transaction (Atlas/replica set required). All workers contend on the same queue document, so batches never overlap and the next user can start immediately after handoff. Retrying a completed step returns its checkpoint without another deletion/refund. A card sold or removed before its turn is skipped without payment. On network failure, the same step resumes automatically with backoff and no Retry button; reopening Clean resumes the persisted batch. Any open Clean processing page advances only the head batch, including when its owner disconnects. Waiting requests receive only their own checkpoint. If all browsers close, progress pauses until someone resumes or joins; confirmed batches retain their order. Keep at least one processing page open: there are no background threads or long-running Vercel requests. The current batch/checkpoint lives on the user's `clean_job`; settings live in `bot_settings/clean_config`, and the shared FIFO lives in `bot_settings/clean_queue`. Older unfinished batches (including batches over 100) join on resume and can finish; new batches are capped at 100. No migration is required.

Focused checks:

```bash
PYTHONPATH=. python scripts/test_clean_wheel.py
PYTHONPATH=. python scripts/test_rocket_cashout.py
node scripts/test_rocket_client.cjs
# Optional real local replica-set integrity checks; creates/deletes only a fresh cleanup_test_* database:
TEST_MONGO_URI='mongodb://127.0.0.1:27018/?replicaSet=clean-test' PYTHONPATH=. python scripts/check_mongo_integrity.py
```


### Auction starting-price ranges and seller payouts

These inclusive ranges apply when **listing your own card**. The Harem form and `/api/sell` both reject amounts outside the range before charging the listing fee or removing the card. They apply to owners too.

| Rarity | Minimum starting price | Maximum starting price |
| --- | ---: | ---: |
| Universal | $15,000 | $20,000 |
| Special Edition | $6,000 | $10,000 |
| Supreme | $2,000 | $3,300 |
| Cataphract | $1,050 | $1,700 |
| CrossVerse | $600 | $900 |
| Divine | $150 | $230 |
| Mythical | $50 | $75 |

Bidders may exceed these starting-price ceilings. On settlement, the seller receives the **entire highest accepted bid**, and the winner receives one card. The $0.10 listing fee is charged separately when publishing. MongoDB bidding, settlement and cancellation now use transactions so simultaneous bids/settlements cannot partially transfer money or cards. This needs Atlas or another MongoDB replica set supporting transactions. Cancelling via Delist returns the card and refunds any reserved bid; an expired auction settles when the Auction page is visited, as before.

Clean quantity fields can be cleared and typed into; values above Owned immediately clamp to Owned, and blank/invalid quantities become 1 when leaving the field. The total follows the selected quantities while typing.

Focused regressions: `PYTHONPATH=. python scripts/test_auction_pricing.py`, `node scripts/test_clean_client.cjs`. Real MongoDB check: `TEST_MONGO_URI='mongodb://127.0.0.1:27018/?replicaSet=clean-test' PYTHONPATH=. python scripts/check_auction_integrity.py` (fresh synthetic database only).
