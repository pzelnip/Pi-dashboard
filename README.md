# Pi Dashboard

A zero-dependency dashboard for a Raspberry Pi + LCD, showing NHL scores, weather,
and rotating RSS feeds.

See [docs/Overview.md](docs/Overview.md) for the full feature list.

## Running

All Python source and the static frontend live under [`src/`](src/). Run the
server from the repo root:

```shell
python3 src/server.py
```

Then open <http://localhost:8080>. Port can be overridden with `DASHBOARD_PORT=9000`.

Screenshot:

![screenshot](docs/screenshots/screenshot.png)

Picture of it displayed via my Pi on a [small 10" screen](https://www.amazon.ca/dp/B0CR43GHWT?ref_=ppx_hzsearch_conn_dt_b_fed_asin_title_3):

![picture](docs/screenshots/onPi.jpg)

Screenshot of mobile view:

![screenshot](docs/screenshots/mobile.png)

## Configuration

Edit [src/config.json](src/config.json):

- `weather.latitude` / `weather.longitude` — used by Open-Meteo.
- `weather.label` — display label (e.g. city name).
- `nhl.favorites` — array of team abbreviations (e.g. `["OTT"]`). Favorited teams
  sort to the top of their status group and get a ★ next to the team name. Empty
  array shows all games with no preference.
- `nhl.primaryTeam` — the one team (e.g. `"EDM"`) whose next game or live score is
  shown in the NHL panel header. Leave it blank to turn that off.
- `rss` — array of `{name, url}`. All entries rotate.
- `rotation.rssSeconds` — how often the RSS panel switches to the next feed.
- `background.image` — path to an image **on the machine running the dashboard**
  (e.g. `/home/pi/wallpaper.jpg`); absolute, `~`-relative, or relative to `src/`.
  Set it and the layout gets that wallpaper with frosted-glass panels floating on
  top. Leave it blank for the flat dark background. `background.dim` (0–0.95)
  darkens the image behind the panels; `background.blur` (0–60 px, `0` to
  disable) controls the frosting.

## Endpoints

A full OpenAPI 3.0 spec for every `/api/*` endpoint lives at
[`docs/openapi.yaml`](docs/openapi.yaml).

## Kiosk mode on the Pi

Add to `~/.config/autostart/dashboard.desktop`:

```ini
[Desktop Entry]
Type=Application
Name=Dashboard
Exec=chromium-browser --kiosk --noerrdialogs --disable-infobars http://localhost:8080
```

And run `src/server.py` as a systemd user service so it starts on boot. See
[docs/deployment.md](docs/deployment.md) for the full Pi setup.

## Tests

Pure-Python unit tests for the parsers, cache layer, and config merge. Stdlib
only — no pytest, no fixtures runner.

```shell
cd src && python3 -m unittest discover -v
```

Fixtures (small captured upstream payloads) live in `src/tests/fixtures/`.
There are no JS tests; the frontend is exercised manually via the browser per
CLAUDE.md.

## Dependencies

None beyond the Python 3 standard library. The Python version (3.15.3) is
pinned in `.tool-versions` and installed with [mise](https://mise.jdx.dev/)
(asdf reads the same file); CI and the Pi run that version. uv runs everything
on it but never installs Python itself. Run `mise install` once in the repo,
then `uv run python src/server.py`. See
[docs/deployment.md](docs/deployment.md#python-version).

The UI font, [Inter](https://rsms.me/inter/) 4.1, is bundled in
`src/public/fonts/` under the SIL Open Font License (`Inter-OFL.txt`), so the
dashboard renders the same on a Mac and on the Pi without installing anything.
