# Dashboard Overview

A feature-by-feature inventory of the Pi Dashboard. The project README focuses
on running it; this doc describes what shows up on screen and what each panel
does. See [`README.md`](../README.md) for run/setup instructions and
[`docs/deployment.md`](deployment.md) for the Pi-side deployment flow.

The UI is three panels — **NHL**, **Weather**, **RSS** — laid out in a
responsive grid. Each panel rotates between one or more stacked "views" with
shared dot/prev-next controls and touch-swipe support. All upstream data is
proxied through the local server (`/api/*`) and cached with stale-on-failure
fallback so the kiosk stays useful when an external API blips.

---

## NHL Panel

Source: `src/parsers/nhl.py`, rendering in `src/public/js/nhl.js` (`renderNHL`,
`renderGameDetails`).

### Today vs Yesterday rotation

- The panel has two views: **today's** games and **yesterday's** games.
- When *no* game is currently live, the panel rotates between today and
  yesterday on the configured cadence (`rotation.nhlPanelSeconds`, default
  falls back to `rotation.weatherPanelSeconds`), but only when yesterday has
  at least one game.
- When a live game is in progress, the panel **pins to today** and the
  rotation collapses to a single view until the game ends.
- Game cards are always full size and at most two wide. When a day's slate
  has more rows than fit the panel, it's split across extra pages (each its
  own rotation view with its own dot), so a busy night rotates through
  several screens instead of scrolling or shrinking. On a live night the
  panel still pins to today, but rotates through today's pages. Phone layout
  isn't paged; it scrolls a single column.
- A day with no games (e.g. an off night in the schedule) shows a large
  arena-styled "No Games Today" / "No Games Yesterday" card with the date,
  in the same style as the "Puck Drop" countdown.
- The server anchors on the Pi's local date and hits
  `/schedule/<YYYY-MM-DD>` upstream rather than `/schedule/now`, which lags
  the calendar rollover.

### Off-season behaviour

- When both today and yesterday have no games, the server first checks the
  next 7 days for any upcoming game. If one is scheduled, this is treated as a
  mid-season schedule gap (e.g. All-Star break) and normal scoring continues —
  off-season behaviour does not kick in.
- Only when there are no games today, yesterday, or in the coming week does the
  server search backwards up to 7 days for the most recent day with games.
- If found, the panel alternates between the scores from that final game day
  and a Stanley Cup winner banner (e.g. "🏆 Florida Panthers win the Stanley
  Cup!"). When the last games weren't Cup Final clinchers, it falls back to
  a generic "🏒 See you next season!" message.
- When there are no games today, yesterday, in the coming week, *or* in the
  prior week (deep off-season), the NHL panel repurposes itself to cycle
  through weather, clock, and countdown views — the same content shown in the
  weather panel. The same upcoming-game check guards this, so a short
  mid-season gap with a game on the horizon keeps the normal panel rather than
  flipping to weather/clock.
- During the deep off-season the panel also cycles a "Puck Drop" hero
  countdown to the next season's opener. The date comes from the NHL
  schedule's own `regularSeasonStartDate`, with `nhl.seasonStart` (an ISO
  date, e.g. `2026-09-29`) as a fallback: an arena-styled view (pure-CSS rink lighting, no image
  assets) with a live days/hours/mins/secs counter and a "Until the 2026-27
  NHL Season" caption whose year range is derived from the start date. The
  seconds tick only while the view is on-screen. If the date is unset — or
  already in the past — the view is dropped from the rotation rather than shown.
- On the eve of the opener (and opening day itself) the panel drops the
  off-season views entirely and shows the regular scores view. On opening day
  today's games load normally; on the day before — when today is still empty —
  the server surfaces the opening-night slate so the panel previews tomorrow's
  matchups (titled "Opening Night") instead of sitting on "No games today".

### Game card

For each game the panel shows a card with:

- **Status pill** — colour-coded by state:
  - `LIVE` / `CRIT`: red `● LIVE` pill (the dot pulses with the `livePulse` effect, static otherwise) paired with a quieter
    period chip (`1ST` / `2ND` / `OT` / `SO`).
  - `FUT` / `PRE`: scheduled, shows local start time (en-US, 12-hour).
  - `OFF` / `FINAL`: muted "Final", "Final/OT", or "Final/SO".
