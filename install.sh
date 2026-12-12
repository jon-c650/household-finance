#!/usr/bin/env bash
# Household Finance installer and updater.
#
# On the Linux server that will run the app (with Docker, or it offers to install it):
#   curl -fsSLO https://raw.githubusercontent.com/jon-c650/household-finance/main/install.sh
#   bash install.sh
#
# It asks for what only you know (the server's address, the name you'll open it at, your time zone,
# and the two logins), makes every other password and key itself, downloads the ready-made app,
# starts it and checks it's healthy. Run it again later to update: your settings and data are kept.
#
# Answers can also come from the environment, for scripts and tests (with --yes, nothing is asked):
#   HF_DIR  HF_IP  HF_HOST  HF_TZ  HF_PUBLIC_HOST  HF_PROXY_IP  HF_CRON=yes|no  HF_USERS=yes|no
#   HF_IMAGE (another image tag)  HF_SOURCE (a local copy of this repository)  HF_REF (branch or tag)
set -euo pipefail

REPO="jon-c650/household-finance"
REF="${HF_REF:-main}"
ASSUME_YES=0
[[ "${1:-}" == "--yes" || "${1:-}" == "-y" ]] && ASSUME_YES=1

bold=$'\e[1m'; dim=$'\e[2m'; green=$'\e[32m'; amber=$'\e[33m'; reset=$'\e[0m'
[[ -t 1 ]] || { bold=""; dim=""; green=""; amber=""; reset=""; }
say()  { printf '%s\n' "$*"; }
step() { printf '\n%s==> %s%s\n' "$bold" "$*" "$reset"; }
ok()   { printf '%s✓%s %s\n' "$green" "$reset" "$*"; }
warn() { printf '%s!%s %s\n' "$amber" "$reset" "$*" >&2; }
die()  { printf '%sStopped:%s %s\n' "$amber" "$reset" "$*" >&2; exit 1; }

