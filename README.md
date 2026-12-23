<div align="center">

# 🎬 MovieNight

**"What do I watch tonight?" — answered from your own library and your own taste.**

[![CI: Release](https://github.com/andreub/movienight/actions/workflows/release.yml/badge.svg)](https://github.com/andreub/movienight/actions/workflows/release.yml)
![Python](https://img.shields.io/badge/python-3.13+-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white)
![SQLite](https://img.shields.io/badge/SQLite-003B57?logo=sqlite&logoColor=white)
![Docker](https://img.shields.io/badge/docker-ghcr.io-2496ED?logo=docker&logoColor=white)
![Plex](https://img.shields.io/badge/Plex-supported-E5A00D?logo=plex&logoColor=white)
[![License: AGPL v3](https://img.shields.io/badge/License-AGPL_v3-blue.svg)](LICENSE)
![Jellyfin](https://img.shields.io/badge/Jellyfin-supported-00A4DC?logo=jellyfin&logoColor=white)

</div>

<p align="center">
  <img src="docs/screenshots/tonight.png" width="520" alt="Tonight's pick with mood filters and a match score">
  <img src="docs/screenshots/mobile.png" width="182" alt="MovieNight on a phone">
</p>
<p align="center">
  <img src="docs/screenshots/browse.png" width="400" alt="Browse the library with genre and length filters">
  <img src="docs/screenshots/complete.png" width="400" alt="Completionist: a saga with your progress and what is left to watch">
</p>

MovieNight ranks the movies available on your **Plex** servers (or your **Jellyfin** server, see
[Media server](#feature-guides)) using your **Letterboxd** history (watched films, ratings,
likes, watchlist) and **TMDB** metadata, then suggests what to put on tonight.
It is a single-user app. Sign-in through the media server is on by default: the Plex account it belongs
to, or a Jellyfin Quick Connect code (OIDC is also available, see [Login](#login)). Without a login, run it only on a private
network.

## Features

- 🎯 **Tonight's pick and Browse**: taste-ranked recommendations from your library, with moods, length, era, animation (animated only, live action only, or both) and watchlist filters.
- 📥 **Letterboxd import**: export folder or ZIP upload as the baseline (your own lists included), plus new diary entries from the public RSS feed.
- 🏷️ **Letterboxd tags as reference groups**: "Like my Sitges 2025" style filters.
- 🎞️ **Plex or Jellyfin**: one media server at a time; Plex PIN login, Jellyfin user and password from the environment, or the token of a Quick Connect sign-in.
- 👍 **Votes and "seen it" marks**: teach the recommender about films you never rated; optionally pushed back as played on the media server.
- 🧩 **Completionist**: sagas, franchises, series, canonical lists (Oscars Best Picture, Sight and Sound 2022), directors and actors, with what is left to watch.
- 🙋 **Seerr requests** (optional): request missing films through Overseerr or Jellyseerr with your own account, one by one or all the missing films of a Completionist group at once.
- 📺 **Play on your TV**: Google Cast to Chromecasts and Android TVs (Plex), or any open Jellyfin app (Jellyfin).
- 🤖 **Android TV app**: a separate app loads this UI; D-pad navigation built in.
- 💬 **AI chat** (optional): ask for "something like..." and get films from your library (Anthropic or any OpenAI-compatible endpoint).
- 🔐 **Login options**: Plex, Jellyfin Quick Connect, OpenID Connect (PKCE) or none.
- 🚀 **Automatic releases and preview deploys**: versioned multi-arch images, DB backup before every deploy, branch/PR previews.
- 🪶 **Light stack**: FastAPI + SQLite, a vanilla JS frontend with no build step, a hardened non-root read-only container.

## Table of contents

- [How it gets data](#how-it-gets-data)
- [Architecture](#architecture)
- [Quick start](#quick-start)
- [Configuration](#configuration)
- [Feature guides](#feature-guides): votes, Letterboxd export, tags, Completionist, TV, media server, Letterboxd refresh
- [Install as an app](#install-as-an-app) · [Login](#login) · [AI chat](#ai-chat-optional) · [Privacy](#privacy) · [Health](#health)
- [Releases and deployment](#releases-and-deployment)
- [Testing](#testing)
- [Project layout](#project-layout)
- [Credits and attribution](#credits-and-attribution)
- [License](#license)

## How it gets data

- **Letterboxd**: a data export (folder or ZIP upload) is the baseline for watched, rated,
  liked and watchlist films, for diary tags (see below), and for your own lists (`lists/*.csv`, see Completionist). New diary entries are picked up
  automatically from the public RSS feed.
- **Plex**: connect with a PIN login (plex.tv). Movie libraries from every server you own or
  have been shared are indexed; the first reachable connection is used.
- **Jellyfin** (instead of Plex): user name and password from the environment, or the token of a Quick Connect
  sign-in (at login or "Connect Jellyfin" in Settings); the movies that account can see are indexed.
- **TMDB**: metadata (genres, cast, crew, keywords, posters, ratings) and recommendations.
  Responses are cached forever in the local database.

## Architecture

```mermaid
flowchart LR
    subgraph Clients
        WEB["Browser / phone"]
        TV["Android TV app"]
    end
    subgraph Container["MovieNight container"]
        API["FastAPI app"]
        SYNC["Background sync"]
        REC["Recommender and Completionist"]
        CHAT["AI chat (optional)"]
        DB[("SQLite and image cache")]
        UI["Static frontend"]
    end
    LB["Letterboxd export and RSS"]
    MS["Plex or Jellyfin"]
    TMDB["TMDB"]
    SEERR["Seerr (optional)"]
    LLM["AI provider (optional)"]
    CAST["Chromecast / Android TV"]
    JFAPP["Jellyfin app on a TV"]

    WEB --> UI
    TV --> UI
    UI --> API
    API --> REC
    API --> CHAT
    REC --> DB
    SYNC --> DB
    API --> DB
    SYNC --> LB
    SYNC --> MS
    SYNC --> TMDB
    API --> SEERR
    API -->|"Google Cast"| CAST
    MS -->|"remote control"| JFAPP
    CHAT --> LLM
    CHAT --> REC
```

The sync job runs every `MOVIENIGHT_SYNC_HOURS` hours (default 6) and on demand. Everything the UI shows
comes from the local SQLite database; TMDB responses are cached there.

## Quick start

<details open>
<summary><b>Docker (compose)</b></summary>

```sh
cp .env.example .env          # optional: fill in TMDB token, Letterboxd username
mkdir -p data letterboxd      # put your unpacked Letterboxd export in ./letterboxd if you have one
docker compose up -d --build
```

Open http://localhost:8080 and connect Plex in Settings (with Jellyfin, set its variables instead).

</details>

<details open>
<summary><b>Local development (uv)</b></summary>

```sh
uv sync
uv run uvicorn movienight.app:app --reload --port 8080
uv run pytest
```

The UI can run without a backend in mock mode at http://localhost:8080/?mock=1.

</details>

## Configuration

<details>
<summary><b>Environment variables</b></summary>

| Variable | Default | Meaning |
|---|---|---|
| `MOVIENIGHT_DATA_DIR` | `./data` (`/data` in image) | SQLite database and image cache |
| `MOVIENIGHT_LETTERBOXD_DIR` | `./letterboxd` (`/letterboxd` in image) | Unpacked Letterboxd export, imported at start if present or changed |
| `MOVIENIGHT_LETTERBOXD_USER` | empty | Username for RSS sync; empty = read from `profile.csv` |
| `MOVIENIGHT_TMDB_TOKEN` | empty | TMDB v4 bearer token (`eyJ...`) or v3 API key; empty = degraded mode |
| `MOVIENIGHT_MEDIA_SERVER` | `plex` | `plex` or `jellyfin`: where the library comes from (one at a time; any other value stops the app at start) |
| `MOVIENIGHT_PLEX_TOKEN` | empty | Plex only: optional pre-set Plex token (otherwise PIN login in the UI) |
| `MOVIENIGHT_JELLYFIN_URL` | empty | Jellyfin only: server URL MovieNight uses to reach Jellyfin, e.g. `https://jellyfin.example.com` or `http://jellyfin:8096` |
| `MOVIENIGHT_JELLYFIN_PUBLIC_URL` | empty | Jellyfin only: the URL browsers and phones use, for links (Jellyfin Web, Quick Connect) when it differs from `MOVIENIGHT_JELLYFIN_URL`; empty = that one |
| `MOVIENIGHT_JELLYFIN_USER` / `_PASSWORD` | empty | Jellyfin only: the account MovieNight signs in with, unattended. Both or neither; neither = the token of a Quick Connect sign-in (see Media server) |
| `MOVIENIGHT_JELLYFIN_WATCHED` | on | `0`: ignore what was played in Jellyfin (use it when the account is shared with other people) |
| `MOVIENIGHT_SYNC_HOURS` | `6` | Background sync interval |
| `MOVIENIGHT_PLEX_HISTORY_FIX` | on | Plex only, with `MOVIENIGHT_PUSH_SEEN`: marking a film played on a server does not make it watched on plex.tv, so the film is also marked watched on plex.tv (Discover) with your account token; plex.tv then adds a "watched just now" history entry, which is set to the film's Letterboxd diary date, or removed when there is none (marks made in Movienight never use the time you clicked). Films pushed by older versions are settled once on the next sync. Unmarking also unmarks on plex.tv. Uses undocumented plex.tv APIs, best effort. `0`/`false`/`no` = off |
| `MOVIENIGHT_PLEX_HISTORY_PACE` | `6` | Seconds between plex.tv history writes (it rate-limits; slower is safer). When rate limited it waits the server's retryAfter, else 1, 2, 4, 8, 10 minutes, retrying the same film, and stops the batch if still limited; the next batch follows 30 minutes later while unsettled films remain |
| `MOVIENIGHT_LOG_LEVEL` | `INFO` | Level of the app's own log lines (`docker logs`): `DEBUG`, `INFO`, `WARNING`... |
| `MOVIENIGHT_PUSH_LETTERBOXD_BACKFILL` | off | Plex only, with `MOVIENIGHT_PUSH_SEEN`: films that become watched on Letterboxd after this was first run are also marked played on Plex, dated with their diary date (or with no history entry when there is none). The Letterboxd history that already existed on that first run is skipped. `1` opts in to pushing that older history too, 25 films per sync (and plex.tv paced), so it spreads over several syncs: switch it off again when done |
| `MOVIENIGHT_CAST_HOSTS` | empty | Plex only: IPs/hostnames (comma-separated) of Chromecasts / Android TVs to offer under Play on, for when they are not found automatically (see Play on your TV) |
| `MOVIENIGHT_PUSH_SEEN` | off | `1`/`true`/`yes`: marks films you flag "seen it" as played on the media server (writes to that account). `MOVIENIGHT_PLEX_PUSH_SEEN` is the older name and still works |
| `MOVIENIGHT_LOGIN` | `plex` (Plex), `jellyfin` (Jellyfin) | Login methods, comma-separated: `plex`, `jellyfin`, `oidc`, or `none`. See [Login](#login) |
| `MOVIENIGHT_JELLYFIN_ALLOWED_USERS` | empty | Jellyfin login only: comma-separated Jellyfin user names or ids allowed in; empty = `MOVIENIGHT_JELLYFIN_USER`, else the library's account (the first Quick Connect sign-in) |
| `MOVIENIGHT_PLEX_OWNER` | empty | Plex login only: the account id, username or email allowed in; empty = the first sign-in (or the account of the stored token) |
| `MOVIENIGHT_COMPLETIONIST` | on | The Complete tab (sagas, franchises, series, lists, directors, actors). `0`/`false`/`no`: tab hidden, `/api/completions*` answers 404, and the sync skips the collection, collection-search, keyword and person-credit lookups |
| `MOVIENIGHT_SEERR_URL` | empty | Overseerr / Jellyseerr API base including `/api/v1` (e.g. `https://seerr.example.com/api/v1`): each user connects their own Seerr account (through Plex, or with a Jellyfin Quick Connect code: Setup → Connect Seerr, or the Jellyfin sign-in's own code) to request films missing from the library (see Completionist). No API key; unset = feature hidden |
| `MOVIENIGHT_PUBLIC_URL` | empty | OIDC login only: the public URL of the app; the redirect is `<MOVIENIGHT_PUBLIC_URL>/login/callback` |
| `MOVIENIGHT_OIDC_ISSUER` / `_CLIENT_ID` | empty | OIDC login only: issuer URL (turns OIDC on) and public PKCE client id |
| `MOVIENIGHT_OIDC_ALLOWED_SUBS` | empty | OIDC login only: comma-separated `sub` claims allowed in; empty = anyone the provider signs in |
| `MOVIENIGHT_AI_*`, `ANTHROPIC_API_KEY` | empty | Optional AI chat and taste analysis: see [AI chat](#ai-chat-optional) |
| `MOVIENIGHT_PORT` | `8080` | Compose only: host port |
| `TZ` | see `docker-compose.yml` | Compose only: container timezone |

</details>

## Feature guides

<details>
<summary><b>🗳️ Votes and "seen it" marks</b></summary>

- **Votes** on a film (detail sheet, tonight's pick, browse cards): thumbs down (-1), thumbs up (1)
  and ❤ "a favourite" (2). A vote teaches the recommender about films you never rated on
  Letterboxd: the film counts as a synthetic history entry (signal ±0.6, 0.95 for a favourite,
  about a liked 5-star film) and gets a direct boost or penalty. A Letterboxd rating always wins:
  once a film is rated there, its vote is ignored.
- **Seen it** marks a film as already watched here (not on Letterboxd): it stops showing up in your
  picks. On its own the mark is neutral; it teaches nothing about taste. The toast of a new mark has an
  **Open in Letterboxd** link (`letterboxd.com/tmdb/<id>`) to log it there by hand, unless Letterboxd
  already has the film as watched (not in the Android TV app). To send many at once, see below.
- **Seen these?** (`#/seen`) lists popular older films you probably know. Each card has four
  one-tap verdicts: 👎 seen, didn't like it · ✓ seen, no opinion · 👍 seen, liked it · ❤ a
  favourite. One tap saves the mark and the vote together (`POST /api/movies/{id}/seen` with
  `{"seen": true, "vote": 2}`); tapping the chosen verdict again removes both. The "Already
  marked" tab (`GET /api/seen-marked`, newest mark first) lets you rate films marked earlier.
- Films outside the library can be marked too, from the Complete tab (`POST /api/films/{tmdb_id}/seen`,
  same body): the mark and vote wait under `tmdb:<id>` and apply when the film reaches the library.
- With `MOVIENIGHT_PUSH_SEEN` on, marks are also set as played on Plex or Jellyfin, whichever way they are
  made. Only items the app marked itself are ever set back to unplayed.

</details>

<details>
<summary><b>📤 Seen marks to Letterboxd (CSV export)</b></summary>

Letterboxd has no API the app can write to, so seen marks go there as a file you upload yourself.
Setup → Letterboxd → **Send your seen marks to Letterboxd** downloads a CSV for
[letterboxd.com/import](https://letterboxd.com/import/) with the films marked seen (or voted on) here that
Letterboxd doesn't have as watched.

- **No diary entries**: the file has no `WatchedDate` column, so Letterboxd marks the films watched and
  creates no diary entries (columns `tmdbID,Title,Year`, plus `Rating` when rating is on).
- **Only mark watched** (default) or **Also rate them**: in rate mode you pick the stars for each verdict
  (❤ 4.5, 👍 4 and 👎 no rating by default; any 0.5 to 5, or no rating). These ratings are made up from
  your verdicts, so this mode is opt-in. A film Letterboxd already has a rating for never gets one from here.
- **Incremental**: each download only has the films not sent in an earlier file (in rate mode, also films
  whose rating changed). The app records which films each file had, so a mark made while a file was being
  built, or one that only gets its TMDB id later, still goes in the next file. Tick **Include films from
  earlier exports** for every film Letterboxd still doesn't have (useful when a file was downloaded but
  never uploaded).
- Matching is by TMDB id only. Marks of library films without one are left out, and the step says how many.
- Over Letterboxd's 1 MB limit the download is a ZIP of several CSVs, each with the header: unzip it and
  upload each CSV.
- "Letterboxd already has it" is judged from the Letterboxd data imported here, merged over every import.
  If you switched to another Letterboxd account, films only the old one had stay left out, and an existing
  rating is only known if it was in an import.
- **On Letterboxd**: check the import preview before you confirm, because an import can't be undone.
  Afterwards, import your Letterboxd export here again: those films become watched on Letterboxd, so they
  leave the export (and stay seen here through Letterboxd).
- API: `GET /api/letterboxd/export-settings[?all=1]` → `{"mode": "watched" | "rate", "love", "up", "down",
  "summary": {"films", "ratings", "skipped_no_tmdb", "last_export"}}`; `PUT` takes any of those settings
  (stars 0.5 to 5 in half steps or `null`, else 422) and answers the same. `POST /api/letterboxd/export` with
  `{"all": false, "mode", "love", "up", "down"}` (the settings to build it with; left out = the stored ones, never
  saved) answers the file (404 `lbExport.empty` when there is nothing to send) and records the films it had.
  It is a POST so that a cross-site link can't mark films as sent.

</details>

<details>
<summary><b>🏷️ Letterboxd tags</b></summary>

Tags on diary entries (`diary.csv` and `reviews.csv` of the export, comma-separated, compared in lower
case) are stored per entry. A tag ending in a 4-digit year is an edition of a family: `sitges2024`,
`sitges2025` and `sitges 2026` all belong to `sitges`; a tag without a year is its own family.

Tagged films are already watched, so a tag is a reference group, not a filter on them: "films like
the ones I tagged X".

- **Tonight / Browse**: a "Like my …" chip per family next to the moods; once picked, a second row
  offers its editions. The filter keeps the quarter of the library most similar to the group (at
  least 40 films) and ranks it by your taste plus 1.5x that similarity, computed with the same
  affinity tables, idf weights and TMDB recommendations as the taste score. It combines with moods,
  length, watchlist and the seen/hidden exclusions. API: `tag=sitges2025` or `tag_family=sitges` on
  `/api/recommendations` and `/api/pick`; `GET /api/tags` lists the groups that can be used (at least
  3 films with TMDB details).
- **Taste**: per family and edition, number of films, mean rating of the entries and top genres
  (`tags` in `/api/profile`).
- **Ask**: the chat has a `list_tags` tool and a `tag` parameter on `search_library` ("something like
  what I saw at Sitges 2025").

The RSS feed carries no tags, so new tags arrive with the next export.

</details>

<details>
<summary><b>🧩 Completionist</b></summary>

<p align="center">
  <img src="docs/screenshots/complete.png" width="640" alt="The Complete tab showing a saga with 5 of 11 films seen">
</p>

The **Complete** tab lists the sagas, franchises and series you have started (at least one film
seen), the canonical lists you have dipped into, your own Letterboxd lists, then the directors and actors you keep coming back to, with your progress ("4 of 9 seen") and what is left. Each film is **seen** (Letterboxd, played
on the media server, or marked seen here), **available** (in the library and unwatched: tap it to
open the film) or **missing** (not in the library, greyed out). Every film shows its match score in the panel. A missing film is scored from its TMDB details (fetched when you open it) on the library's own scale, so it never moves the scores of your library; with too little detail (no genres or director) it shows none.

Nothing is hand-written: groups are discovered from your own data and the TMDB cache. The
exceptions are the canonical lists, which ship with the app, and your own Letterboxd lists, which come from the export.

- **Sagas**: the TMDB collection a seen film belongs to.
- **Franchises**: collections merged when one's stem names the others and most of their films
  ("Spider-Man", from the Raimi collection, names the Amazing, MCU and Spider-Verse collections).
  Siblings are found with a collection search on the stem. Collections with a far less popular
  offshoot (TV films, animated spin-offs), a name without the stem (Venom) or a generic stem
  ("Before", "Matrix") are not merged.
- **Orphans**: films in no TMDB collection join the started saga or franchise whose name opens their title or follows
  a colon (Rogue One: A Star Wars Story), or that carry a keyword named like it on few films (Bumblebee), in release
  order. Animated films (unless the saga is), TV films, documentaries, shorts, same-name remakes, films in another
  collection and films with under a fifth of the saga's median votes (half, for a keyword alone) stay out.
- **Series** (shown as sagas, under the Sagas chip): a TMDB keyword on a seen film whose name ends in a series word, such as
  `cornetto trilogy`, expanded to its films with TMDB's discover. Generic keywords ("trilogy",
  "family saga") and keywords on more than 20 films (themes, not series) are skipped. Entries with
  fewer than 20 votes (shorts, fan films) are dropped. A series whose films are all in a saga is
  not shown twice. A saga inside a series gives way to the series.
- A director's ordinary filmography, with recurring cast and themes, never becomes a saga. Some
  trilogies have no shared collection or keyword on TMDB (Park Chan-wook's Vengeance trilogy, for
  example), so they do not show up.
- **Your Letterboxd lists**: each `lists/<name>.csv` in the export (a list you made on Letterboxd) is a group,
  `lblist-<name>`, under the Lists chip. It always shows, even with nothing seen, in the list's own order (its
  `Position`). The film table is found by its column names (`Position, Name, Year, URL`), not by line number.
  Films are matched to TMDB by their Letterboxd URI, then by title and year in the library, then by a TMDB search (of films with the same title, the closest year);
  a film that matches nothing is left out. A re-import replaces a list's films and removes the lists that are no
  longer in the export. Nothing is fetched from letterboxd.com for this (only the export is read).
- **Lists**: canonical lists bundled in `src/movienight/data/lists/` (every Academy Award Best
  Picture winner; the Sight and Sound 2022 critics' poll top 100, with its ranks). A list shows once
  you have seen one of its films (on Letterboxd, on the media server or marked seen here, in the
  library or not) and goes to Completed when you have seen them all. No TMDB call at runtime: each
  file already carries the TMDB ids, posters, votes and genres. Lists have no order of their own and
  are presented like filmographies (below).
  - To add or refresh one, keep its `title`, `year`[, `rank`][, `tmdb_id`] TSV in `scripts/lists/`
    and run `MOVIENIGHT_TMDB_TOKEN=... uv run python scripts/build_list.py scripts/lists/<key>.tsv
    --key <key> --name "<name>"`. Each row must match TMDB's title and year (±1); anything less
    exact is printed for review and can be pinned with the `tmdb_id` column.
- **Directors**: someone who directed at least 3 films you have seen. **Actors**: someone billed in
  the top 5 of at least 4 films you have seen. The 40 of each with the most films seen are looked
  up. A person who qualifies as both shows only as a director.
  - Their films leave out documentaries, TV films, unreleased films and films with fewer than 100
    votes on TMDB. A film you have seen always stays, even when it fails these filters.
  - An actor's group holds at most 30 films: every seen one, then the most relevant unseen ones
    (in your library first).
  - A filmography shows only while it has at least one film seen and one to see.
  - Filmographies have no order of their own. Their cards list the films to see first: those in your
    library, then the missing ones by relevance (TMDB votes × rating, nudged by your taste for their
    genres). The seen ones fold into one "✓ N seen" tile at the end. The card shows the person's
    TMDB photo, or their initials when TMDB has none.
- **Cards**: posters fill the card's width. A saga shows every film in release order, seen ones
  dimmed with a ✓, so you see where the gaps are. When it doesn't fit in about three rows, runs of
  seen films fold into a "✓ 7 seen" tile (tap to open it). Unseen films and their neighbours always
  stay visible, and "Show all" appears only if the card still overflows. Finished groups and hidden
  ones (the × on a card, with undo) stay folded at the bottom.
- **Order**: each group gets a score, and one quiet hint on its card says why ("New 2026: Title",
  "You rated ★4.4", "In your library"). In "All", sagas (keyword series included) and franchises come
  first, then the lists, then directors and actors, each block ordered by score.
  `score = 3 × recency + 1.5 × taste + 0.75 × library + 0.5 × share seen`.
  - *Recency* is 1 when an unseen film came out in the last 18 months, fading to 0 at 5 years.
  - *Taste* compares your ratings of the group's seen films (Letterboxd; an app vote when there is
    no rating) with your overall mean. The mean is shrunk towards your overall mean as if two more
    films had been rated at it, so a single rating counts for little.
  - *Library* is 1 when an unseen film is playable now.
- **Android TV**: in the TV app the tab shows one group per screen, in the look of Tonight: the
  backdrop of the next film to watch, the name, progress, the hint and the whole saga as a poster
  row. Left and right move through the films, OK opens the side panel of any of them, down and up
  go to the next and previous group. With films to request in Seerr, Up stops first at that button.
- **Kind chips** (All, Sagas, Franchises, Lists, Directors, Actors) filter both layouts. A chip whose
  kind has no group is hidden, and the browser remembers the choice. In Screen they sit at the top,
  beside the layout toggle, on one line that scrolls sideways on phones. Picking one starts over at
  the first group of that kind ("1 of N"). On the TV, Up on the first group moves to the chips
  (dimmed until then), Left and Right walk them, OK applies one and Down goes back to the films.
- **List / Screen toggle**: in a browser, a toggle in the tab's header switches between the cards
  (List, the default) and that one-group-per-screen layout (Screen: click a film, arrow keys and
  Enter, the arrows by the dots, the wheel or a vertical swipe change group); the browser remembers
  the choice. The TV app always shows Screen, without the toggle.
- **Any film opens a panel**, seen, in the library or missing. A film in the library to watch opens
  the usual detail sheet (Play lives there). Any other one opens a lighter panel built from TMDB
  (title, year, poster, overview; details are fetched once on demand when not cached):
  - **Not seen**: the four verdicts of "Seen these?" (👎 · ✓ · 👍 · ❤). The mark and the vote are
    stored under `tmdb:<id>`, like every seen mark and vote, so a film outside the library counts as
    seen in its saga at once and, when it later arrives in the library, it is seen there too and the
    vote teaches the recommender. Until then the vote already counts for the saga's taste score.
  - **Marked seen here**: the verdict can be changed, or "Unmark as seen" removes the mark and vote.
    If `MOVIENIGHT_PUSH_SEEN` had set it played on Plex or Jellyfin, that is undone too, at once.
  - **Seen on Letterboxd** or **seen on Plex/Jellyfin** (played there, not by MovieNight): shown as
    such, with no unmark. It can only be unmarked where it was logged or played.
- **Elsewhere in the app**:
  - **Detail sheet**: a film in a started saga or list shows one quiet line per group, e.g. "Part of
    Star Wars · 4 of 11" (two at most, best first; a director's or actor's films only when it is in
    neither). The line opens that group on Complete (`#/complete?group=<key>`): scrolled to, a saga
    unfolded in full. `/api/movies/{id}` and `/api/films/{tmdb_id}` return it as `groups`.
  - **Tonight**: a "Complete a saga" chip beside Watchlist only suggests the next film of each started
    saga that is in your library, each naming its saga ("Next in Before · 1 of 3 seen"). It shows only
    when there is such a film (`/api/pick?complete=true`; `saga_count` in every pick).
  - **Ask**: the assistant's `list_completions` tool lists the groups in progress, with progress and
    the next films to watch (in the library first), optionally of one kind.
- **Requests (Seerr, optional)**: with Overseerr or Jellyseerr set up (`MOVIENIGHT_SEERR_URL`, its API base,
  e.g. `https://seerr.example.com/api/v1`), each user connects **their own** Seerr account: Setup → Sync →
  *Seerr* → **Connect Seerr**. There is no API key: MovieNight asks plex.tv for a PIN, the user approves it on
  app.plex.tv, and the Plex token that comes back is handed straight to Seerr (`POST /auth/plex`). MovieNight keeps
  only Seerr's session cookie for that user (`seerr_sessions`, never the Plex token), so requests carry the user's
  own Seerr permissions and approval rules. The line then reads *<name> · Disconnect*, or *Session expired ·
  Reconnect Seerr* once Seerr stops accepting the session.
  - With Jellyfin, **Connect Seerr** shows a Quick Connect code that Seerr starts on its own Jellyfin: enter it in a
    Jellyfin app (Settings → Quick Connect) and the line turns to *<name> · Disconnect*. With the Jellyfin login the
    sign-in's own approved Quick Connect secret is also handed to Seerr (`POST /auth/jellyfin/quickconnect/authenticate`),
    so the user is connected at sign-in without a second code. It is best effort (logged, at most 3 s) and Seerr must be
    set up with the same Jellyfin server. Either way the
    Jellyfin user must be imported in Seerr (or *Enable New Jellyfin Sign-In* there). Works with any
    `MOVIENIGHT_LOGIN`; Connect also serves to reconnect.
    The *Open Jellyfin* link uses `MOVIENIGHT_JELLYFIN_PUBLIC_URL` / `MOVIENIGHT_JELLYFIN_URL`, assuming Seerr uses the
    same Jellyfin server.
  - Connected users get **Request** (with Seerr's logo) in place of the disabled Play in the panel of a film missing from the library,
    then a quiet chip: *Requested* (pending or approved in Seerr) or *Available soon* (Seerr has it; it appears in
    the library after the next sync). Missing posters on Complete (List and Screen) carry the same state as a small
    badge. Users who have not connected see none of this.
  - Each Completionist group (sagas, filmographies, lists, directors, actors) with films still to get shows
    a button with Seerr's logo and N (next to Hide in List, beside the progress in Screen and in the TV app, where Up from the films reaches it), when Seerr is connected and N > 0: request the missing films. N counts the films not seen, not in the
    library and not requested or available in Seerr. A confirm dialog comes first; then MovieNight asks Seerr for
    those films as the user, one by one, and reloads the group. Films already requested or available are skipped;
    an expired session or an account that may not request stops the run (the rest are not sent).
  - States come from one paged read of `GET /media?take=100&skip=N&filter=all` (films only; Seerr status 2–3 =
    requested, 4–5 = available), cached per user for an hour and dropped after a request, connect or disconnect.
    A request is `POST /request` (`{"mediaType": "movie", "mediaId": <tmdb>}`); one already requested (409)
    counts as requested.
  - API (all per signed-in user): `GET /api/seerr/status` → `{"enabled", "connected", "expired", "name"}`;
    `POST /api/seerr/connect` → Plex `{"url"}` (the app.plex.tv page; it forwards back to
    `/api/seerr/callback?pin=<id>`, which redirects to `/?seerr=connected` or `/?seerr=failed`; Plex only) or
    Jellyfin `{"id", "code", "url"}` then `GET /api/seerr/connect/{id}` → `{"status": "pending"}` or
    `{"status": "connected", "name"}`; `DELETE /api/seerr/session` disconnects;
    `GET /api/seerr/statuses?tmdb=1,2,3` → `{"statuses": {"1": "requested"}}` (`none`, `requested`,
    `available`); `POST /api/seerr/request/{tmdb_id}` → `{"status": ...}`; `POST /api/seerr/requests` with
    `{"tmdb_ids": [603, 604, ...]}` (1 to 100 integers, duplicates dropped; larger lists are sent in parts by the
    app) → `{"results": [{"tmdb_id", "result", "status"?, "code"?}], "stopped": null | code}`, where `result` is
    `requested`, `skipped_already_requested`, `skipped_available`, `error` or `not_attempted`. The statuses are read
    first (one read, as above), so nothing is sent to Seerr when that fails. 409 = not connected or the session
    expired (Reconnect), 403 = the Seerr account may not request films, 502/504 = Seerr unreachable. A 401 or 403
    from Seerr on one film stops the run: that film is an `error` and the rest `not_attempted`.
  - PINs live in memory for 10 minutes and only complete for the user who started them. With login off
    (`MOVIENIGHT_LOGIN=none`) there is a single, local user.
  - With the variable unset nothing shows, `/api/seerr/status` answers `{"enabled": false}`, every other
    `/api/seerr/*` route answers 404 and `features.seerr` in `/api/status` is `false`.
- **Off switch**: `MOVIENIGHT_COMPLETIONIST=0` hides the tab (browser and TV), answers 404 on every
  `/api/completions*` route, drops the detail line, the Tonight chip and the chat tool, and skips the
  TMDB lookups above (`features.completionist` in `/api/status` tells the frontend).
- **Data**: the TMDB sync stores each film's collection, keyword ids and director/cast ids with its
  details (details stored before these fields existed are backfilled once). It then caches, for 30
  days:
  - the collection searches (`tmdb_lookups`);
  - the collections (`tmdb_collections`), with each film's backdrop (collections cached before
    backdrops were kept are refetched once);
  - the films of each series keyword (`tmdb_lookups`);
  - the film credits of each eligible director and actor (`tmdb_person_credits`, one
    `/person/{id}?append_to_response=movie_credits` call per person, at most 80 per sync, none when
    nothing is stale).
- **API**:
  - `GET /api/completions?kind=collection (also the keyword series)|franchise|series|list|director|actor&hidden=true` returns the
    groups with `films` (each with its `state`), `ordered`, `seen`, `total`, `available`, `next`,
    `score`, `reason` and `backdrop_url`: sagas first, then lists, then people, each block best score
    first. Sagas are `ordered` (the whole group in release order); filmographies and lists are not
    (films to see first, ranked, then the seen ones). Filmographies add `person_id` and `profile_url`;
    films of a ranked list carry their `rank`.
  - `GET /api/completions/{key}` returns one group.
  - `POST` and `DELETE /api/completions/{key}/hide` hide and unhide a group.
  - `GET /api/films/{tmdb_id}` returns a film by TMDB id, in the library or not, with `seen_via`
    (`letterboxd`, `server`, `here`), `can_unmark`, `my_vote` and `movie_id` when it is in the
    library. `POST /api/films/{tmdb_id}/seen` takes `{"seen": true, "vote": 2}` like the library
    route; unmarking a film seen on Letterboxd or played on the server answers 409.
  - Keys look like `collection-556`, `franchise-spider-man`, `series-357318`,
    `list-oscars-best-picture`, `director-525` and `actor-6193`.

</details>

<details>
<summary><b>📺 Play on your TV</b></summary>

With Plex, the play button also lists the Chromecasts and Android TVs (anything with Google Cast built in) on
your network as "Play on <name>", so one click starts the movie there; "Open in Plex Web" stays in the menu.
MovieNight uses Google Cast, the same way the Plex phone app casts, because Plex removed remote control
("Advertise as player", Plex Companion) from its new apps.

- The container must reach the TV on TCP 8008 and 8009, and the TV must reach your Plex server on its LAN address.
- Devices are found over mDNS when the container has host networking (Linux). Docker Desktop on macOS cannot do
  multicast, so there the TVs are found through the device list of your Plex account (LAN IPs of your Plex
  players) or the `MOVIENIGHT_CAST_HOSTS` variable (comma-separated IPs or hostnames).
- The device name shown is the one the TV reports. Plex only.

With Jellyfin, the menu lists the Jellyfin apps that are open right now and accept remote control (the
Samsung/LG TV apps, Android TV, Jellyfin Web, Jellyfin Media Player, Kodi with the Jellyfin add-on), and
"Play on <name>" asks the Jellyfin server to start the film there (`POST /Sessions/{id}/Playing`). No
network discovery or extra ports are needed: the app talks to Jellyfin only.

- The Jellyfin app must be open on the TV and signed in as the library's account (`MOVIENIGHT_JELLYFIN_USER`, or the first Quick Connect sign-in;
  another user's apps are only listed if that user may remote-control others). MovieNight cannot switch the TV on
  or start the app, as Cast does.
- An app left in the background can stay connected but stop accepting commands (seen on Samsung TVs):
  it then disappears from the menu until it is reopened.
- A server with a cinema-intros plugin plays its preroll first, then the film.
- When the app has not confirmed within a few seconds (a TV app waking up can be slow), the button says
  "Sent to <name>" instead of "Playing on <name>": the server delivered the command and the film usually
  starts shortly after. If the app turns the command down, the button asks you to open Jellyfin there.

Android TV: a separate app (repo movienight-androidtv) loads this UI; the UI detects the `MovieNightTV` user
agent and enables D-pad navigation (arrow keys move focus to the nearest control, Enter opens it, a larger focus
ring) and opens Plex links in the Plex app, as on phones.

</details>

<details>
<summary><b>🎞️ Media server: Plex or Jellyfin</b></summary>

`MOVIENIGHT_MEDIA_SERVER` picks one: `plex` (default) or `jellyfin`. The app never reads both.

**Jellyfin** always needs `MOVIENIGHT_JELLYFIN_URL`, plus one of two ways to read the library (not both):

- `MOVIENIGHT_JELLYFIN_USER` and `MOVIENIGHT_JELLYFIN_PASSWORD`: MovieNight signs in by itself
  (`POST /Users/AuthenticateByName`), keeps the access token in its database and signs in again if the server
  rejects it. Fully unattended, suited to automated deploys. The password is read from the environment and never
  stored, logged or returned by the API. Setting only one of the two stops the app at start.
- Neither set: the token of a Quick Connect sign-in is the library token, from the Jellyfin login (see
  [Login](#login)) or from "Connect Jellyfin" in Settings, with any `MOVIENIGHT_LOGIN` (`none` and `oidc` too, as
  with Plex's PIN). Until someone connects there is no library.

With user and password, Settings shows a read-only Jellyfin card (account, film count, any problem, "Sync now").
With neither set, the card works like Plex's. Not connected, "Connect Jellyfin" shows a 6-digit Quick Connect
code (with a link to `/web/#/quickconnect` when that URL is reachable from browsers, as on the login page); enter
it in a Jellyfin app signed in as the library's account, and MovieNight keeps that token as the library token and
syncs. If there is no library account yet (e.g. with `MOVIENIGHT_JELLYFIN_ALLOWED_USERS` and nobody connected),
the account that approves becomes the library's; any other account is refused ("Sign in as the library's
account"). Without the Jellyfin login (`none`, `oidc`) any account may connect, also after a disconnect.
Connected, "Disconnect Jellyfin" signs that token out in Jellyfin and forgets the library (films,
hidden films, image cache) until connected again; the library's account stays the app's owner, as with "Sign out
of Plex". The Settings code uses its own Jellyfin device, separate from the login's. What the account played in Jellyfin counts as watched (`MOVIENIGHT_JELLYFIN_WATCHED=0`
turns that off), "Open in Jellyfin Web" opens the film in the Jellyfin web app (at `MOVIENIGHT_JELLYFIN_PUBLIC_URL`
when set, for setups where MovieNight reaches Jellyfin by an internal name such as `http://jellyfin:8096`; "Play on <device>"
starts it on an open Jellyfin app, see Play on your TV), and with
`MOVIENIGHT_PUSH_SEEN` on, "seen it" marks are set as played there. If the account is shared with
other people, set `MOVIENIGHT_JELLYFIN_WATCHED=0` and leave `MOVIENIGHT_PUSH_SEEN` off: its played
state is not only yours. Written against the Jellyfin 12.4 API documentation (the endpoints also exist
in 10.8-10.11); played/unplayed falls back to the older path of Jellyfin 10.8.

**Switching** an existing database from one type to the other deletes, once at start, the stored
library, its servers, the films you hid ("not tonight") and the old type's settings (e.g. the stored
Plex token), plus the image cache. Seen marks, votes, Letterboxd data, tags and TMDB data are keyed by
TMDB id and stay. Marks already pushed to the old server stay on that server.

The database tables are `media_servers` and `media_items` since schema version 7 (they were
`plex_servers` and `plex_items`). Older versions of MovieNight cannot open a database after that
upgrade: `scripts/deploy.sh` backs up the database automatically before every deploy (see Deploy), and
you roll back by restoring that copy together with the previous code.

</details>

<details>
<summary><b>🔄 Refreshing Letterboxd data</b></summary>

1. On letterboxd.com go to Settings, then Data, then Export, and download the ZIP.
2. In MovieNight open Settings and upload the ZIP (or unpack it into the Letterboxd folder: it is
   imported at start when its files change).

Between exports, new diary entries arrive through RSS automatically (without their tags).

Your own lists come from the export too: each `lists/*.csv` file is a Completionist group (see Completionist).
The list files are read by the layout described there; that layout has not yet been checked against a real
Letterboxd export (the test fixture in `tests/fixtures/export/lists/` is synthetic).

</details>

## Install as an app

MovieNight is an installable web app (PWA): it opens in its own window with the MovieNight icon, without
browser bars. Open the server in the browser (signed in or on the sign-in page), then:

- **Chrome or Edge** (desktop): the install icon in the address bar, or "Install MovieNight" in the menu.
- **Safari on macOS**: File > Add to Dock.
- **Safari on iPhone or iPad**: Share > Add to Home Screen.
- **Chrome on Android**: "Install app" or "Add to Home screen" in the menu.

The app files are `/manifest.webmanifest`, `/sw.js` (a service worker that only makes the app installable,
it caches nothing) and the icons under `/static/icons/` (the iOS one also at
`/apple-touch-icon.png`, where iOS looks for it); they load without a sign-in. The install prompt
needs HTTPS or `localhost`, so with a plain-HTTP address on another machine, install is not offered.

## Login

With Plex the default is "Sign in with Plex": only the Plex account the app belongs to gets in
(`MOVIENIGHT_PLEX_OWNER`, or the first sign-in). On a TV, "Sign in with a code (TV)" shows a 4-character
code to enter at plex.tv/link on a phone that is already signed in to Plex (same account check, no typing on the TV).

With Jellyfin the default is "Sign in with Jellyfin (Quick Connect)" (`MOVIENIGHT_LOGIN=jellyfin`), with or
without `MOVIENIGHT_JELLYFIN_USER`/`_PASSWORD`: MovieNight shows a 6-digit code, you enter it in a Jellyfin app
where you are already signed in (Settings › Quick Connect, or the link to `/web/#/quickconnect` on
`MOVIENIGHT_JELLYFIN_PUBLIC_URL`, else on `MOVIENIGHT_JELLYFIN_URL` unless that one is internal, like `localhost`,
a compose service name, `host.docker.internal` or a `.local` / `.internal` name), and the page signs in by itself.
This also works on a TV or in the Android TV app: the code is shown on screen and you approve it from a phone or
another signed-in Jellyfin app, with no typing on the TV. Quick Connect must be on in the Jellyfin dashboard
(General › Quick Connect).

Who gets in: the users in `MOVIENIGHT_JELLYFIN_ALLOWED_USERS` (user names or ids, an id with or without dashes);
if empty, `MOVIENIGHT_JELLYFIN_USER`; if that is not set either, the library's account (below).

Without `MOVIENIGHT_JELLYFIN_USER`/`_PASSWORD` (only `MOVIENIGHT_JELLYFIN_URL` set) the first Jellyfin user to sign
in with Quick Connect owns the app (like Plex's first sign-in) and MovieNight keeps that sign-in's token as the
library token. That is the library's account: its played films count as watched, and remote play needs the Jellyfin
app signed in as it. With `MOVIENIGHT_JELLYFIN_ALLOWED_USERS` the first listed user to sign in provides the token.
Ownership follows the Jellyfin server (its ServerId): another address of the same server in `MOVIENIGHT_JELLYFIN_URL`
keeps the owner, while switching between user/password and Quick Connect (or changing `MOVIENIGHT_JELLYFIN_USER`)
resets it and the next sign-in becomes the owner.
If Jellyfin later rejects the token (the device signed out under Dashboard › Devices, a password change), Settings
asks to connect again: "Connect Jellyfin" there (Quick Connect as the library's account) or signing in again
through this page. MovieNight cannot sign in again by itself, so sync and remote play stop until then.

Each sign-in uses its own Jellyfin device, and MovieNight signs it out as soon as it knows who you are. The
exception is the sign-in whose token became the library token (no user and password): that device stays under
Dashboard › Devices. Later sign-ins never touch the library's session. Only if Jellyfin does not answer while a
sign-in completes can a device remain there; the page then asks for a new code.

Other modes: `MOVIENIGHT_LOGIN=oidc` leaves only OIDC (below), and `MOVIENIGHT_LOGIN=none` turns login off (private
network only; to let everyone in and connect from Settings, set `none`, since an empty `MOVIENIGHT_LOGIN` means the
Jellyfin login). In both, without `MOVIENIGHT_JELLYFIN_USER`/`_PASSWORD` the library is connected from Settings
("Connect Jellyfin", Quick Connect code), as Plex's PIN: with no Jellyfin login there is no app owner tied to
Jellyfin, so any Jellyfin account may connect it, also replacing a previous one after "Disconnect Jellyfin". With
the Jellyfin login the rules above stay: the first sign-in owns the app and only the library's account may
reconnect. With combined methods (`MOVIENIGHT_LOGIN=jellyfin,oidc`) the library's account remains the owner: an
OIDC session can neither disconnect the library nor connect another Jellyfin account from Settings once an owner
exists. Settings shows the "not set" problem only without `MOVIENIGHT_JELLYFIN_URL`. Without
`MOVIENIGHT_JELLYFIN_URL` the Jellyfin login cannot run, and with no other login the app answers 503 instead of
running open. `MOVIENIGHT_LOGIN=plex` with Jellyfin (or `jellyfin` with Plex), or only one of
`MOVIENIGHT_JELLYFIN_USER`/`_PASSWORD`, stops the app at start.

Set `MOVIENIGHT_OIDC_ISSUER`, `MOVIENIGHT_OIDC_CLIENT_ID` and `MOVIENIGHT_PUBLIC_URL` to require a
login through an OpenID Connect provider (Pocket ID, Authelia, Keycloak…). Create a **public client
with PKCE** there, with the redirect `<MOVIENIGHT_PUBLIC_URL>/login/callback`.
`MOVIENIGHT_OIDC_ALLOWED_SUBS` (comma-separated `sub` claims) limits who gets in. With an issuer but
no client id the app answers 503: it never runs open by accident. Sessions last 30 days.

## AI chat (optional)

<details>
<summary><b>Providers, budget and example</b></summary>

An "Ask" tab lets you describe what you feel like watching; an AI model answers with films from your
library, using tools that search the library, read film details and your taste profile. Two kinds of
provider work:

| Variable | Meaning |
|---|---|
| `MOVIENIGHT_AI_PROVIDER` | `anthropic` (default) or `openai` = any OpenAI-compatible endpoint (Groq, OpenAI, a local server…). Unset with `MOVIENIGHT_AI_BASE_URL` set means `openai`. |
| `ANTHROPIC_API_KEY` | key for `anthropic` (`MOVIENIGHT_AI_MODEL` defaults to `claude-opus-5-5`) |
| `MOVIENIGHT_AI_BASE_URL` | `openai` only, e.g. `https://api.groq.com/openai/v1` |
| `MOVIENIGHT_AI_API_KEY` | `openai` only: the provider's key |
| `MOVIENIGHT_AI_MODEL` | model id; required for `openai` (no default). The model must support streaming tool calls. |
| `MOVIENIGHT_AI_PRICE_INPUT` / `_OUTPUT` | `openai` only: USD per 1M tokens for the spend estimate; default `0` (free tier) |
| `MOVIENIGHT_AI_MAX_TOKENS` | `openai` only: reply cap per request, default `2048` (free tiers meter tokens per minute) |
| `MOVIENIGHT_AI_DAILY_TOKENS` | tokens per UTC day, `0` = no limit. Default `100000` for `openai`, no limit for `anthropic` |

The chat stays hidden until the chosen provider is fully configured; `GET /api/chat/status` names the
missing variable (never a value). Example for Groq's free tier:

```sh
MOVIENIGHT_AI_PROVIDER=openai
MOVIENIGHT_AI_BASE_URL=https://api.groq.com/openai/v1
MOVIENIGHT_AI_API_KEY=gsk_...
MOVIENIGHT_AI_MODEL=openai/gpt-oss-120b
```

A free tier's own limits are the real cap there (Groq for that model: 10 requests/minute,
100/day, 8K tokens/minute, 200K/day as of 2026-12; one question takes 2-5 requests). Groq counts them per
organization, so every app with a key of the same account and the same model shares them. When they are hit,
the chat says so and you try again later.

`MOVIENIGHT_AI_DAILY_TOKENS` keeps MovieNight to a part of such a quota. Before each request the app adds an
estimate of it (its text plus the reply cap) to the tokens used that UTC day, and does not send it if the total
would pass the limit; Ask says so and works again at 00:00 UTC. Cached tokens count too. The Ask tab shows
today's tokens.

A monthly spending quota protects your tokens: `MOVIENIGHT_AI_MONTHLY_BUDGET_USD` (default `2.00`, `0` = no
limit). Usage is counted per UTC month and priced from list prices (Claude models) or the
`MOVIENIGHT_AI_PRICE_*` values (other models), so it is an estimate, not the invoice. With price `0` it
never trips; the usage line then shows questions and tokens only. Once the budget is reached, new
questions get a short "budget used" reply (no API call) until the 1st. A hard cap can also be set on the
provider's console.

### Taste analysis (optional, off by default)

With `MOVIENIGHT_AI_TASTE=1` and a configured provider, the AI looks once a day, after a sync, for taste
patterns the model cannot express (tone, pacing, themes), and scores your best-ranked unwatched films against
them. The score becomes one more ranking component **only if it predicts your ratings better**: the patterns are
tested on films they were not drawn from (5 folds, the same rule as the weight tuning: a mean Spearman gain of at
least 0.02 and an improvement in 3 of 5 folds). Otherwise it has no effect.

- A test takes about 20 requests (about 70K tokens with Groq's `openai/gpt-oss-120b`). It is repeated only after
  10 or more new or changed ratings, or after 30 days. If it passes, one more request finds the patterns from all
  your ratings and about 18 score your top 300 unwatched films; later days only score films new to that list.
- `MOVIENIGHT_AI_TASTE_DAILY_TOKENS` (default `50000`, `0` = no own limit) caps the job's tokens per UTC day, so
  the chat keeps the rest of `MOVIENIGHT_AI_DAILY_TOKENS`. The job also stops at that daily limit and at the
  monthly budget, which it shares with the chat. A stopped job continues the next day from its saved replies.
- An AI error never stops a sync; the last adopted scores stay in use.
- Switching it off (removing `MOVIENIGHT_AI_TASTE` or the provider) takes the component out of the ranking at once;
  the stored scores are kept and are used again if you switch it back on.
- Measured result: on a library with about 250 rated films the test failed (mean gain −0.04; in 4 of 5 folds the
  best AI weight was 0), so the feature is kept off and the code stays for reference. An offline experiment,
  `scripts/ai_taste_experiment.py`, had shown only a small gain (+0.03 over 3 splits) that was within noise.
- For the measurement behind it, see `scripts/ai_taste_experiment.py`.
- Taste → "How well does it know you?" lists the patterns in plain words (liked or disliked, when they were
  found, whether they are in use, and the validation's mean gain). Each pattern has a **Dismiss** button. A
  dismissed pattern is kept out of the scoring: the scores made with it stop being used at once (the AI
  component is off until the next daily run scores the remaining patterns again) and the job does not use it again while it stays
  dismissed. The validation keeps the gain of the full pattern set until the next validation.
  With the job off (the default) or without a provider the section does not appear at all, no AI request is
  made and the ranking has no AI component.
  - API (signed-in user, like the rest): `GET /api/ai-taste` → `{"enabled", "reason" ("off" | "provider" | null),
    "patterns": [{"id", "direction", "pattern"}], "patterns_at", "validation": {"at", "gain", "fold_gains", "weight",
    "adopted"} | null, "in_use"}`; `POST /api/ai-taste/patterns/{id}/dismiss` → the same state. 409 `ai_taste.off` when
    the job is off or has no provider; 404 `ai_taste.unknown` when the id is not one of the stored patterns.

</details>

## Privacy

Your Letterboxd export and the Plex token or Jellyfin access token are stored only in the local data
volume (`./data`); the Jellyfin password stays in the environment. Nothing is sent anywhere except the
Letterboxd RSS feed, plex.tv and your Plex servers (with Plex), your Jellyfin server (with Jellyfin),
TMDB and, if you enable the chat, the configured AI provider. Each chat question sends it your taste profile (top
genres, directors, cast, your highest-rated and recently watched titles), titles and details from your
library, and the conversation itself. With the taste analysis on (`MOVIENIGHT_AI_TASTE`), it is also sent, once a day and without a question, your ratings with the titles, genres, keywords and descriptions of the rated films, and the same details of your top unwatched library films. Free tiers may keep or use that data on their own terms: read the
provider's data policy before you turn the chat on. Without the optional login, keep the service on a private
network (VPN or a reverse proxy with access control).

## Health

`GET /healthz` returns `{"ok": true}`. The container health check uses the same endpoint.

## Releases and deployment

<details>
<summary><b>Releases (versioning)</b></summary>

Every push to `main` publishes a new version: a `vX.Y.Z` git tag, a GitHub Release and a Docker
image (linux/amd64 and linux/arm64) at `ghcr.io/andreub/movienight`, tagged `X.Y.Z`, `X.Y`, `X`,
`latest` and `sha-<short>`. The GHCR package is public, like the repo: `docker pull ghcr.io/andreub/movienight` needs no login.

The version comes from the title of the merged PR, which must follow Conventional Commits
(`type(scope): subject`; a PR check enforces it). If the push has no PR, the commit subject is used.

| Title | Bump |
| --- | --- |
| `type!: ...` or `BREAKING CHANGE:` in the PR body | major |
| `feat: ...` | minor |
| anything else (`fix`, `perf`, `refactor`, `docs`, `chore`, `ci`, `test`, `build`, `style`, `revert`) | patch |

The bump applies to the latest `vX.Y.Z` tag; with no tag yet the first release is `v1.0.0`. Tests
must pass before a release is cut.

</details>

<details>
<summary><b>Deploy, backups and preview deploys</b></summary>

Merging a PR to `main` runs the Release workflow (see Releases), which pushes
`ghcr.io/andreub/movienight:latest`. The home server runs that image and Watchtower pulls it on its
own schedule, so nothing else is needed.

To get it immediately, from a checkout at `origin/main`:

```sh
scripts/deploy.sh                       # HOST defaults to your ssh alias, see .deploy.env.example
CONTAINER=movienight-jf scripts/deploy.sh   # another instance running the same image
SKIP_WAIT=1 scripts/deploy.sh           # do not wait for the Release workflow
```

The script checks that `HEAD` is `origin/main`, waits for that commit's Release run, asks Watchtower
on the server to update the image (HTTP API `POST /v1/update?image=...`, token read on the server),
and waits up to five minutes until the container is healthy and its
`org.opencontainers.image.version` label matches the released version.

Settings (`HOST`, `CONTAINER`, `IMAGE`, `TAG_VAR`) can also live in a git-ignored `.deploy.env.local`
at the repo root; copy `.deploy.env.example`. Variables set in the environment win over the file.

#### Automatic database backup

Before it changes the container (a release, a preview, or the return to `latest`) the script backs up
the database inside the running container with SQLite's online backup API, so the copy is consistent
while the app writes, and checks it with `PRAGMA integrity_check`. The copy is
`movienight.db.bak-auto-<UTC time>-pre-<target>` next to the database; the newest `KEEP_BACKUPS` (5)
are kept and other files are never touched. If the backup fails the deploy stops; if the container is
not running it only warns. Settings: `DB_PATH` (default `/data/movienight.db`, a path inside the
container), `KEEP_BACKUPS`, and `NO_BACKUP=1` to skip it.

To restore: stop the container, copy the chosen `.bak-auto-*` file over `movienight.db`, delete
`movienight.db-wal` and `movienight.db-shm`, and start the container (on the matching code version).

#### Testing a branch or PR before merging

```sh
scripts/deploy.sh 12          # a PR number
scripts/deploy.sh feat/x      # or a branch name
scripts/deploy.sh             # from main: back to :latest
```

The script resolves the branch head on `origin`, dispatches the manual **Preview image** workflow
on `main` with the branch as its `ref` input, so branches cut before that workflow existed work too
(tests, then a multi-arch image of the branch head tagged `sha-<7>` and `branch-<name>`, never
`latest`, no release), unless that commit already has a successful Release run (a `main` commit).
Previews are always rebuilt. The script then recreates the container on `sha-<7>` through its
docker compose project and waits until it is healthy and its `org.opencontainers.image.revision`
label is the commit. `SKIP_WAIT=1` skips the build wait. Local `HEAD` differing from the branch, or
unpushed commits, only produce a warning: what gets deployed is `origin/<branch>`.

One-time change on the server: the compose file must take the tag from a variable, so the script can
choose it (the variable name can be changed with `TAG_VAR`; the script refuses to deploy otherwise):

```yaml
image: ghcr.io/andreub/movienight:${MOVIENIGHT_TAG:-latest}
```

Notes:

- Watchtower does not move a preview: the container stays on its `sha-<7>` tag. Run
  `scripts/deploy.sh` with no argument from an up-to-date `main` to recreate it on `latest`.
- A preview runs against the same data volume as production. For a PR with migrations, take a
  database backup first (see above; the script makes one automatically).

</details>

## Testing

```sh
uv run pytest
```

pytest with `pytest-asyncio` (auto mode); the suite lives in `tests/` and covers the API, sync, recommender,
Completionist, Plex/Jellyfin/Seerr clients, login and chat. Tests must pass before a release is cut.

## Project layout

```
src/movienight/            FastAPI app (app.py), sync jobs (sync.py), SQLite storage (db.py)
  recommender.py           Taste scoring and recommendations
  completion.py            Completionist groups (sagas, lists, people)
  letterboxd.py, tmdb.py   Letterboxd import/RSS and TMDB client
  lbexport.py              Seen marks to Letterboxd (CSV for its importer)
  plex.py, jellyfin.py     Media server clients (servers.py picks one); Jellyfin remote play
  seerr.py, cast.py        Seerr requests, Google Cast playback
  auth.py, chat.py         Login (Plex / Jellyfin Quick Connect / OIDC) and the optional AI chat
  static/                  Vanilla JS/CSS frontend (no build step), PWA manifest, service worker and icons
  data/lists/              Bundled canonical lists for Completionist
tests/                     pytest suite
scripts/deploy.sh          Deploy / preview deploy to your server
scripts/build_list.py      Builds a canonical list from scripts/lists/*.tsv (dev only, needs a TMDB token)
scripts/ai_taste_experiment.py  Measures whether AI taste patterns predict ratings better (dev only; sends ratings to the AI provider)
.github/workflows/         Release, Preview image, PR title check
Dockerfile                 Non-root image, read-only root filesystem at runtime
docker-compose.yml         Local run with a private data volume
```

## Credits and attribution

<a href="https://www.themoviedb.org"><img src="https://www.themoviedb.org/assets/v4/logos/v2/blue_short-8e7b30f73a4020692ccca9c88bafe5dcb6f8a62a4c6bc55cd9ba82bb2cd95f6c.svg" alt="TMDB" width="120"></a>

This product uses the TMDB API but is not endorsed or certified by TMDB. Film data and images come from
[The Movie Database](https://www.themoviedb.org).

Letterboxd, Plex, Jellyfin, Seerr, Google Cast, Anthropic, OpenAI and any other AI provider you configure are
trademarks of their respective owners. MovieNight is an independent project and is not affiliated with or
endorsed by any of them.

The bundled Completionist lists in `src/movienight/data/lists/` follow the Academy Awards Best Picture winners and the
BFI Sight and Sound 2022 critics' poll; the film details and images in them come from TMDB.

The frontend has no bundled third-party JavaScript or CSS. The Seerr logo (`static/seerr.svg`) comes from the
[Seerr](https://github.com/seerr-team/seerr) project (MIT). The two fonts (Atkinson Hyperlegible, Big Shoulders
Display) are loaded from Google Fonts and are licensed under the SIL Open Font License 1.1.

## License

Copyright (C) 2026 andreub (https://github.com/andreub)

MovieNight is free software, licensed under the [GNU Affero General Public License v3.0](LICENSE) or, at your
option, any later version. If you run a modified version as a network service, the AGPL requires you to offer
its users the corresponding source code.