- **Live-card colored fade** — live cards get a subtle red radial fade in
  the top-left corner so they read as "in progress" at a glance.
- **Per-team color bars** — the thin vertical bar beside each team row
  uses the team's primary brand color (shared with the detail modal).
- **Winner / leader glyph** — finished games show a ▶ next to the
  winning team; live games show one next to whichever team is currently
  leading. Suppressed for tied games and scheduled games.
- **Tied-game cue** — live games where the score is level get a warmer
  card border accent.
- **Team rows** — logo, common name, score. The leading team (live) or
  winning team (final) is visually emphasised; the losing team is dimmed.
- **Favourite-team star** — see below.
- **Playoff round badge** — see below.
- **Series text** — for playoff games: `Game 5 (EDM leads 3-2)`,
  `Game 7 (tied 3-3)`, `Game 6 (VAN won 4-2) ✅`, etc.

### Favourite teams

Configured via `nhl.favorites` in `config.json` (array of three-letter team
abbreviations, e.g. `["EDM", "VAN", "MTL"]`).

- Each favourited team gets a **★ star** before its name.
- Within each status group (live / scheduled / final), favourites bubble to
  the top so the games you care about appear first.

### Next-game chip

Set `nhl.primaryTeam` in `config.json` to one team abbreviation (e.g. `"EDM"`)
and the NHL panel header shows a small chip with that team's logo, its next
game, and the opponent's logo. It stays put while the panel rotates:

- Upcoming: `Tue 7:00 PM vs CGY` (`@` for away games; `Tomorrow`, or a date
  such as `Jan 5` from a week out).
- Game day: `Tonight 7:00 PM vs CGY`, brighter and outlined in the team colour.
- Playing now: `● 3–2 CGY · 2nd`, with the primary team's score first.
- Once the game ends, it moves on to the next one.

Clicking it opens the game details modal. It looks 12 days ahead, skips
postponed and cancelled games, and is hidden when nothing is found, when
`primaryTeam` is blank, or while the opening-night preview is showing. It is independent of `nhl.favorites`.

### Playoff round badge

Playoff games (`gameType === 3`) get a Roman-numeral badge derived from the
upstream `seriesStatus.round`:

- `I` — Round 1
- `II` — Round 2
- `III` — Conference Final
- `IV` — Stanley Cup Final

Hovering the badge shows the long label as a tooltip. Regular-season games
have no badge.

### Game details modal

Clicking a game card (or pressing Enter / Space when keyboard-focused) opens
a side-sheet modal with extra information. The modal:

- Has a focus trap (Tab cycles within the sheet) and is dismissible with
  Escape, the Close button, or a backdrop click.
- Renders all upstream-derived strings via DOM APIs (`textContent`) — no
  HTML injection from the third-party feed.

Fields shown when available:

- Full team names (e.g. "Tampa Bay Lightning"), abbreviations, scores,
  favourite stars.
- Status, start time.
- Venue, with a "(neutral site)" annotation when applicable.
- Game type label (Preseason / Regular Season / Playoffs / All-Star).
- Series info for playoff games (round title, game number, current series
  state).
- Broadcasts — deduped network + country code (e.g. "TNT US", "SN CA").
- Betting odds — single representative moneyline value per team
  (American format preferred, e.g. `+142` / `-170`).
- Links: **Game center**, **Series page**, **Tickets** — open in a new tab,
  rel=noopener. Site-relative paths from the upstream are normalised to
  `https://www.nhl.com/...`.

### Debug date override

`GET /api/nhl?date=YYYY-MM-DD` returns a single-day envelope (no yesterday
view). Useful for verifying playoff / final-state rendering without waiting
for live data.

---

## Weather Panel

The weather panel stacks up to **four views** inside one panel and rotates
through whichever ones are configured. The panel's "X ago" label refreshes
when any of its views fetches fresh data.

### Weather view

Source: Open-Meteo (`src/parsers/weather.py`).

- **Hero block** — current temperature (rounded, with unit), weather-code
  emoji + label (e.g. "Partly cloudy ⛅"), wind speed, humidity.
