# Dog Tracking page for Cockpit

The web dashboard of Dog Tracking: a page in [Cockpit](https://cockpit-project.org/), the Linux server's web console. It shows where the dogs are in the yard, whether their collars are being heard, and the state of the Bluetooth gateways that listen for them, and it is where alerts to phones are set up.

It is plain HTML, CSS and JavaScript with no build step and no framework (Cockpit's content security policy allows only same-origin scripts and styles). The page reads and writes the dogtrack server's API on `127.0.0.1:8080` through Cockpit's bridge, so it is only reachable after logging in to Cockpit. It follows Cockpit's light/dark setting.

```
dogtrack/          the Cockpit package: manifest.json, index.html, dogtrack.js, dogtrack.css
public/cockpit.js  stand-in for Cockpit's cockpit.js, used by the read-only view and dev/serve.py
dev/serve.py       serves the page without Cockpit, for development
install.ps1        copies dogtrack/ to an account on the server over SSH
```

## What the page shows

**Overview** – one screen, in three columns on a wide display:

- **Yard map**: a picture of the yard seen from above (photo, satellite screenshot or plan) with the gateways and their state, each dog's latest position estimate, and a heatmap of where the chosen dog has spent its time (last 30 minutes up to 7 days). Positions are estimated from signal strength, so expect a few metres of error.
  - **Edit layout** uploads the yard picture, sets the yard's width in metres, names the gateways and places them on the map (choose *Place* and click the spot; drag a placed gateway, or focus it and use the arrow keys and Enter, to move it).
  - **Calibrate** is a calibration walk that makes positions more accurate: put the collar down at a spot, click that spot on the map, step away while it records for about 30 seconds, and repeat every 4–5 m across the yard. Parts of the map no spot covers yet are dimmed. Once there are enough spots, positions come from the calibration, and each spot shows how far off it would land if it were left out. Choose *Start over* after moving a gateway.
- **Collars**: each collar heard, with its dog's name (*Name this dog*), whether it is reporting, missing or on a walk, its battery level (*Check now* reads it), how many adverts were heard in the last minute and how strongly each gateway hears it. *Going for a walk* mutes a dog's alerts for up to two hours, or until it is heard back home. *Away* does the same with no time limit, for a dog that is away for days; if it hasn't left after 24 hours, its alerts come back on.
- **Gateways**: each gateway's state (online, asleep, silent, offline), firmware, battery and solar panel voltage, Wi-Fi signal and whether it is on the map.
- **Recent events**.

**Nodes** – the gateways in detail:

- **Add gateways**: *Find gateways* looks for gateways on the local network; *Adopt* gives one its own broker login and an access token. A gateway can't connect to the server before it is adopted. You can also type a gateway's address (for example `192.168.1.50`).
- A table of every gateway: state, access (*Access token* shows the token the gateway's own web page asks for; *Revoke* deletes its broker login; *Delete* then takes a gateway you no longer use off the list), power, firmware, config sync, a link to its own web page (firmware updates, Wi-Fi setup), uptime, Wi-Fi signal, free memory, adverts per second, devices heard and lost batches.
- **Power modes** of solar/battery gateways: *Full*, *Eco* (sleeps between check-ins to save the battery), *Night* (wakes every few minutes) and *Battery low* (wakes once an hour). The Power column says why a gateway isn't sleeping, and *Keep awake…* stops it sleeping for a while, for example before a firmware update; to a sleeping gateway the request goes out when it next wakes.

**Alerts** – notifications to phones through [ntfy](https://ntfy.sh/):

- Turn notifications on, choose the ntfy server (the free public `https://ntfy.sh`, or a self-hosted one) and a topic (*Make a new topic* makes a long random one: anyone who knows it can read the notifications), an optional access token for a reserved topic, and a link to open when a notification is tapped.
- The timings: how long a dog may go unheard before an alert, how often to remind and how many times, and how long a gateway may be offline.
- *Send a test*, step-by-step setup of an Android phone (install ntfy, subscribe to the topic, let it override Do Not Disturb), and the recent alerts.
- **Collar checks**: how often each collar's battery is read (a gateway connects to it for a few seconds; only while the dog is at home), the low-battery alert level, and the recent checks.

**Events** – the last 200 events (gateways going on- or offline, dogs missing and back, alerts sent or failed, and so on).

Dogs get their own colour on the map, the heatmap and the collar list; there are six colours, so a seventh dog shares the first one's.

## Installing into Cockpit

The page is a Cockpit package: a folder with `manifest.json`. Cockpit loads packages from `~/.local/share/cockpit/` for one user and from `/usr/share/cockpit/` for everyone.

**For one account** (no root needed), from a Windows PC with OpenSSH:

```powershell
.\cockpit\install.ps1 -Server user@192.168.1.10
```

or by hand on the server, from a checkout of this repository:

```bash
mkdir -p ~/.local/share/cockpit
cp -r cockpit/dogtrack ~/.local/share/cockpit/
```

Log out of Cockpit and back in (or reload it) and **Dog Tracking** appears in the menu, at `https://<server>:9090/dogtrack`. It shows only for the account it was installed for.

**For every account**:

```bash
sudo cp -r cockpit/dogtrack /usr/share/cockpit/
# or, after install.ps1:  sudo cp -r ~/.local/share/cockpit/dogtrack /usr/share/cockpit/
```

To update, copy the files again and reload the page. The dogtrack server must be running on the same machine with its API on `127.0.0.1:8080` (see `../server/README.md`).

## Read-only view on the LAN

The dogtrack server also serves this page to anyone on the local network, without a login, on its public port: `http://<server>:8090/` (`DOGTRACK_PUBLIC_PORT`; `0` turns it off). It serves the same files from its web directory (`DOGTRACK_WEB_DIR`; in a checkout this is `cockpit/`, and the Docker image copies `dogtrack/` and `public/` in), with `public/cockpit.js` standing in for Cockpit's. The stand-in switches the page to read-only mode: Overview, Nodes and Events without any controls that change something, and a link to the page in Cockpit. On that port the server passes on only the GET endpoints the page reads (see `../server/dogtrack/public.py`) and answers every write with 405. Don't forward that port to the internet.

After changing the page, update both copies: Cockpit's (above) and the server's web directory (rebuild the image if it runs in Docker).

## Developing without Cockpit

`dev/serve.py` serves the page with the stand-in `public/cockpit.js` (with read-only mode off) and forwards `/api/` to a dogtrack server. The easiest server to develop against is the one in demo mode, which simulates a yard with gateways and dogs and needs no hardware or MQTT broker:

```bash
# terminal 1, in server/: simulated gateways and dogs, with its own temporary database
python -m dogtrack --demo                 # API on 127.0.0.1:8080, read-only view on :8090

# terminal 2, in the repository root
python cockpit/dev/serve.py --api http://127.0.0.1:8080
# then open http://127.0.0.1:9091/dogtrack/index.html
```

To work against a real server instead, tunnel its API: `ssh -L 8081:127.0.0.1:8080 $USER@192.168.1.10`, then `--api http://127.0.0.1:8081`.

Options: `--port` (default 9091) and `--readonly`, which previews the read-only view: the stand-in stays read-only, and like the server's public port only the allowed GET endpoints are passed on (the list is read from `server/dogtrack/public.py`), other API paths get 404 and other methods 405.

The page sends `Content-Type: application/json` and `X-Requested-With: dogtrack` with every request that changes something. `dev/serve.py` serves the same content security policy shape as Cockpit's, so a page that works there works in Cockpit; check the browser console stays clean.
