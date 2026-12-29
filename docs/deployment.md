# Raspberry Pi Dashboard Deployment

## Overview

The Pi runs a Python HTTP server ([src/server.py](../src/server.py)) on port
8080, displayed via Chromium in kiosk mode. All Pi-runtime code (server,
parsers, config, static frontend) lives under [`src/`](../src/); deployment
tooling (`update-dashboard.sh`) stays at the repo root, and docs (this file
included) live in [`docs/`](.).

- **URL:** <http://localhost:8080>
- **Kiosk command:** `chromium --kiosk 'http://localhost:8080/?fx=lite'`
  (`?fx=lite` picks the cheaper visual-effects preset for the kiosk only, to
  save CPU; see [pi/README.md](../pi/README.md#kiosk-autostart))

### Update flow

1. Push to GitHub.
2. Trigger the update from the dashboard's "Force update" button (the usual
   path), or wait for the cron job on the Pi, which polls `origin/main` every
   30 minutes as a fallback in case the manual update is forgotten.
3. If the remote is ahead, the Pi pulls and restarts the systemd service.

---

## Paths

**Repo directory:** `/home/pi/temp/sandbox/Pi-dashboard`

| File                  | Purpose                                                  |
| --------------------- | -------------------------------------------------------- |
| `src/server.py`       | HTTP server serving the dashboard                        |
| `src/public/`         | Static frontend (HTML/CSS/JS) served by the kiosk        |
| `src/config.json`     | Dashboard config (rotation, weather, NHL, RSS, calendar) |
| `update-dashboard.sh` | Poll + pull + restart script (run by cron)               |
| `restart-kiosk.sh`    | Nightly service + Chromium restart (run by cron)         |
| `update.log`          | Output of the cron-driven update script                  |
| `pi/`                 | Setting up and troubleshooting the Pi itself             |

---

## Systemd Service

**File:** `/etc/systemd/system/dashboard.service`

```ini
[Unit]
Description=Pi Dashboard server
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=pi
WorkingDirectory=/home/pi/temp/sandbox/Pi-dashboard
ExecStart=/usr/bin/mise exec -- /home/pi/.local/bin/uv run src/server.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

`mise exec` puts the Python pinned in [`.tool-versions`](../.tool-versions) on
`PATH` (a service doesn't get mise's shell activation), and `uv run` runs the
server on it. The Python version lives in the repo, not in this unit file. See
[Python version](#python-version) below.

### Common commands

```bash
systemctl status dashboard.service
sudo systemctl restart dashboard.service
journalctl -u dashboard.service -f
```

If the service keeps restarting, `journalctl -u dashboard.service -n 50` shows
why. `status=203/EXEC` means a path in `ExecStart` doesn't exist (check
`command -v mise` and `ls /home/pi/.local/bin/uv`). `No interpreter found for
Python` means mise hasn't installed the pinned Python yet: run `mise install`
in the repo as `pi`.

---

## Python version

The service runs on a [mise](https://mise.jdx.dev/)-installed Python rather
than the OS's `/usr/bin/python3`, which lags upstream patch releases. mise
installs Python and uv does everything else (the venv, running the server):

- [`.tool-versions`](../.tool-versions) pins the exact version (currently
  `python 3.15.3`). It's the asdf format, so asdf users get the same Python.
- [`pyproject.toml`](../pyproject.toml) sets `requires-python = "==3.15.*"` as
  a guard, plus `python-preference = "only-system"` and
  `python-downloads = "never"`, so uv uses mise's Python on `PATH` and never
  installs one of its own. If mise's Python is missing, `uv run` fails rather
  than falling back to something else.

On first start uv creates `.venv/` in the repo (gitignored). The project has no
dependencies; the venv only fixes the interpreter.

The Pi needs both tools:

- **mise** at `/usr/bin/mise`, installed with apt from mise's own package
  repository. Add the repository first, following the apt steps in
  [mise's install docs](https://mise.jdx.dev/installing-mise.html#apt).
  If mise is installed somewhere else (the `curl https://mise.run | sh`
  installer uses `/home/pi/.local/bin/mise`), put that path in `ExecStart`.
  `update-dashboard.sh` finds mise on `PATH` and falls back to
  `/home/pi/.local/bin/mise`, so it works with either.
- **uv** at `/home/pi/.local/bin/uv`, version 0.8 or newer, installed for the
  `pi` user.

Run `mise install` as `pi`, without `sudo`. mise keeps the Python versions in
`pi`'s home folder (`~/.local/share/mise`), and the service runs as `pi`, so
it only finds them there.

`update-dashboard.sh` runs `mise install` before each restart and deletes
`.venv/` when its Python no longer matches `.tool-versions` (uv rebuilds it on
the next start), so Python upgrades deploy like any other change.

**Upgrades** (patch, e.g. 3.15.3 → 3.15.4, or minor, e.g. 3.15 → 3.16): edit
`.tool-versions` (for a minor bump, also `requires-python` in `pyproject.toml`,
then `uv lock`) and push. Downloading the new Python makes that one update
take noticeably longer.

**Migrating from a uv-managed Python** (one time, on the Pi):

