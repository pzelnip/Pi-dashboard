# Pi setup and troubleshooting

For the Raspberry Pi itself rather than the dashboard: what to do when it drops
off the network, and how to set up a freshly flashed SD card. The dashboard
service, cron jobs and updates are in
[docs/deployment.md](../docs/deployment.md).

- [If the Pi drops off the network](#if-the-pi-drops-off-the-network)
- [Setting up a fresh Pi](#setting-up-a-fresh-pi)
- [Past incidents](#past-incidents)

## If the Pi drops off the network

Typical signs: every panel is empty, healthchecks.io pings fail, and ssh says
`Host is down`, but the kiosk is on screen and the mouse still moves. The Pi is
running; it just has no network.

### 1. Get it back

1. **Check that the router is up** and other devices are online. If they
   aren't, fix that first; the Pi should reconnect by itself.
2. **Power cycle it.** Unplug it, ideally while the green activity LED isn't
   flickering, wait 10 seconds and plug it back in. Give it 2-3 minutes, then
   try ssh. There is a small risk of corrupting the SD card, so if a keyboard
   is within reach, press `Ctrl+Alt+F2`, log in and run `sudo reboot` instead.

Still offline? Plug in an Ethernet cable and look up the Pi's new address in
the router's app. If that works, the problem is the Wi-Fi.

### 2. Find out what happened

`-b -1` means "the previous boot". If the Pi has rebooted more than once since
the outage, find the right one with `journalctl --list-boots`. This relies on
the journal being saved to disk; see [Logs and Wi-Fi](#logs-and-wi-fi).

```bash
# Wi-Fi connection history just before the reboot
journalctl -b -1 -u NetworkManager -u wpa_supplicant --no-pager | tail -100

# Wi-Fi driver, power supply and SD card errors
journalctl -b -1 -k --no-pager | grep -iE 'brcmf|wlan0|voltage|mmc0|I/O error'

# When it started: the cron jobs log to files, which survive regardless
tail -50 ~/temp/sandbox/Pi-dashboard/update.log
```

| You see                                         | Likely cause                                        |
| ----------------------------------------------- | --------------------------------------------------- |
| `brcmfmac` errors or timeouts                   | The Pi's Wi-Fi chip or driver hung                  |
| `wlan0` disconnects, then failed reconnects     | Router restart or update; check the router's app    |
| `Undervoltage` / `Under-voltage`                | Weak power supply or cable                          |
| `mmc0` or `I/O error`                           | Failing SD card; back it up and replace it          |
| `Could not resolve host` in `update.log`        | No network; the first one shows when it started     |

## Setting up a fresh Pi

Needed again only after re-flashing the SD card. Clone the repo into
`~/temp/sandbox` and follow [docs/deployment.md](../docs/deployment.md) to get
the server running, then do the two steps below.

### Kiosk autostart

Creates the launcher, which waits for the server and then opens Chromium, and
runs it at login. The nightly `restart-kiosk.sh` uses the same launcher.

```bash
cat > ~/temp/sandbox/runKiosk.sh <<'END'
#!/bin/sh

until curl -sf http://localhost:8080/api/version >/dev/null; do
  sleep 1
done

exec chromium --kiosk --password-store=basic 'http://localhost:8080/?fx=lite'
END
chmod +x ~/temp/sandbox/runKiosk.sh

mkdir -p ~/.config/autostart
cat > ~/.config/autostart/dashboard-kiosk.desktop <<'END'
[Desktop Entry]
Type=Application
Name=Dashboard Kiosk
Exec=/home/pi/temp/sandbox/runKiosk.sh
X-GNOME-Autostart-enabled=true
END
```

`?fx=lite` picks the cheaper visual effects for the kiosk only, because the Pi
draws every frame in software. See "Visual effects" in
[docs/Overview.md](../docs/Overview.md).

### Logs and Wi-Fi

```bash
# Keep the system journal across reboots, capped at 100 MB. Raspberry Pi OS
# keeps it in RAM by default, so a power cycle erases the evidence.
sudo mkdir -p /etc/systemd/journald.conf.d
printf '[Journal]\nStorage=persistent\nSystemMaxUse=100M\n' | sudo tee /etc/systemd/journald.conf.d/99-persistent.conf

# Turn off Wi-Fi power saving, a known cause of dropouts on Pis.
printf '[connection]\nwifi.powersave=2\n' | sudo tee /etc/NetworkManager/conf.d/99-wifi-powersave-off.conf

sudo reboot
```

Check after the reboot:

```bash
/usr/sbin/iw dev wlan0 get power_save   # "Power save: off"
ls /var/log/journal                     # contains a directory
```

## Past incidents

**2026-12-29: offline from about 1:15 AM until a power cycle at 9:58 AM.** The
Pi kept running, but every network job from 1:17 AM failed with `Could not
resolve host`. Cause unknown, because the journal was in RAM and the power cycle
erased it. Wi-Fi power saving was on. Afterwards: persistent journal and
power saving off.
