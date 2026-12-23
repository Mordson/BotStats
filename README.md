# Discord Activity Bot

A Discord bot for tracking user activity on a private server:
- time spent on voice channels,
- games and activities (e.g. "Playing Valorant", Spotify, streaming),

along with a REST API exposing that data to a dashboard.

## Architecture

The backend is split into three independent services - `bot`, `classifier` and `api` - built on a
shared `core` layer and a single database. The dashboard talks only to the API:

```
discord-activity-bot/
├── config.py              # shared configuration (Pydantic Settings)
├── core/                  # shared layer -models, repositories, services
│   ├── database.py        # SQLAlchemy async engine (PostgreSQL)
│   ├── game_genres.py     # genre list, hand-maintained game → genre mapping, per-genre aggregation
│   ├── models.py          # ORM models: User, VoiceSession, ActivitySession, GameClassification...
│   ├── repositories.py    # Repository pattern -all database queries
│   └── services.py        # Service layer -tracking business logic
├── bot/                   # Discord bot (discord.py)
│   ├── main.py            # entry point, cog registration
│   ├── tracking.py        # shared cog glue: tracked-member filter, session + error handling
│   └── cogs/
│       ├── voice_tracker.py    # on_voice_state_update → voice time
│       ├── presence_tracker.py # on_presence_update → games/activities
│       └── member_tracker.py   # on_member_update → re-syncs role_ids on role changes
├── classifier/            # daily job assigning genres to new games
│   ├── main.py            # entry point, what to classify and how it's stored
│   └── claude.py          # the Claude Code CLI call and answer validation
├── api/                   # REST API for the dashboard (FastAPI)
│   ├── main.py
│   ├── schemas.py          # DTOs (Pydantic) -API contract
│   └── routers/
│       ├── users.py
│       └── stats.py
└── dashboard/             # Next.js dashboard (App Router, server-rendered)
    ├── app/
    │   ├── page.tsx            # server component -initial data fetch
    │   └── api/                # route handlers proxying to the FastAPI backend
    ├── components/
    │   ├── Dashboard.tsx        # tabs, time-range picker, client-side refetching
    │   ├── Donut.tsx             # pie chart (voice time / top games / per-user games)
    │   ├── DonutRanking.tsx      # a Donut plus its RankingList, as shown in each panel
    │   ├── PanelBody.tsx         # loading / empty / content switch for a panel
    │   └── RankingList.tsx       # leaderboard list paired with each Donut
    └── lib/
        ├── api.ts               # server-only fetch wrapper (talks to the FastAPI backend)
        ├── donutSlices.ts        # which items get their own Donut slice vs. "Inne"
        ├── format.ts             # time-range options, hour/minute formatting, color palette
        ├── proxy.ts              # proxyGet() backing every app/api route handler
        └── rangeData.ts          # the datasets that depend on the selected time range
```

### Dashboard

A Next.js (App Router) app with tabs, each showing a pie chart (`Donut`) paired with a ranked
list:

- **Czas głosowy** -voice-channel time leaderboard across all tracked users.
- **Top gry** -game leaderboard by total playtime (configurable count via a dropdown).
- **Gatunki** -playtime by game genre, with each genre's top 3 games (see "Game genres" below).
- **Użytkownik** -per-user breakdown of playtime by game.

A time-range picker (24h / week / month / half-year / year) filters all tabs via the API's
`since` param (see "API endpoints" below). The dashboard talks to the API only server-side -see
"Dashboard request flow" below.

Each Donut always shows the top 8 items as their own slices. Past that, the next item gets its own
slice (and legend row) while it makes up at least 20% of the remaining "Inne" (other) total, up to
12 slices; if only one item would be left in "Inne", it is shown on its own instead.

### Game name normalization

Discord often reports one game under several names, so every activity name goes through
`_normalize_activity_name` (`core/repositories.py`) both when the bot stores a session and when the
API aggregates stats. It strips trademark symbols (`®™℠`), turns `: ` and ` - ` separators into a
space, and strips a trailing dotted version (`v1.5.80.0`) and a trailing bundle edition
(`Complete/Deluxe/Gold/Ultimate/Special/GOTY/Game of the Year Edition`). So
`Horizon Forbidden West Complete Edition v1.5.80.0` and `The Elder Scrolls V: Skyrim - Special Edition`
become `Horizon Forbidden West` and `The Elder Scrolls V Skyrim`. Editions that are effectively
separate games (Remastered, Definitive, Anniversary) are kept as they are. Anything the rules
don't cover goes into `_ACTIVITY_NAME_ALIASES`.

### Game genres

Discord doesn't report a game's genre, so each game is assigned exactly one of: MMO, FPS, Survival,
Symulatory, RPG, MOBA or Strategie - or, when none of these fits, Akcja i przygoda, Horror or Sportowe.
The list lives in `GENRES`. The first match wins:

