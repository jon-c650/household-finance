"""Run a local development copy on http://localhost:5050 using SQLite.

    .venv/bin/python scripts/dev.py            # start the server
    .venv/bin/python scripts/dev.py --reset    # wipe the dev database first
    .venv/bin/python scripts/dev.py --name scratch --port 5051   # a separate throwaway copy
    .venv/bin/python scripts/dev.py --today 2026-11-28           # pretend it's that day (for screenshots)

The first run creates dev/settings.json with throwaway secrets and a "demo" login
whose password is stored there. Never point this at real data.
"""
import json
import secrets
import sys
from base64 import urlsafe_b64encode
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
DEV = ROOT / "dev"
DEV.mkdir(exist_ok=True)
settings_file = DEV / "settings.json"
def option(flag, default):
    return sys.argv[sys.argv.index(flag) + 1] if flag in sys.argv else default


name = option("--name", "household")
port = int(option("--port", "5050"))
database = DEV / f"{name}.sqlite3"
if "--reset" in sys.argv and database.exists():
    database.unlink()
if not settings_file.exists():
    settings_file.write_text(json.dumps({
        "SECRET_KEY": secrets.token_hex(48),
        "MFA_KEY": urlsafe_b64encode(secrets.token_bytes(32)).decode(),
        "demo_password": secrets.token_urlsafe(18),
    }, indent=2))
    settings_file.chmod(0o600)
settings = json.loads(settings_file.read_text())

from household import create_app  # noqa: E402

if "--today" in sys.argv:  # pretend it's another day, so demo data looks current in screenshots
    import datetime as _dt
    import importlib
    import pkgutil

    import household

    fixed = _dt.date.fromisoformat(option("--today", ""))

    class FixedDate(_dt.date):
        @classmethod
        def today(cls):
            return cls(fixed.year, fixed.month, fixed.day)

    for module in [household] + [importlib.import_module(f"household.{m.name}") for m in pkgutil.iter_modules(household.__path__)]:
        if getattr(module, "date", None) is _dt.date:
            module.date = FixedDate

app = create_app({"SECRET_KEY": settings["SECRET_KEY"], "MFA_KEY": settings["MFA_KEY"],
                  "SQLITE_PATH": str(database), "TRUSTED_HOSTS": ["localhost", "127.0.0.1"],
                  "BACKUP_DIR": str(database.parent / "backups"), "BACKUP_SCRYPT_N": 1 << 14})
runner = app.test_cli_runner()
runner.invoke(args=["init-db"])
if b"demo" not in database.read_bytes():
    result = runner.invoke(args=["set-user", "1", "demo", "Demo", "--password", settings["demo_password"]])
    print(result.output.strip())
    runner.invoke(args=["set-user", "2", "partner", "Partner", "--password", secrets.token_urlsafe(18)])
print("Dev login: username demo, password in dev/settings.json")
app.run(host="127.0.0.1", port=port, debug=False)
