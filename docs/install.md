# Install

Household Finance runs on a small Linux server or virtual machine at home (a Proxmox VM, a spare PC, a NAS that runs Docker, or a Raspberry Pi 4 or 5). It's packaged as a ready-made Docker image, and a guided installer sets everything up.

## What you need

- A Linux server on your home network with a **fixed address** (set a DHCP reservation in your router). 2 GB of memory and 10 GB of disk are plenty.
- **Docker** with its Compose plugin. If it's missing, the installer offers to install it with Docker's official script.
- Optional: a name for it on your home network, such as `finance.home.arpa`, pointed at the server in your router or DNS server. Without one you open it by its address.

## Run the installer

On the server:

```bash
curl -fsSLO https://raw.githubusercontent.com/jon-c650/household-finance/main/install.sh
bash install.sh
```

It asks only for what it can't know:

| Question | Example | Why |
| --- | --- | --- |
| Folder to keep it in | `/opt/stacks/household-finance` | Settings and helper scripts. Your data lives in Docker volumes. Uses Dockge's stacks folder when there is one. |
| The server's address on your home network | `192.168.1.40` | Phones and computers reach the app here. It suggests the server's own address. |
| A name to open it by | `finance.home.arpa` | Shown in the browser's address bar. You can always use the address instead. |
| Your time zone | `America/Chicago` | Due dates, "today" and the morning emails. It suggests the server's own. |
| A reverse proxy for outside access? | No | Only if you want to reach it away from home. See [Behind a reverse proxy](#behind-a-reverse-proxy). |
| Each person's name, username and password | Alex, `alex` | One login per person, typed twice and never shown. At least 12 characters. |
| Set up the daily jobs? | Yes | Bank sync and reminder emails each morning, and a backup each night. |

Everything else (the database password, the encryption keys and the app's own secret) is made at random and saved in `.env` in that folder. **Keep a copy of `.env` somewhere safe**, such as your password manager: its `MFA_KEY` unlocks sign-in codes and saved passwords if you ever restore onto a new server.

The installer then downloads the app, starts it, waits until it's healthy, saves its certificate as `household-root.crt`, creates the logins and schedules the daily jobs. At the end it shows the address to open and what to do next.

## Trust the certificate

The app uses HTTPS with its own certificate, made on your server, so nothing has to be exposed to the internet. Each phone and computer needs to trust it once, or the browser shows a warning.

1. Copy `household-root.crt` from the install folder to the device (AirDrop, email it to yourself, or a USB stick).
2. Check its fingerprint matches the one the installer printed.
3. Install it:
   - **iPhone/iPad:** open the file, then **Settings → Profile Downloaded → Install**. Then **Settings → General → About → Certificate Trust Settings** and turn on full trust for it.
   - **Android:** **Settings → Security → Encryption & credentials → Install a certificate → CA certificate**.
   - **Mac:** double-click it, then in Keychain Access set it to **Always Trust**.
   - **Windows:** double-click it, **Install Certificate → Local Machine → Trusted Root Certification Authorities**.

The certificate stays the same across updates as long as the `caddy_data` volume is kept.

## First sign-in

Open `https://finance.home.arpa` (or `https://<server address>`) and sign in. Each person adds a second step the first time: Face ID, a fingerprint or the device PIN (a passkey), or an authenticator app's code. Then:

1. **Admin → Backups:** choose a backup password. Nightly backups are locked with it. See [Backups](backups.md).
2. **Settings → Bank connections:** connect your banks through SimpleFIN. See [Banks, receipts and AI](banks-and-ai.md).
3. **Admin → AI services** (optional): read receipts with your own Ollama server or Claude.
4. **My account:** add your email for reminders, the weekly status and [alerts](features.md#spending-budgets-and-bills).

To add or reset a login later, from the install folder:

```bash
docker compose exec web flask --app household set-user 2 sam "Sam"
```

It asks for the password twice. Use `reset-mfa 1` (or 2) if someone loses their authenticator; they set it up again at their next sign-in.

## Install the phone app

The site is a Progressive Web App. Install it on each phone after the Caddy root certificate is trusted on that phone ([Trust the certificate](#trust-the-certificate)):

- **iPhone/iPad:** open the HTTPS address in Safari, tap **Share → Add to Home Screen**.
- **Android:** open it in Chrome, tap **⋮ → Install app** (or **Add to Home screen**).

Launch it from the home screen and tap **Snap receipt**. Long-press the icon for a **Snap receipt** shortcut on Android. The app only works while the phone can reach the VM, on home Wi-Fi or over WireGuard. Each sign-in still requires the password and authenticator code and lasts eight hours.

## Update

Run the installer again from the install folder. It keeps your settings and data, makes a backup, downloads the newest version and restarts:

```bash
bash install.sh
```

If you use [Dockge](https://github.com/louislam/dockge), its **Update** button does the same download and restart (without the backup).

### Stay on one release

The installer follows the newest version. To stay on a release instead, pick one from the [releases page](https://github.com/jon-c650/household-finance/releases) and name it when you install or update:

```bash
HF_REF=v1.0.0 HF_IMAGE=ghcr.io/jon-c650/household-finance:1.0.0 bash install.sh
```

The release is saved in `.env`, so later updates stay on it. To follow the newest version again:

```bash
HF_IMAGE=ghcr.io/jon-c650/household-finance:latest bash install.sh
```

## Behind a reverse proxy

To reach the app at a public name through a reverse proxy such as Nginx Proxy Manager, answer **yes** to the reverse proxy question when installing, or add two lines to `.env` and run `docker compose up -d`:

```bash
PUBLIC_HOST=finance.example.com
PROXY_IP=192.168.1.40
```

`PROXY_IP` is the reverse proxy's address. The public name is accepted only from that address; any other machine using it gets a 403. The proxy should forward to `https://<VM IP>:443` (the proxy doesn't need to verify the app's internal certificate) and handle the public Let's Encrypt certificate. Visitors' real addresses are passed through for login rate limiting. Logins are also limited per username, so guesses from many addresses still stop.

Exposing the app to the internet is a step beyond the LAN/WireGuard design: every account needs a strong password and an authenticator, and the proxy's access lists or a VPN can narrow who reaches it at all.

## Keep it private

Keep the app on your home network, or reach it over a VPN such as WireGuard or Tailscale. Avoid forwarding ports on your router to it. Docker publishes ports directly, so apply any extra restrictions in your hypervisor's firewall or with Docker-aware firewall rules.

## How it's put together

Caddy terminates HTTPS on the VM’s private LAN IP. It forwards requests to a small server-rendered Flask app in Gunicorn, which accesses PostgreSQL 16 over a private Compose network. PostgreSQL and the app publish no host ports. The web container also joins an outbound-only `egress` network so it can reach SimpleFIN and, if enabled, the Claude API. Nothing listens on that network. Receipt images are stored in PostgreSQL, so the encrypted backups include them. The web process connects as the household database owner with no PostgreSQL superuser privileges. The deployment uses one database and two web workers, with no cache service or queue. The target VM is 2 vCPU, 4 GB RAM, and a 64 GB disk. Browser assets are served locally. Receipt photos are downscaled, re-encoded and stripped of metadata (including GPS location) before they are stored.

Passwords use salted PBKDF2. Every sign-in requires a second step: a passkey, or a TOTP authenticator code (always set up, as the backup). Enrollment uses a locally generated QR code, and PostgreSQL stores the authenticator seed encrypted by a separate deployment key. The app rejects replayed codes, rate-limits password and MFA attempts, checks CSRF tokens on writes, and expires authenticated sessions after eight hours. Admins manage users, temporary passwords and authenticator resets in the app; each change revokes the affected user’s sessions and is logged. The VM console remains the recovery path: `set-user` (re)creates a household member as an admin, `set-admin` creates or restores any admin, and `reset-mfa` takes a slot number or username. VM and backup access are managed through your Proxmox and Ubuntu accounts.

## Install by hand

The installer only automates these steps. To do them yourself, put `compose.yaml`, `Caddyfile` and `deploy/init-postgres.sh` in a folder, make a `.env` (`scripts/setup-env.sh finance.home.arpa 192.168.1.40` writes one with random secrets), then:

```bash
docker compose up -d --wait
docker compose cp proxy:/data/caddy/pki/authorities/local/root.crt household-root.crt
docker compose exec web flask --app household set-user 1 alex "Alex"
```

Schedule `scripts/daily-sync.sh` and `scripts/daily-backup.sh` from cron; each script's first lines show how.

## Try it with sample data

The [examples](../examples/) folder has a sample bank statement. Create a checking account opened 2025-01-01 with a zero balance, import `statement.csv` with `Transaction ID` as the ID header, and reconcile against **$2,842.72** on 2025-01-31. Use a separate test install for this if you want your real ledger to start empty.
