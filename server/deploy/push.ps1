# Deploy from a Windows PC to a remote Linux server over ssh/scp (no sudo needed on the server).
# Copies the compose stack, the Mosquitto files, the server package and the page files into ~/$Dir,
# creates the server's MQTT password there on the first run, and checks the compose file.
#
#   .\server\deploy\push.ps1 [-Server you@192.168.1.10] [-Dir dogtrack]
#
# Defaults come from DEPLOY_SSH / DEPLOY_DIR in server\deploy\.env (see .env.example), which is also copied
# to the server for docker compose. Then, on the server:
#   docker compose -f ~/dogtrack/docker-compose.yml up -d --build      (with sudo if you're not in the docker group)
param([string]$Server = "", [string]$Dir = "")

$ErrorActionPreference = "Stop"
$deploy = $PSScriptRoot
$root = Split-Path -Parent $deploy                 # ...\server
$cockpit = Join-Path (Split-Path -Parent $root) "cockpit"
$envFile = Join-Path $deploy ".env"

$cfg = @{}
if (Test-Path $envFile) {
    foreach ($line in Get-Content $envFile) {
        if ($line -match '^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$') { $cfg[$Matches[1]] = $Matches[2] }
    }
}
if (-not $Server) { $Server = $cfg["DEPLOY_SSH"] }
if (-not $Dir) { $Dir = if ($cfg["DEPLOY_DIR"]) { $cfg["DEPLOY_DIR"] } else { "dogtrack" } }
if (-not $Server) { throw "Give -Server user@host, or set DEPLOY_SSH in $envFile" }
if (-not (Test-Path $envFile)) { throw "Create $envFile first (copy .env.example)" }
if ($cfg["DOGTRACK_APP_DIR"] -ne "./app" -or $cfg["DOGTRACK_WEB_SRC"] -ne "./app/web") {
    throw "For push.ps1, set DOGTRACK_APP_DIR=./app and DOGTRACK_WEB_SRC=./app/web in $envFile"
}

ssh -o BatchMode=yes $Server "mkdir -p $Dir/mosquitto $Dir/app && rm -rf $Dir/app/dogtrack $Dir/app/web && mkdir -p $Dir/app/web/dogtrack $Dir/app/web/public"
# The server's MQTT password is made once, on the server, and never copied anywhere else. The directory is
# private to the deploying account; the file is world-readable so the containers (other uids) can read it.
ssh -o BatchMode=yes $Server "mkdir -p $Dir/secrets && chmod 700 $Dir/secrets && f=$Dir/secrets/mqtt_server_password && if [ ! -s `$f ]; then head -c 33 /dev/urandom | base64 | tr -d '/+=' > `$f && echo 'created secrets/mqtt_server_password'; fi && chmod 644 `$f"
scp -o BatchMode=yes -q "$deploy\docker-compose.yml" "$envFile" "${Server}:$Dir/"
scp -o BatchMode=yes -q "$deploy\mosquitto\mosquitto.conf" "$deploy\mosquitto\init.sh" "${Server}:$Dir/mosquitto/"
scp -o BatchMode=yes -q "$root\Dockerfile" "$root\pyproject.toml" "$root\README.md" "$root\.dockerignore" "${Server}:$Dir/app/"
scp -o BatchMode=yes -q -r "$root\dogtrack" "${Server}:$Dir/app/"
scp -o BatchMode=yes -q (Get-ChildItem -File "$cockpit\dogtrack").FullName "${Server}:$Dir/app/web/dogtrack/"
scp -o BatchMode=yes -q (Get-ChildItem -File "$cockpit\public").FullName "${Server}:$Dir/app/web/public/"
ssh -o BatchMode=yes $Server "find $Dir/app -name __pycache__ -prune -exec rm -rf {} + ; chmod -R u=rwX,go=rX $Dir/app $Dir/mosquitto $Dir/docker-compose.yml ; chmod 600 $Dir/.env ; docker compose -f $Dir/docker-compose.yml config --quiet && echo 'compose file OK'"