- **Atmospheric backdrop** — a pure-CSS "sky" gradient painted behind the view
  (no image assets), keyed to the current WMO condition (clear / clouds / fog /
  rain / snow / storm) with a soft sun-or-moon glow orb. Deepens after dark via
  Open-Meteo's `is_day` flag. Scoped to the weather view only.
- **Daily strip** — 4-day forecast (today + 3) in a contained card: short
  weekday label, icon, and min/max range (min in blue, max in amber).
- **Clickable** — the entire weather view is a link to
  `https://www.windy.com/?<lat>,<lon>,9` for a detailed forecast at the
  configured coordinates. Opens in a new tab. Configured via
  `weather.latitude` / `weather.longitude` in `config.json`.
- **Label** — `weather.label` (e.g. city name) renders next to the panel
  title; hidden on the other rotation views.

### Calendar view

Source: one or more public iCalendar (`.ics`) URLs (`src/parsers/calendar.py`).

- Configured via `calendar.urls` in `config.json` (or, more typically,
  `config.local.json`). The view is suppressed entirely when no URLs are
  configured.
- Multiple feeds are merged. Today's events only. An event that appears in
  more than one feed (same UID and start time, e.g. a personal calendar that
  also includes a shared one) is shown once, from the first feed listed.
- All-day events are listed first ("All day"), followed by timed events
  sorted by start time.
- Sits on a dark accent-lit scene (matching the sibling clock/countdown
  views) with a faint calendar-page watermark (`calendar-bg.svg`) behind the
  agenda.
- Each event renders as a card (matching the RSS panel): a coloured left
  accent bar hued by time of day (amber morning / cyan afternoon / purple
  evening / blue all-day), a contextual emoji picked from keywords in the
  title (🎂 birthday, 👥 meeting, 🩺 appointment, ✈️ flight, …), and a
  pill-shaped time badge. Empty and error states get a centred icon.
- TZID-aware: `Z` (UTC) and `TZID=<IANA name>` (e.g. America/Vancouver) are
  resolved via stdlib `zoneinfo` and converted to host-local time. Floating
  / unknown TZIDs fall back to naive parsing with a server-side warning.
- Recurring events (`RRULE`) are expanded to today's instances, shown at
  today's date and time: `DAILY`, `WEEKLY` (with `BYDAY`, `WKST=MO|SU`),
  `MONTHLY` (`BYMONTHDAY`, or ordinal `BYDAY` such as `2TU` / `-1FR`) and
  `YEARLY`, with `INTERVAL`, `COUNT` and `UNTIL`. `EXDATE`s and moved or
  cancelled single instances (`RECURRENCE-ID` overrides) are honoured, and
  `STATUS:CANCELLED` events are hidden. A series using anything else
  (`BYSETPOS`, `RDATE`, `EXRULE`, `FREQ=HOURLY`, …) is skipped whole rather
  than shown partially, and logged to stderr.

### Clock view

- Large 12-hour time + a manually-built date string
  (`Tuesday, May 6th, 2026`). Always renders en-US locale to avoid silent
  24-hour regressions on the Pi's default system locale.
- **Styling** — a pure-CSS twilight-gradient hero (same scene treatment as the
  "Puck Drop" season view). The time glows softly with a smaller accent
  meridiem (AM/PM), over a spaced uppercase date caption.
