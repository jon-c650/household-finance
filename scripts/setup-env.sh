#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077
python3 - "$@" <<'PY'
from base64 import urlsafe_b64encode
from ipaddress import IPv4Address, ip_network
from pathlib import Path
import re
import secrets
import sys

if len(sys.argv) != 3:
    raise SystemExit("Usage: scripts/setup-env.sh finance.home.arpa PRIVATE_VM_IPV4")
host, ip = sys.argv[1:]
if not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,62}", host):
    raise SystemExit("Use a private DNS hostname such as finance.home.arpa.")
address = IPv4Address(ip)
if not any(address in ip_network(block) for block in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")):
    raise SystemExit("Use the VM's private LAN IPv4 address.")
try:
    with Path(".env").open("x") as env:
        env.write(f"APP_HOST={host}\nBIND_IP={address}\nTZ=America/Los_Angeles\n"
                  f"DB_PASSWORD={secrets.token_hex(32)}\nPOSTGRES_ADMIN_PASSWORD={secrets.token_hex(32)}\n"
                  f"APP_SECRET={secrets.token_hex(48)}\n"
                  f"MFA_KEY={urlsafe_b64encode(secrets.token_bytes(32)).decode()}\n")
except FileExistsError:
    raise SystemExit(".env already exists. Existing settings were preserved.")
PY
