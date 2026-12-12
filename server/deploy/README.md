# Deploying the server

The server runs as a small Docker Compose stack on any always-on Linux machine on the same LAN as the gateways
(a home server, NAS or Raspberry Pi 4/5):

| Service | What it is | Ports |
|---|---|---|
| `mosquitto` | MQTT broker the gateways publish to. No anonymous access: each gateway gets its own account when it is adopted, limited to its own topics (dynamic-security plugin). | 1883 (LAN) |
| `dogtrack` | The server: ingest, positions, presence and alerts, the full API, and the read-only page. | 8080 on 127.0.0.1 only, 8090 (LAN) |

The full API on port 8080 has no login of its own, so it is published on the host's loopback only. The editable page
is meant to run inside [Cockpit](https://cockpit-project.org/) on the same host, which reaches the API through its
bridge, behind the Cockpit login (see [cockpit/README.md](../../cockpit/README.md)). Port 8090 serves the same page
read-only, plus only the GET endpoints it needs, for anyone on the LAN. **Don't forward 8090 (or 8080) to the
internet:** it shows where the dogs are.

## From a clone of the repository (on the server itself)

```sh
git clone https://github.com/cdrose/dog-track.git && cd dog-track
cp server/deploy/.env.example server/deploy/.env            # then edit: NODE_MQTT_URI, NODE_SUBNET, TZ
mkdir -p server/deploy/secrets && chmod 700 server/deploy/secrets
head -c 33 /dev/urandom | base64 | tr -d '/+=' > server/deploy/secrets/mqtt_server_password
chmod 644 server/deploy/secrets/mqtt_server_password        # readable by the containers' users
docker compose -f server/deploy/docker-compose.yml up -d --build
docker compose -f server/deploy/docker-compose.yml logs -f dogtrack
```

On the first start, `mosquitto/init.sh` creates the broker's dynamic-security config with the server's account
(`dogtrack`) as its admin, from that password. After that the server manages the gateways' accounts itself.

Settings in `.env`:

| Variable | Meaning |
|---|---|
| `NODE_MQTT_URI` | What adopted gateways are told to connect to: this host's LAN address, e.g. `mqtt://192.168.1.10:1883` (they can't use Docker service names). |
| `NODE_SUBNET` | Where **Find gateways** on the page looks for new nodes, e.g. `192.168.1.0/24`. |
| `TZ` | Time zone for the logs. |

Every other server setting (`DOGTRACK_*`) is described in [server/README.md](../README.md) and can be added to the
`environment:` block of `docker-compose.yml`.

## From a Windows PC to a remote server

`push.ps1` copies only what the stack needs (compose file, `.env`, Mosquitto files, server package, page files) to
`~/dogtrack` on the server over ssh, and creates the MQTT password there on the first run, so the password never
leaves the server. It needs ssh key login to the server.

1. Copy `.env.example` to `.env` and fill it in, including `DEPLOY_SSH=you@your-server`, `DOGTRACK_APP_DIR=./app` and
   `DOGTRACK_WEB_SRC=./app/web`.
2. Run `.\server\deploy\push.ps1`.
3. On the server: `docker compose -f ~/dogtrack/docker-compose.yml up -d --build` (with `sudo` if your account isn't in
   the `docker` group).

## Updating

Pull (or push) the new code and run the same `up -d --build`. The database lives in the `dogtrack-data` volume and
the broker's accounts in `mosquitto-data`, so both survive rebuilds. Schema changes are applied automatically at
start-up.

## Backups

Everything worth keeping is in the two volumes. For a consistent copy of the database while it runs:

```sh
docker exec dogtrack-app python -c "import sqlite3; s=sqlite3.connect('/data/dogtrack.db'); s.backup(sqlite3.connect('/data/backup.db'))"
docker cp dogtrack-app:/data/backup.db ./dogtrack-backup.db
```