```bash
# 1. Install mise (add its apt repo first; see above)
sudo apt install mise

# 2. Get the new code and install the pinned Python (as pi, not sudo)
cd /home/pi/temp/sandbox/Pi-dashboard
git pull
mise install
rm -rf .venv          # was built on uv's Python; uv rebuilds it on mise's

# 3. Run the service through mise
sudo sed -i 's|^ExecStart=/home/pi/.local/bin/uv run|ExecStart=/usr/bin/mise exec -- /home/pi/.local/bin/uv run|' \
  /etc/systemd/system/dashboard.service
grep ExecStart /etc/systemd/system/dashboard.service   # should show "mise exec"
sudo systemctl daemon-reload
sudo systemctl restart dashboard.service
systemctl status dashboard.service --no-pager          # should be "active (running)"
```

The old uv-managed Pythons can be removed with `uv python uninstall --all` if
no other project of the `pi` user needs them.

---

## Update Script

**File:** [`update-dashboard.sh`](../update-dashboard.sh)

Fetches `origin/main` and, if it's ahead (or with `--force`, which the
dashboard's "Force update" button passes), fast-forwards, runs `mise install`
for the Python in `.tool-versions`, deletes `.venv/` if it was built on a
different Python version, and restarts the service. It then waits up to ten
seconds for `/api/version` to answer, on `$DASHBOARD_PORT` (default 8080).

The script acts on the clone it lives in, so the repo path isn't hard-coded;
set `REPO_DIR` to point it elsewhere. It takes an `flock` on `.update.lock`
in the repo (so it needs `flock`, from util-linux, which Raspberry Pi OS
ships), and a run that starts while another is in progress — cron firing
during a "Force update", or two clicks — logs "update already running,
skipping" and exits 0. The button still reports the update as started; the
run already in progress does the restart and the page reloads as usual.

---

## Cron Job

Edit with `crontab -e`:

```cron
*/30 * * * * /home/pi/temp/sandbox/Pi-dashboard/update-dashboard.sh >> /home/pi/temp/sandbox/Pi-dashboard/update.log 2>&1
0 3 * * * /home/pi/temp/sandbox/Pi-dashboard/restart-kiosk.sh >> /home/pi/temp/sandbox/Pi-dashboard/update.log 2>&1
```

### Nightly kiosk restart

The second line runs [`restart-kiosk.sh`](../restart-kiosk.sh) at 3 AM: it
restarts `dashboard.service`, shuts Chromium down cleanly (SIGTERM, so no
"didn't shut down correctly" bubble), and relaunches it through
`~/temp/sandbox/runKiosk.sh`, the same launcher the desktop autostart uses.
Without it Chromium runs for weeks between reboots and its renderer slowly
accumulates memory and CPU work on the Pi.

cron runs outside the desktop session, so the script finds the kiosk's Wayland
socket under `/run/user/<uid>` and sets `XDG_SESSION_TYPE=wayland` itself —
without that the Chromium wrapper falls back to X11 and exits. It reports
success only once a page renderer is up and still running ten seconds later.
Its output goes to `update.log`, so it shows in the debug panel's
"Update log" view. Run it by hand to test (the screen blinks while Chromium
restarts):

```bash
/home/pi/temp/sandbox/Pi-dashboard/restart-kiosk.sh
```

Override the launcher path with `KIOSK_LAUNCHER=/path/to/launcher` if it
lives elsewhere.

---

## Sudo Config

The `pi` user needs passwordless permission to restart the service, so the
cron-driven update script can call `sudo systemctl restart`.

Edit with `sudo visudo` and add:

```text
pi ALL=NOPASSWD: /bin/systemctl restart dashboard.service
```

---

## Troubleshooting

If the Pi itself is unreachable (ssh says `Host is down`, all panels empty), see
[pi/README.md](../pi/README.md).

**Tail the update script log** (shows cron runs, pulls, failures):

```bash
tail -f /home/pi/temp/sandbox/Pi-dashboard/update.log
```

**Check the service status:**

```bash
systemctl status dashboard.service
```

**Follow service logs live:**

```bash
journalctl -u dashboard.service -f
```

**Confirm the server is responding:**

```bash
curl http://localhost:8080
```

**Force an update run manually** (bypasses cron timing):

```bash
/home/pi/temp/sandbox/Pi-dashboard/update-dashboard.sh
```

---

## Migrating an existing Pi to the `src/` layout

The code now lives under `src/`. After pulling the move-to-`src/` change on an
existing Pi, the systemd service file points at the wrong path and must be
updated before the service can come back up:

1. Pull the change (cron will do this on its next tick, or run
   `update-dashboard.sh` manually):

   ```bash
   /home/pi/temp/sandbox/Pi-dashboard/update-dashboard.sh
   ```

   The first restart attempt against the new tree will fail because
   `ExecStart` still points at the old path.

2. Update `/etc/systemd/system/dashboard.service`. Change:

   ```ini
   ExecStart=/usr/bin/python3 /home/pi/temp/sandbox/Pi-dashboard/server.py
   ```

   to:

   ```ini
   ExecStart=/usr/bin/python3 /home/pi/temp/sandbox/Pi-dashboard/src/server.py
   ```

   `WorkingDirectory` stays the repo root (so `git rev-parse HEAD` and
   `update-dashboard.sh` keep working).

3. Reload systemd and restart:

   ```bash
   sudo systemctl daemon-reload
   sudo systemctl restart dashboard.service
   systemctl status dashboard.service
   ```

4. If you have a `config.local.json`, move it from the repo root into `src/`:

   ```bash
   mv /home/pi/temp/sandbox/Pi-dashboard/config.local.json \
      /home/pi/temp/sandbox/Pi-dashboard/src/config.local.json
   ```

5. Cron entry, sudo config, kiosk autostart command, and `update-dashboard.sh`
   itself need no changes — `update.log` and `update-dashboard.sh` still live
   at the repo root.