1. `core/game_genres.py` - the hand-maintained mapping (keyed by the lowercased, normalized activity
   name). `IGNORED_GAMES` lists activities left out of genre stats entirely (Roblox, non-game apps
   like CurseForge, casual games) and games nobody has identified yet; they still appear in the
   per-game stats.
2. `game_classifications` - decisions stored by the `classifier` service.
3. Otherwise the game is counted under "Bez kategorii".

The `classifier` service runs when it starts and then every 24 h. It collects every game in the
database, however old, that neither the mapping nor an earlier run covers, and asks Claude about them
through the Claude Code CLI. Only game names, the genre list and the existing mapping are sent; the CLI
runs with all tools disabled. Games Claude recognises get the closest genre immediately. Ones it
doesn't stay under "Bez kategorii" and are asked about again only with `--retry-uncertain`, e.g. after
adding a genre. When a run fails (usage limit, expired token), the remaining games are retried every
hour, up to 3 times, and then on the next daily run. If Claude gives no usable answer for a batch
(e.g. it refuses because of one name), the batch is halved until the game causing it is found. If
Claude still answers a control question about a well-known game, that game is stored as uncertain and
the others are classified as usual; otherwise the run counts as failed.

To turn it on, generate a token with `claude setup-token` (needs a paid Claude plan, valid for a year)
and set `CLAUDE_CODE_OAUTH_TOKEN` in `.env`. Without a token the service stays idle. Claude Code
officially requires 4 GB of RAM (a run was measured at about 220 MB); the service is set to be killed
first if the server runs out of memory.

```bash
docker compose run --rm classifier python -m classifier.main --once   # classify now
docker compose run --rm classifier python -m classifier.main --retry-uncertain   # also re-ask uncertain ones
docker compose logs classifier                                        # every decision is logged
```

To correct a decision, or cover a game listed by `GET /stats/unclassified-games`, add the name to
`GAME_GENRES` or `IGNORED_GAMES`, then rebuild the API and classifier images. When renaming a genre,
update the `genre` values already stored in `game_classifications` too.

### Design patterns

| Pattern | Where | Why |
|---|---|---|
| **Layered architecture** | `core` / `bot` / `classifier` / `api` | Separates tracking, genre classification, data access, and API. Bot, classifier and API can be deployed and scaled independently. |
| **Repository pattern** | `core/repositories.py` | All SQL query logic in one place. Services and API have no knowledge of how data is stored. |
| **Service layer** | `core/services.py` | `TrackingService` contains the logic for "what happens when a user joins a channel / starts playing" -independent of discord.py and FastAPI. The classifier's own logic lives in `classifier/main.py`, the only place that uses it. |
| **Cog / Extension pattern** | `bot/cogs/*` | Each tracking type (voice, presence, member/role) as a separate, interchangeable bot module. |
| **DTO / Schema validation** | `api/schemas.py` | API returns its own contract (Pydantic), decoupled from ORM models. |
| **Dependency Injection** | `api/deps.py` + `Depends()` | DB session injected into FastAPI endpoints. |

### Data model

- **users** -`id` (Discord snowflake), `username`, `display_name`, `first_seen`, `role_ids` (current guild role snowflakes, refreshed on every tracked event)
- **voice_sessions** -voice channel session: `user_id`, `channel_id`, `channel_name`, `start_time`, `end_time`, `duration_seconds`
- **activity_sessions** -activity session (game/streaming/Spotify): `user_id`, `activity_name`, `activity_type`, `start_time`, `end_time`, `duration_seconds`
- **game_classifications** -the classifier's decisions: `game_key`, `status` (`classified` / `ignored` / `uncertain`), `genre`, `model`, `created_at`

Duration (`duration_seconds`) is calculated at the moment of **session close** (when the user leaves a channel or changes activity). This allows the dashboard to simply sum `duration_seconds` without any live calculations.

There are no migrations (no Alembic) -`init_db()` just calls `Base.metadata.create_all`, which does not
alter already-existing tables. Adding a brand-new table in `core/models.py` works as-is; changing an
existing table that holds data (adding/removing/renaming a column, changing a type or constraint)
should go through a proper migration tool such as Alembic rather than hand-edited SQL.

`role_ids` drives `VISIBLE_ROLE_IDS`- based filtering (see below): it's a privacy/visibility feature for the
dashboard's game sections, not an access-control mechanism.

## Prerequisites (Discord Developer Portal)