# Questions are read from the terminal, so this also works when the script is piped into bash.
tty_ok() { [[ $ASSUME_YES == 0 ]] && { : </dev/tty; } 2>/dev/null; }
ask() {  # ask VAR "Question" "default"
  local __var=$1 question=$2 default=${3:-} answer
  if ! tty_ok; then printf -v "$__var" '%s' "$default"; return; fi
  if [[ -n $default ]]; then
    read -r -p "$question ${dim}[$default]${reset} " answer </dev/tty || true
  else
    read -r -p "$question " answer </dev/tty || true
  fi
  printf -v "$__var" '%s' "${answer:-$default}"
}
yes_no() {  # yes_no "Question" y|n  -> exit status
  local answer default=$2
  if ! tty_ok; then [[ $default == y ]]; return; fi
  read -r -p "$1 ${dim}[$([[ $default == y ]] && echo Y/n || echo y/N)]${reset} " answer </dev/tty || true
  answer=${answer:-$default}
  [[ ${answer,,} == y* ]]
}
ask_password() {  # ask_password VAR "Who"
  local __var=$1 first second
  while true; do
    read -r -s -p "  Password for $2 (at least 12 characters): " first </dev/tty; echo
    if (( ${#first} < 12 )); then say "  That's ${#first} characters. Use at least 12; a password manager can make one."; continue; fi
    read -r -s -p "  The same password again: " second </dev/tty; echo
    [[ $first == "$second" ]] && break
    say "  Those didn't match. Let's try again."
  done
  printf -v "$__var" '%s' "$first"
}

valid_private_ip() {
  [[ $1 =~ ^([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})$ ]] || return 1
  local a=${BASH_REMATCH[1]} b=${BASH_REMATCH[2]} c=${BASH_REMATCH[3]} d=${BASH_REMATCH[4]}
  (( a <= 255 && b <= 255 && c <= 255 && d <= 255 )) || return 1
  (( a == 10 )) || (( a == 172 && b >= 16 && b <= 31 )) || (( a == 192 && b == 168 ))
}
valid_host() { [[ $1 =~ ^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,62}$ ]]; }
random_hex() { head -c "$1" /dev/urandom | od -An -tx1 | tr -d ' \n'; }
random_key() { head -c 32 /dev/urandom | base64 | tr '+/' '-_' | tr -d '\n'; }  # 32 bytes, URL-safe base64

say "${bold}Household Finance${reset}"
say "A private money app for your household, on your own server."

# --- Docker -----------------------------------------------------------------------------------------
step "Checking Docker"
[[ $(uname -s) == Linux ]] || warn "This installer is made for a Linux server. It may not work here."
SUDO=""
[[ $(id -u) -ne 0 ]] && command -v sudo >/dev/null && SUDO="sudo"
if ! command -v docker >/dev/null; then
  say "Docker isn't installed. The app runs inside Docker."
  if yes_no "Install Docker now with Docker's official script (get.docker.com)?" n; then
    curl -fsSL https://get.docker.com | ${SUDO} sh
  else
    die "Install Docker Engine and its Compose plugin (https://docs.docker.com/engine/install/), then run this again."
  fi
fi
DOCKER="docker"
if ! docker info >/dev/null 2>&1; then
  if [[ -n $SUDO ]] && $SUDO docker info >/dev/null 2>&1; then
    DOCKER="sudo docker"
    say "${dim}Using sudo for Docker. (To skip that: sudo usermod -aG docker $USER, then sign in again.)${reset}"
  else
    die "Docker is installed but isn't running, or this account can't use it. Try: sudo systemctl start docker"
  fi
fi
$DOCKER compose version >/dev/null 2>&1 || die "Docker's Compose plugin is missing. Install docker-compose-plugin, then run this again."
ok "Docker $($DOCKER version --format '{{.Server.Version}}' 2>/dev/null) with Compose"

# --- Where it lives -----------------------------------------------------------------------------------
here=$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" 2>/dev/null && pwd || true)
SOURCE="${HF_SOURCE:-}"
if [[ -z $SOURCE && -f $here/compose.yaml && -f $here/Caddyfile ]]; then SOURCE=$here; fi  # run from a copy of the repo
default_dir="$HOME/household-finance"
[[ -d /opt/stacks ]] && default_dir="/opt/stacks/household-finance"  # Dockge's stacks folder
[[ -n $SOURCE && -f $SOURCE/.env ]] && default_dir=$SOURCE
DIR="${HF_DIR:-}"
if [[ -z $DIR ]]; then
  if [[ -f $default_dir/.env ]]; then DIR=$default_dir
  else
    step "Where to keep it"
    say "The app's settings and helper scripts go in one folder. (The data itself lives in Docker volumes.)"
    ask DIR "Folder:" "$default_dir"
  fi
fi
DIR=${DIR%/}
FS=""  # sudo for the folder when this account can't write there
if ! mkdir -p "$DIR" 2>/dev/null || [[ ! -w $DIR ]]; then
  [[ -n $SUDO ]] || die "Can't write to $DIR. Choose a folder in your home directory, or run as root."
  $SUDO mkdir -p "$DIR"; FS="$SUDO"
fi
cd "$DIR"
compose() { $DOCKER compose "$@"; }

# --- Files ----------------------------------------------------------------------------------------------
step "Getting the app's files"
FILES=(compose.yaml Caddyfile deploy/init-postgres.sh scripts/daily-sync.sh scripts/daily-backup.sh
       examples/statement.csv examples/amazon-orders.csv)
if [[ -n $SOURCE && $(cd "$SOURCE" && pwd) == "$DIR" ]]; then
  ok "Using the files already in $DIR"
else
  tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
  if [[ -n $SOURCE ]]; then
    from=$SOURCE
  else
    curl -fsSL "https://codeload.github.com/$REPO/tar.gz/$REF" | tar -xz -C "$tmp" --strip-components=1 \
      || die "Couldn't download the app from GitHub. Check this server can reach github.com."
    from=$tmp
  fi
  for f in "${FILES[@]}"; do
    $FS mkdir -p "$(dirname "$f")"
    $FS cp "$from/$f" "$f"
  done
  $FS chmod +x deploy/init-postgres.sh scripts/*.sh
  ok "Files are in $DIR"
fi

# --- Updating an existing install -------------------------------------------------------------------
if [[ -f .env ]] || $FS test -f .env; then
  step "Updating the existing install in $DIR"
  say "Your settings (.env) and data are kept."
  if [[ -n ${HF_IMAGE:-} ]] && ! $FS grep -q "^HOUSEHOLD_IMAGE=$HF_IMAGE\$" .env; then
    $FS sed -i '/^HOUSEHOLD_IMAGE=/d' .env; echo "HOUSEHOLD_IMAGE=$HF_IMAGE" | $FS tee -a .env >/dev/null
  fi
  if compose ps --status running --services 2>/dev/null | grep -qx web; then
    say "Making a backup first…"
    compose exec -T web flask --app household backup --kind before-deploy --keep-days 30 \
      || warn "No backup was made (set a backup password in Admin → Backups). Continuing."
  fi
  compose pull --quiet web
  compose up -d --wait
  ok "Updated and running."
  exit 0
fi

# --- Questions --------------------------------------------------------------------------------------
step "A few questions about this server"
if command -v ip >/dev/null; then
  mapfile -t ips < <(ip -4 -o addr show scope global 2>/dev/null | awk '{print $4}' | cut -d/ -f1)
else
  mapfile -t ips < <(hostname -I 2>/dev/null | tr ' ' '\n')
fi
guess=""
for candidate in "${ips[@]}"; do valid_private_ip "$candidate" && { guess=$candidate; break; }; done
IP="${HF_IP:-}"
while true; do
  if [[ -z ${HF_IP:-} ]]; then
    say "1. The server's address on your home network. Phones and computers use it to reach the app."
    [[ -n $guess ]] && say "   ${dim}This server's address looks like $guess.${reset}"
    ask IP "   Address:" "$guess"
  fi
  valid_private_ip "$IP" && break
  [[ -n ${HF_IP:-} ]] || ! tty_ok && die "\"$IP\" isn't a home-network address (10.x.x.x, 172.16–31.x.x or 192.168.x.x)."
  say "   That isn't a home-network address (10.x.x.x, 172.16–31.x.x or 192.168.x.x). Keeping the app off the open internet is part of keeping it safe."
done

HOST="${HF_HOST:-}"
while true; do
  if [[ -z ${HF_HOST:-} ]]; then
    say "2. A name to open it by, such as finance.home.arpa. To use a name, point it at $IP in your router"
    say "   or DNS server (Pi-hole, AdGuard…). You can always open https://$IP instead."
    ask HOST "   Name:" "finance.home.arpa"
    HOST=${HOST,,}
  fi
  valid_host "$HOST" && break
  [[ -n ${HF_HOST:-} ]] || ! tty_ok && die "\"$HOST\" isn't a usable name. Use letters, numbers, dashes and dots, like finance.home.arpa."
  say "   Use letters, numbers, dashes and dots, like finance.home.arpa."
done

zone_guess=$( (timedatectl show -p Timezone --value 2>/dev/null) || cat /etc/timezone 2>/dev/null || true)
[[ -z $zone_guess ]] && zone_guess=$(readlink /etc/localtime 2>/dev/null | sed 's|.*/zoneinfo/||')
[[ -z $zone_guess ]] && zone_guess="UTC"
TZ_NAME="${HF_TZ:-}"
while [[ -z ${HF_TZ:-} ]]; do
  say "3. Your time zone, for due dates and the morning emails."
  ask TZ_NAME "   Time zone:" "$zone_guess"
  [[ ! -d /usr/share/zoneinfo || -f /usr/share/zoneinfo/$TZ_NAME ]] && break
  tty_ok || die "Unknown time zone \"$TZ_NAME\"."
  say "   I don't know \"$TZ_NAME\". Use a name like America/Chicago or Europe/London."
done

PUBLIC_HOST="${HF_PUBLIC_HOST:-}"; PROXY_IP="${HF_PROXY_IP:-}"
if [[ -z $PUBLIC_HOST ]] && yes_no "4. Will you also reach it from outside your home, through a reverse proxy you run (like Nginx Proxy Manager)?" n; then
  ask PUBLIC_HOST "   The public name (for example finance.example.com):" ""
  PUBLIC_HOST=${PUBLIC_HOST,,}
  valid_host "$PUBLIC_HOST" || die "\"$PUBLIC_HOST\" isn't a usable name."
  while true; do
    ask PROXY_IP "   The reverse proxy's address on your home network:" ""
    valid_private_ip "$PROXY_IP" && break
    say "   That isn't a home-network address."
  done
fi

step "Saving the settings"
umask 077
{
  echo "# Made by install.sh on $(date -I). Keep a copy somewhere safe: MFA_KEY unlocks sign-in codes and saved passwords."
  echo "APP_HOST=$HOST"
  echo "BIND_IP=$IP"
  echo "TZ=$TZ_NAME"
  [[ -n $PUBLIC_HOST ]] && echo "PUBLIC_HOST=$PUBLIC_HOST" && echo "PROXY_IP=$PROXY_IP/32"
  [[ -n ${HF_IMAGE:-} ]] && echo "HOUSEHOLD_IMAGE=$HF_IMAGE"
  echo "DB_PASSWORD=$(random_hex 32)"
  echo "POSTGRES_ADMIN_PASSWORD=$(random_hex 32)"
  echo "APP_SECRET=$(random_hex 48)"
  echo "MFA_KEY=$(random_key)"
} | $FS tee .env >/dev/null
$FS chmod 600 .env
ok "Settings saved in $DIR/.env (the database password and keys were made for you)"

# --- Start ----------------------------------------------------------------------------------------
step "Downloading and starting the app"
say "${dim}The first download is a few hundred MB, so this can take a few minutes.${reset}"
compose pull --quiet
compose up -d --wait || { compose logs --tail 40; die "The app didn't start. The messages above say why."; }
ok "Running"

cert="$DIR/household-root.crt"
copied=$(mktemp -d)
for _ in $(seq 1 30); do
  if compose cp proxy:/data/caddy/pki/authorities/local/root.crt "$copied/root.crt" >/dev/null 2>&1 \
      && grep -q "BEGIN CERTIFICATE" "$copied/root.crt" 2>/dev/null; then
    $FS cp "$copied/root.crt" "$cert"; break
  fi
  sleep 1
done
rm -rf "$copied"
fingerprint=""
if grep -q "BEGIN CERTIFICATE" "$cert" 2>/dev/null; then
  $FS chmod 644 "$cert"
  command -v openssl >/dev/null && fingerprint=$(openssl x509 -in "$cert" -noout -sha256 -fingerprint | cut -d= -f2)
  ok "Saved the app's certificate to $cert"
else
  warn "Couldn't copy the certificate yet. Later: cd $DIR && $DOCKER compose cp proxy:/data/caddy/pki/authorities/local/root.crt household-root.crt"
fi

# --- Logins ---------------------------------------------------------------------------------------
make_login() {  # make_login slot
  local slot=$1 name username password suggestion
  while true; do
    while true; do
      ask name "  Their name, as the app should show it:" ""
      [[ -n $name ]] && break
    done
    suggestion=$(printf '%s' "${name%% *}" | tr '[:upper:]' '[:lower:]' | tr -cd 'a-z0-9._-')
    while true; do
      ask username "  Username for signing in:" "$suggestion"
      [[ $username =~ ^[a-z0-9][a-z0-9._-]{2,39}$ ]] && break
      say "  Use 3–40 lowercase letters, numbers, dots, dashes or underscores."
    done
    ask_password password "$name"
    if printf '%s\n' "$password" | compose exec -T web flask --app household set-user "$slot" "$username" "$name" --password-stdin >/dev/null 2>"$tmp_err"; then
      ok "Login made for $name ($username)"; return
    fi
    say "  That didn't work: $(tail -1 "$tmp_err" | sed 's/^Error: //'). Let's try again."
  done
}
if [[ ${HF_USERS:-yes} != no ]] && tty_ok; then
  step "Logins"
  say "Each person gets their own login. At their first sign-in they'll add a second step"
  say "(Face ID, a fingerprint or an authenticator app), so a password alone never gets in."
  tmp_err=$(mktemp)
  say "First person:"
  make_login 1
  if yes_no "Add a second person now? (You can also do it later by running this command again with set-user.)" y; then
    say "Second person:"
    make_login 2
  fi
  rm -f "$tmp_err"
fi

# --- Daily jobs -----------------------------------------------------------------------------------
cron_line() {  # a UTC time in this server's own clock, as cron minute and hour
  date -d "$1 UTC" +'%-M %-H' 2>/dev/null || echo "${1#*:} ${1%:*}"
}
if [[ ${HF_CRON:-} != no ]] && { [[ ${HF_CRON:-} == yes ]] || yes_no "Set up the daily bank sync, reminder emails and nightly backup?" y; }; then
  command -v crontab >/dev/null || { ${SUDO} apt-get install -y cron >/dev/null 2>&1 || true; }
  crontab_cmd="crontab"; [[ $DOCKER == "sudo docker" ]] && crontab_cmd="sudo crontab"
  sync_at=$(cron_line 17:07); backup_at=$(cron_line 10:30)
  existing=$($crontab_cmd -l 2>/dev/null | grep -v "$DIR/scripts/daily-" || true)
  printf '%s\n%s\n%s\n' "$existing" \
    "$sync_at * * * $DIR/scripts/daily-sync.sh >> $DIR/sync.log 2>&1" \
    "$backup_at * * * $DIR/scripts/daily-backup.sh >> $DIR/backup.log 2>&1" | sed '/^$/d' | $crontab_cmd -
  ok "Daily jobs scheduled (bank sync after the banks refresh, backup overnight)"
fi

# --- Done -----------------------------------------------------------------------------------------
step "All set"
say "Open ${bold}https://$HOST${reset}  (or https://$IP)"
[[ -n $PUBLIC_HOST ]] && say "From outside: https://$PUBLIC_HOST, once your reverse proxy forwards it to https://$IP"
say ""
say "Next:"
say " 1. Trust the app's certificate on each phone and computer, so the browser doesn't warn:"
say "    copy $cert to the device and install it."
[[ -n $fingerprint ]] && say "    Check it matches: SHA-256 $fingerprint"
say "    Step by step: https://github.com/$REPO/blob/main/docs/install.md#trust-the-certificate"
say " 2. Sign in, and set up Face ID, a fingerprint or an authenticator when asked."
say " 3. In Admin → Backups, choose a backup password. Nightly backups need it."
say " 4. Connect your banks under Settings → Bank connections (read-only, through SimpleFIN)."
say ""
say "${dim}Keep a copy of $DIR/.env somewhere safe. To update later, run this installer again.${reset}"