- **Seconds** — shown under the AM/PM, set by the `clockSeconds` effect
  (`off` / `simple` / `full`; off in `lite`, see
  [Visual effects](#visual-effects)). Re-renders every second while shown,
  every minute otherwise.
- **Shows the Pi's time on every device** — the time and date come from the
  dashboard host's clock and UTC offset (`/api/time`, re-synced every 10
  minutes and after a wake), not the viewing browser's. A laptop in another
  time zone, a device with a drifting clock, or a Chromium with stale bundled
  zone rules all show the same time as the kiosk.
- Always present (no config flag).

### Countdown view

Source: `countdowns` in `config.local.json` (array of `{date, title, icon?}`
entries, managed via the debug panel UI).

- Dates can be `YYYY-MM-DD` (one-time) or `MM-DD` (annual/recurring every
  year). Annual events automatically resolve to the next occurrence — if the
  date hasn't passed yet this year it counts down to this year, otherwise next
  year. Annual events are never shown as "past".
- Picks the **nearest upcoming** date. If all are past, shows the
  most-recent past one as "X is past, what's next?".
- Same-day entries render as `Today is <title>`; future entries as
  `<N> day(s) until <title>`.
- **Styling** — a hero countdown styled to match the season view: an
  accent-lit gradient scene, a glowing number, a spaced uppercase caption, and
  a divider with accent streaks (mirrors the season view's 🏒 divider).
- **Per-event icon** — each entry may set an optional `icon` emoji shown in the
  divider (e.g. `🎄` for Christmas). Entries without an `icon` fall back to the
  default ⏳ hourglass. Editable in the debug panel's manage view.
- View is suppressed entirely when no countdowns are configured.
- Re-renders hourly so the day count rolls over at midnight without a page
  reload.
- **Manage via debug panel**: open the debug overlay (press `d` or tap the
  dot) → "Countdowns → manage ›" to add, edit, or remove entries. Changes
  are persisted to `config.local.json` (gitignored) so no git operations are
  needed on the Pi. Clicking an entry's text also opens it for editing.

---

## RSS Panel

Source: `src/parsers/rss.py`, rendering in `src/public/js/rss.js` (`renderRSS`).

- Configured via `rss` in `config.json` — array of `{name, url}`. All feeds
  are merged into one "News" stream.
- Cadence: `rotation.rssSeconds` (default 30 seconds).
- `/api/rss` returns every page of the merged stream at once; the browser
  re-fetches it every 5 minutes (and on wake), and each rotation shows the
  next page (4 items) from what it already has, without a request.
- Cross-fades the panel body and header on swap (~200 ms).
- Per-feed logo: extracted from `<channel><image><url>` (RSS 2.0),
  `<media:thumbnail>`, or Atom `<logo>` / `<icon>`. Falls back to a built-in
  generic RSS icon when none is present or the upstream URL fails to load.
- Item images: extracted from `<media:thumbnail>` / `<media:content>`,
  `<enclosure type="image/...">`, or the first `<img>` inside an HTML-bearing
  description / summary / content field.
- **Both RSS 2.0 (`<item>`) and Atom (`<entry>`) are supported** via a
  shared item-builder.
- **Balanced selection across feeds:** with N feeds configured, 4×N articles
  are selected, 4 per page (so N pages). Each article is scored by its age
  plus 12 hours (`RANK_PENALTY_HOURS`) for every newer article from the same
  feed, and the lowest scores win. A busy feed can still take more than 4
  slots, but each extra story has to beat slower feeds' stories by more.
- **Newest-article guarantee:** a feed's newest article always gets a slot
  while it is under 7 days old (`GUARANTEE_DAYS`) or has no parseable date.
  After that it has to earn one on score, so a quiet feed doesn't repeat the
  same old post every rotation.
- **Mixed pages:** articles are shown in score order rather than grouped by
  feed. A slow feed's new post appears near the front and moves back as it
  ages.
- Clicking an item opens the article in a new tab.
- **Card layout:** each item is a card with a coloured left accent bar, a
  thumbnail, source name + logo, and headline on one line, with an
  "**X ago**" timestamp on a second line beneath it. Headlines too long for
  the card are truncated with an ellipsis. Fresh stories (< 6 h) also get a ⚡
  bolt next to the timestamp.
- **Per-item age tint:** the accent bar, background wash, and timestamp colour
  follow a heat scale keyed to hours since publication (server-computed
  `ageHours`): green (< 6 h), yellow (< 24 h), amber (< 3 days), red (≥ 3
  days). Items with no parseable date stay neutral; the feed-level "aged" tint
  below takes precedence when both apply.
- **Staleness escalation:** `mark_stale_feeds` (`rss.py`) judges each feed by
  its newest article's age and escalates through three tiers rather than a
  single dead/alive cutoff:
  - **≥ 14 days** (`STALE_AGED_DAYS`) — the feed's items are still shown, each
    with a subtle "aged" background tint.
  - **≥ 20 days** (`STALE_WARN_DAYS`) — a loud red warning entry ("no new
    stories in N days — feed still active?") takes the place of the feed's
    oldest selected story (dropped), so the total item count — and pagination —
    is unaffected; the remaining (still-shown) items are marked aged.
  - **≥ 30 days** (`STALE_HIDE_DAYS`) — the feed is excluded before articles
    are selected, so it takes no slots and the 4×N total is filled from
    live feeds. The feed is still fetched and parsed every
    request, so a new post immediately un-hides it.

  The 14- and 20-day tiers only show for a feed that still earns a slot, since
  the newest-article guarantee ends at 7 days. With several busy feeds
  configured, a quiet feed usually drops off the panel without a warning; the
  debug panel's cache table still lists it, with its newest article's age.

  This catches feeds that are *dead but still responsive* — e.g. CBC's legacy
  `rss.cbc.ca/lineup/*` feeds keep returning HTTP 200 with a months-old frozen
  snapshot after CBC moved to `www.cbc.ca/webfeed/rss/*`. The fetch never
  errors, so the [stale-data fallback](#stale-data-fallback) can't detect it;
  the age check can. Use the newer `www.cbc.ca/webfeed/rss/*` hosts for CBC
  feeds.

---

## Cross-cutting features

### Rotator controls

Every panel uses the same `createRotator` abstraction:

- **Dots** — one per view, click to jump.
- **Prev / next arrows** (`‹` / `›`) — step by one.
- **Touch swipe** — left = next, right = previous. Requires ≥40 px X-delta
  and X must dominate Y by 1.5× (so vertical scrolling stays responsive).
- All controls share the same `.rot-*` CSS classes so they look consistent
  across panels.

### Background image (frosted panels)

Off by default — with nothing configured the layout keeps its flat dark
background and solid panels.

- `background.image` points at an image **on the machine running the
  dashboard** (the Pi), not a URL: absolute, `~`-relative, or relative to
  `src/`. `.png`, `.jpg`/`.jpeg`, `.gif`, `.webp`, `.avif` and `.bmp` are
  accepted; anything else is ignored.
- The server resolves the path per request (`resolve_background_image` in
  `src/config.py`) and streams the file from `/api/background`. It lives
  outside `public/`, so it is not a checked-in asset and can be swapped on the
  Pi without touching the repo.
- `/api/config` reports `background.{enabled, dim, blur}`; `js/main.js`
  (`applyBackground`) adds `.has-bg` to `<body>` and sets `--bg-image` and
  `--bg-dim`.
- With a background active the panels become frosted glass, gaining a
  hairline border and drop shadow, and the image shows through the gutters
  between them. The frosting is not a live `backdrop-filter` (which the Pi
  composites in software and would pin a CPU core): `frostBackground` blurs
  the wallpaper once into a small canvas at load, sets `--bg-image-frosted`
  and `.has-bg-blur`, and each panel paints that copy viewport-fixed so it
  lines up with the photo behind. The glass
  vars are scoped to `.panel`, so the debug and game sheets stay opaque.
- `background.dim` (0–0.95, default 0.45) is a black scrim over the photo —
  raise it if a busy image is fighting the text. `background.blur` (0–60 px,
  default 18) is the panel blur radius; `0` keeps the translucency but skips
  `backdrop-filter` entirely, which is the cheaper option on slower Pis.
- A bad path is not an error: the panel chrome simply stays solid. The debug
  overlay's **Background** row distinguishes "not set" from "configured but
  not found".

### Cross-fade transitions

- NHL and weather toggle a `.active` class on stacked `.view` elements; CSS
  fades the active view in.
- RSS dims the panel header + body, swaps `innerHTML`, then fades back in.

### Stale-data fallback

Every upstream fetch (NHL, weather, RSS, calendar) goes through `fetch_cached`
in `src/cache.py` with a per-URL TTL (NHL: 20 s for the week holding today,
1 h for later weeks, 6 h for past weeks; weather: 600 s; RSS: 900 s;
calendar: 300 s). On upstream failure, the cached body is returned even if
expired — the dashboard keeps showing the last good data instead of an empty
panel.

A failed URL isn't retried for 60 s: requests in that window get the stale
body (or the same error) immediately rather than each waiting out the 10 s
timeout. Concurrent requests for the same URL share one upstream fetch, and
the RSS feeds and calendars are fetched in parallel. For RSS and calendars an
expired entry is served immediately while it refreshes in the background, so
those requests never wait on an upstream once it has been fetched once.

When even the cache is empty, the API returns
`{ "error": "<message>" }` with HTTP 200 and the panel renders an inline
warning without destroying the rest of the layout.

### Auto-reload after deploy

- `GET /api/version` returns the current git SHA (computed once at server
  startup).
- The frontend polls it every 30 s and reloads the page when the SHA
  changes — i.e. as soon as the Pi's `update-dashboard.sh` cron has pulled
  and restarted the service.
- See [`docs/deployment.md`](deployment.md) for the full update flow.

### Waking up stale (day rollover)

Most of the dashboard is anchored on the local date at render time — the NHL
slate, the calendar, the countdowns, the clock. A browser tab left open in the
background has its timers throttled (and frozen outright once the browser
discards the tab), so without this it would come back showing yesterday's
dashboard.

- On the 60 s tick and on every resume signal (`visibilitychange` back to
  visible, window `focus`, `pageshow` from the back/forward cache) the frontend
  compares the current local date against the date the page was rendered for.
- Different day → full `location.reload()`, which rebuilds every date-anchored
  view and picks up any deploy that landed while the tab slept.
- Same day but away longer than 5 minutes → re-fetch every panel (NHL, weather,
  RSS, calendar, countdown, clock) and re-check `/api/version` instead of
  waiting out the normal refresh intervals.
- On the kiosk the tab is never hidden, so the 60 s tick is what carries it
  across midnight.

### Debug overlay

A small dot in the bottom corner (also bound to the **`d`** or **`?`**
keyboard shortcut) opens a debug side-sheet showing:

- Git SHA — short + full, both linking to the matching commit on GitHub.
- Latest commit — relative time + subject.
- Server uptime (live-counting, ticks every second).
- **Host health** — refreshed every 5 s while the field list is open, so a
  struggling Pi is visible without ssh'ing in to run `top`:
  - **Load average** — 1 / 5 / 15-minute, with the core count. Amber from
    1.0 (a whole core busy, e.g. Chromium's compositor pinned), red once
    it reaches the core count.
  - **Memory** — available RAM (top's "avail Mem") out of total, plus swap
    in use. Amber under 20% available, red under 10%.
  - **CPU temp** — SoC temperature. Amber from 60 °C (the Pi 3B+'s soft
    throttle), red from 80 °C.

  Memory and temperature come from Linux `/proc` and `/sys` (`src/sysinfo.py`),
  so a Mac dev machine shows them as "(unavailable)".
- Viewport dimensions.
- **User agent** — structured fields from `navigator.userAgentData`
  (brands, platform, mobile/desktop) when available, plus the raw UA
  string as a clickable link to `whatismybrowser.com` for parsing.
- **Python version** — clickable link to
  `docs.python.org/release/<version>/`.
- Platform string.
- RSS feed count, calendar URL count.
- **Local config** — `OK`, or a red "ignored, malformed" line with the JSON
  error when `config.local.json` can't be parsed (see below).
- **Background** — resolved background image path, `(not set)`, or a red
  "not found" line when `background.image` is set but doesn't resolve.
- **Cache table** — every entry currently held in `fetch_cached` with
  remaining TTL. RSS feeds show `N articles · M shown` instead: how many
  articles the feed has and how many the RSS panel displays. A feed showing
  none is amber, with the reason when known (`hidden, newest is 43d old`
  or `crowded out, newest is 17d old`),
  and a feed whose fetch failed is listed in red even though it isn't cached.
  A URL in failure backoff (calendar URLs excepted) gets a red
  `failing: <error> · retry in Ns` line under it, whether or not a stale body
  is still being served.
- **Display** — the effective visual-effects settings (e.g. `lite preset ·
  fade length 150 ms`) and a **settings ›** view to change them for this
  browser; see [Visual effects](#visual-effects) below.
- **Service log / Update log** — tail of `journalctl -u dashboard.service`
  and `update.log` respectively (Pi-only; no-op locally).
- **Force update** button — kicks `update-dashboard.sh --force` on the Pi
  with a 3 s cancellable countdown banner; fast-polls `/api/version` post-
  fire so reload happens within ~1 s of the new SHA being live.

Escape closes the overlay (or returns to the field list from a log view).

### Visual effects

Some effects are cheap on a desktop GPU but expensive on the Pi, which draws
every frame in software. Each browser picks its own effect settings, so the
kiosk can run lean while a laptop or phone viewing the same server gets every
effect.

- **Presets:** `full` (default) and `lite`. The Pi's kiosk loads
  `http://localhost:8080/?fx=lite`.
- **Effects:**

  | Effect | URL param | full | lite | Notes |
  | --- | --- | --- | --- | --- |
  | Fade length | `fade` | 400 ms | 150 ms | Cross-fade between views, `0` = instant; the news fade is half this. Measured on the Pi: 150 ms costs a few points of a core over none, 400 ms roughly 18. |
  | View transition | `transition` | `rise` | `fade` | How views swap: `fade`, `rise` (fade + lift), `zoom`, or `blur`. Uses the fade length. |
  | Live glass | `liveGlass` | off | off | Panels blur the wallpaper live (`backdrop-filter`) instead of the pre-blurred copy. Off in both presets: alone it's cheap, but with any continuous animation (progress bar, live pulse, weather scenes, clock seconds) every panel is re-blurred each frame — measured at roughly 15–20 points of GPU-process CPU in Firefox on a Retina Mac, and very expensive on the Pi. Turn it on per browser (`?liveGlass=1` or the Display view) if you want it. |
  | Weather scenes | `weather` | on | off | Animated layer in the weather backdrop keyed to conditions: sun rays, drifting clouds, rain, storm rain with lightning, snow, fog bands, twinkling stars at night. Paused while the weather view is hidden. |
  | Staggered entrances | `stagger` | on | off | Game cards, forecast days, calendar events and headlines slide in one after another when a view appears. |
  | Goal celebrations | `goals` | on | off | When a live game's score goes up, its card glows gold, the scoring side's score bumps and a GOAL! badge pops. |
  | Rolling clock | `clockRoll` | on | off | Clock digits roll into place when they change. |
  | Clock seconds | `clockSeconds` | `full` | `off` | Seconds under the clock's AM/PM: `off`, `simple` (no animation), or `full` (they roll in). With `off` the clock ticks once a minute. |
  | Rotation progress | `progress` | on | off | A thin bar under the rotation dots fills over the view's display time, so the next change is visible coming; restarts when you click the dots or arrows. The selected dot stays solid. |
  | New-story highlights | `newStories` | on | off | Headlines this browser hasn't shown before flare their accent stripe and get a light sweep, and the news icon glows. Seen stories are remembered in `localStorage` (`dashboard.seenStories`, last 600); the first run only records them. |
  | Time-of-day tint | `timeOfDay` | on | off | A colour wash over the wallpaper that drifts through the day (deep-blue night, warm dawn, cool morning, neutral midday, golden afternoon, orange sunset, purple dusk), recomputed every 5 minutes. |
  | Glass polish | `glassPolish` | on | off | Static: a lit top edge, a soft top-down gradient and a faint cool glow on each panel. |
  | Final-score settle | `finals` | on | off | When a game goes from live to final, its card glows green, the winner's row brightens and the FINAL pill settles in. Never fires for games already final on page load. |
  | Live pulse | `livePulse` | on | off | The red dot on LIVE pills pulses, as does the live game's pill in the game-details series row. Off in lite because a continuous animation keeps the Pi redrawing for the whole game. |

  Toggles take `1`/`0`, `on`/`off` or `true`/`false` in the URL (e.g.
  `?weather=0`). Continuous effects (weather scenes, goal glow) also
  stop for viewers whose OS asks for reduced motion.

- **Where a setting comes from** — the first of these that sets it wins:
  1. the URL (`?fx=lite`, `?fade=150`),
  2. saved in this browser, from the debug panel's Display view
     (`localStorage`, key `dashboard.fx`),
  3. the server config (`effects.preset`, `effects.<effect>` such as
     `effects.weather: false`, and `rotation.fade` for the fade length),
  4. the active preset's value.

  The preset itself resolves the same way (URL `fx` → saved → config →
  `full`). So an explicit setting always beats a preset: `?fx=full` on a
  server whose config sets `rotation.fade: 0` still gets instant swaps.
- **Display view** (debug panel → Display → settings ›): shows each
  setting's current value and where it came from, saves new values to this
  browser, and **Clear saved** removes them. A value set by the URL can't be
  overridden there; the view says so.
- Adding an effect: an entry in `FX_SETTINGS` and a value in each of
  `FX_PRESETS` in `js/effects.js`. The Display view and URL parameter come with it.
Arrow keys scroll the sheet body when open.

### Cache headers

- All static assets (and the background image) are served with
  `Cache-Control: no-cache` and an `ETag` built from the file's mtime and
  size. The browser revalidates on every load and gets a `304 Not Modified`
  when nothing changed, so editing a file under `src/public/` and reloading
  is still enough — no bundler, no service worker.
- `config.json` is re-read on every request inside `load_config()` (with
  recursive merge from `config.local.json` if present), so config changes
  also take effect on reload without restarting Python.

---

## Configuration cheatsheet

All knobs live in [`src/config.json`](../src/config.json) (defaults, checked
in) merged with `src/config.local.json` (gitignored personal overrides; see
[`src/config.local.example.json`](../src/config.local.example.json)).
A malformed `config.local.json` (a stray comma, say) doesn't take the
dashboard down: it's ignored, the panels run on `config.json` alone, the
debug panel shows the parse error, and countdown edits are refused until the
file is fixed so they can't overwrite it.

| Key | Effect |
| --- | --- |
| `weather.latitude` / `weather.longitude` | Open-Meteo coordinates and Windy.com link target. |
| `weather.label` | Display string next to the weather panel header. |
| `nhl.favorites` | Array of team abbreviations; star + sort-to-top. |
| `nhl.primaryTeam` | One team abbreviation; its next game or live score shows in the NHL panel header. Blank/unset = no chip. |
| `nhl.seasonStart` | Fallback ISO date of the next season's first game, used only when the NHL schedule doesn't supply `regularSeasonStartDate`; drives the deep-off-season "days until the NHL season" countdown. Unset/past = view hidden. |
| `countdowns` | Array of `{date, title, icon?}` for the countdown view; optional `icon` sets a per-event emoji (defaults to ⏳). Defined in `config.local.json` and managed via the debug panel UI. |
| `calendar.urls` | Array of public `.ics` URLs (typically only in `config.local.json`). |
| `rss` | Array of `{name, url}`; all rotate. |
| `rotation.rssSeconds` | RSS feed cadence (seconds). |
| `rotation.weatherPanelSeconds` | Weather panel view cadence (seconds). |
| `rotation.nhlPanelSeconds` | NHL panel view cadence (seconds). Falls back to `weatherPanelSeconds`. |
| `rotation.fade` | Cross-fade length between views in ms for **every** browser viewing this server (`true` = 400, `false`/`0` = instant). Unset = the preset's value. Per-browser overrides: see [Visual effects](#visual-effects). |
| `effects.preset` | Default visual-effects preset for this server: `full` (default) or `lite`. Per-browser overrides: see [Visual effects](#visual-effects). |
| `effects.<effect>` | Server-wide default for one effect, e.g. `effects.weather: false` or `effects.transition: "zoom"` (names as in the [Visual effects](#visual-effects) table). |
| `background.image` | Path to an image file on the dashboard host (absolute, `~`-relative, or relative to `src/`). Blank/missing/unresolvable = flat dark background. |
| `background.dim` | Darkness of the scrim over the background image, 0–0.95 (default 0.45). |
| `background.blur` | Frosted-glass blur behind the panels, 0–60 px (default 18). `0` = translucent panels, no blur. |

---

## Adding new features

When you ship a new user-facing feature, please add a bullet (or section) to
this file so the inventory stays current. The reminder also lives in
[`CLAUDE.md`](../CLAUDE.md).
