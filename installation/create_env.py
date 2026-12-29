# create_env.py: write .env with random secrets for Docker Compose.
# Uses only the standard library, so it runs before any dependencies are installed.
import os
import secrets
import sys
from zoneinfo import ZoneInfo

root_path = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
env_path = os.path.join(root_path, '.env')

# Never replace existing keys: they encrypt data already in the database.
if os.path.exists(env_path):
    sys.exit("⚠️ .env already exists in project root. Nothing was changed.")


def ask_port(question, default):
    answer = input(f"{question} (default: {default}): ").strip() or default
    if not (answer.isascii() and answer.isdigit() and 1 <= int(answer) <= 65535):
        sys.exit(f"❌ Not a valid port: {answer}")
    return int(answer)


timezone = input("Time zone (default: America/Los_Angeles): ").strip() or "America/Los_Angeles"
try:
    ZoneInfo(timezone)
except Exception:
    sys.exit(f"❌ Unknown time zone: {timezone}")
web_port = ask_port("Port for the web app", "8000")
db_port = ask_port("Port for the database", "5432")
if web_port == db_port:
    sys.exit("❌ The web app and the database need different ports.")
development = input("Local development over plain HTTP? (y/N): ").strip().lower() in ('y', 'yes')

db_password = secrets.token_urlsafe(24)  # URL-safe, so it can go into DATABASE_URL as is

env_content = f"""# .env file
# Signs login sessions and keys the email/SSID lookups. Back it up; see the README before changing it.
SECRET_KEY={secrets.token_urlsafe(32)}
# Encrypts stored emails, phone numbers, SSIDs and SMTP/FTP credentials. Back it up; changing it makes that data unreadable.
DATA_ENCRYPTION_KEY={secrets.token_urlsafe(32)}

# PostgreSQL container
POSTGRES_USER=analyticsk12
POSTGRES_PASSWORD={db_password}
POSTGRES_DB=analyticsk12
DB_PORT={db_port}

# Used when running Flask on the host. Docker Compose sets its own for the web container.
DATABASE_URL=postgresql+psycopg2://analyticsk12:{db_password}@localhost:{db_port}/analyticsk12

# App container
WEB_PORT={web_port}
TZ={timezone}
"""
if development:
    env_content += """
# Local development only: debug server with live reload, cookies allowed over HTTP
COMPOSE_FILE=compose.yaml:compose.dev.yaml
"""

# Readable by the owner only
with os.fdopen(os.open(env_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
    f.write(env_content)
print("✅ .env file created in project root.")