In the [Discord Developer Portal](https://discord.com/developers/applications) for your application/bot:

1. **Bot** tab → **Privileged Gateway Intents** → enable:
   - **Server Members Intent**
   - **Presence Intent**

   Without these, `on_voice_state_update` will only work partially and `on_presence_update` will never fire.

2. Invite the bot to your server with at minimum: `View Channels`, `Connect` permissions (to see voice channels).

## Running with Docker Compose

The whole project (PostgreSQL, bot, API, dashboard) runs through Docker Compose -don't start the bot,
API or dashboard directly on the host (`python -m bot.main`, `uvicorn`, `npm run dev`), and don't
install Node tooling on the host. A local `.venv` (e.g. for editor tooling) is optional.

```bash
cp .env.example .env
# fill in DISCORD_TOKEN
```

In `.env`, the **database host must point to the `postgres` service name**, not `localhost`:

```
DATABASE_URL=postgresql+asyncpg://postgres:postgres@postgres:5432/discord_activity
```

Then:

```bash
docker compose build            # or: docker compose build <service>
docker compose up -d
docker compose logs -f <service>
```

This starts PostgreSQL, the bot, the genre classifier, the API (port `8000`, Swagger docs at `http://localhost:8000/docs`),
and the dashboard (port `8080`).

There is no hot reload: after changing code, rebuild the affected service(s) and run
`docker compose up -d` again.

### Deploying without restarting the bot

Changes that don't touch the bot (`bot/`, or `core/` code the bot uses) can be deployed without
restarting it:

```bash
docker compose up -d --build --no-deps api dashboard classifier
```

Restarting the bot loses voice time: `on_ready` closes all open sessions and re-opens only activity
sessions, so users sitting in voice channels stop being counted until they rejoin. Restart the bot
only when nobody is in a voice channel.

### Dashboard request flow

The dashboard is a Next.js app (server-rendered React, `dashboard/`) that talks to the API only
server-side (`API_INTERNAL_URL`, defaults to `http://api:8000` inside Docker) -the browser never
calls the API directly, it only ever hits same-origin `/api/...` routes proxied by the dashboard
server.

## API endpoints (for the dashboard)

- `GET /users/` - list of users
- `GET /users/{user_id}` - single user data
- `GET /users/{user_id}/games` - per-game playtime for a user
- `GET /stats/voice-time` - user leaderboard by voice channel time
- `GET /stats/voice-channels` - voice channel leaderboard by total time across all users
- `GET /stats/top-games` - game leaderboard by total playtime (plus a `limit` query param)
- `GET /stats/top-genres` - genre leaderboard by total playtime, each with its top 3 games
- `GET /stats/unclassified-games` - games without a confident genre (nor ignored), by playtime
- `GET /stats/engagement` - per-user share of voice time spent unmuted / undeafened

All `/stats/*` endpoints and `/users/{user_id}/games` take optional `since` and `until` query params
that restrict results to sessions overlapping `[since, until]` (`until` defaults to now) -a session
that started earlier or ended later is partially counted rather than dropped. Omitting both returns
all-time totals.

`GET /stats/top-games`, `GET /stats/top-genres` and `GET /stats/engagement` additionally filter to users holding one of the configured `VISIBLE_ROLE_IDS`
(server-side, via `config.py`; empty = unfiltered) -a privacy/visibility feature, not access control.

All times are returned in **seconds** (`total_seconds`) -conversion to hours/days is left to the frontend.

## Running tests

Tests run inside Docker, like the rest of the project:

```bash
docker compose run --rm api pytest
```

`pytest.ini` sets `pythonpath = .` so `tests/` can import repo-root packages (`core`, `api`, `bot`)
regardless of how pytest is invoked. Run a single test with e.g.:

```bash
docker compose run --rm api pytest tests/test_repositories.py::test_strips_trademark_symbols
```

Dashboard unit tests (Vitest) run in a one-off Node container. The source is mounted read-only and
copied in, so `node_modules` and `package-lock.json` live only inside the throwaway container:

```bash
docker run --rm -v "${PWD}/dashboard:/src:ro" node:22-alpine sh -c "mkdir /app && tar -C /src --exclude=node_modules -cf - . | tar -C /app -xf - && cd /app && npm install --no-package-lock && npm test"
```

## Dependencies

- **Python:** edit `requirements.txt`, then `docker compose build`.
- **JS:** `dashboard/package.json` is the only package file kept in the repo -no `package-lock.json`,
  `yarn.lock`, `pnpm-lock.yaml`, `node_modules/` etc. Change it only from inside a container, always
  with `--no-package-lock` (never `npm ci`, which needs a lockfile), and copy back only `package.json`:

```bash
docker run --rm -v "${PWD}/dashboard:/src" node:22-alpine sh -c "mkdir /app && cp /src/package.json /app && cd /app && npm install --no-package-lock <pkg> && cp package.json /src/"
```

