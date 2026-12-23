import argparse
import getpass
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
LOCAL_URL = "http://localhost:3000"
LOCAL_ORIGINS = f"{LOCAL_URL},http://localhost,http://localhost:5173"
TRUE = {"1", "true", "yes", "on"}
ENTRY = re.compile(r"\s*(?:export\s+)?([A-Za-z_]\w*)\s*=\s*(.*)")
SECRET_SIZES = {"POSTGRES_PASSWORD": 24, "JWT_SECRET": 32}
KROGER_KEYS = (
    ("KROGER_CLIENT_ID", "Kroger client ID"),
    ("KROGER_CLIENT_SECRET", "Kroger client secret"),
    ("KROGER_LOCATION_ID", "Kroger location ID"),
    ("KROGER_FULFILLMENT", "Kroger fulfillment type (optional)"),
)


def read_env(lines):
    values = {}
    for line in lines:
        match = ENTRY.fullmatch(line)
        if not match:
            continue
        key, raw = match.groups()
        if raw.startswith("'"):
            quoted = re.match(r"'((?:\\'|[^'])*)'", raw)
            if quoted:
                values[key] = quoted[1].replace("\\'", "'")
                continue
        if raw.startswith('"'):
            try:
                value, _ = json.JSONDecoder().raw_decode(raw)
                values[key] = value.replace("$$", "$")
                continue
            except ValueError:
                pass
        values[key] = re.split(r"\s+#", raw, maxsplit=1)[0].rstrip()
    return values


def format_env(key, value):
    if re.fullmatch(r"[\w.,:/@%+-]*", value):
        return f"{key}={value}"
    escaped = json.dumps(value.replace("$", "$$"), ensure_ascii=False)
    return f"{key}={escaped}"


def write_env(path, lines, updates):
    existing = read_env(lines)
    changes = {key: value for key, value in updates.items() if key not in existing or value != existing[key]}
    output = []
    written = set()
    for line in lines:
        match = ENTRY.fullmatch(line)
        key = match[1] if match else None
        if key not in changes:
            output.append(line)
        elif key not in written and changes[key] is not None:
            output.append(format_env(key, changes[key]))
            written.add(key)
    output.extend(format_env(key, value) for key, value in changes.items()
                  if key not in written and value is not None)
    fd, filename = tempfile.mkstemp(prefix=".env.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            os.fchmod(file.fileno(), 0o600)
            file.write("\n".join(output) + "\n")
        os.replace(filename, path)
    finally:
        Path(filename).unlink(missing_ok=True)


def ensure_ignored(root):
    for filename in (".gitignore", ".dockerignore"):
        path = root / filename
        content = path.read_text() if path.exists() else ""
        patterns = [".env", ".env.*"]
        if filename == ".gitignore":
            patterns.append("!.env.example")
        missing = [pattern for pattern in patterns if pattern not in content.splitlines()]
        if missing:
            with path.open("a", encoding="utf-8") as file:
                if content and not content.endswith("\n"):
                    file.write("\n")
                file.write("\n".join(missing) + "\n")


def enabled(value):
    return value.strip().lower() in TRUE


def placeholder(value):
    return not value.strip() or value.upper().startswith("CHANGE_ME") or value == (
        "pantrydb-local-demo-only-change-before-google-sign-in"
    )


def validate(values):
    if placeholder(values["POSTGRES_PASSWORD"]):
        raise ValueError("Set a non-placeholder POSTGRES_PASSWORD.")
    if len(values["JWT_SECRET"]) < 32 or placeholder(values["JWT_SECRET"]):
        raise ValueError("Set a non-placeholder JWT_SECRET of at least 32 characters.")
    if enabled(values["DEV_AUTH_ENABLED"]) and (
        values["GOOGLE_CLIENT_ID"] or enabled(values["SECURE_COOKIES"])
    ):
        raise ValueError("DEV_AUTH_ENABLED cannot be combined with GOOGLE_CLIENT_ID or SECURE_COOKIES.")
    if "*" in values["CORS_ORIGINS"]:
        raise ValueError("CORS_ORIGINS must contain explicit origins, not wildcards.")
    if any("\r" in value or "\n" in value for value in values.values() if value is not None):
        raise ValueError("Setup values must be single-line.")


def ask(label, default="", *, secret=False):
    hint = " [keep current]" if secret and default else f" [{default}]" if default else ""
    prompt = f"{label}{hint}: "
    answer = getpass.getpass(prompt) if secret and sys.stdin.isatty() else input(prompt)
    return answer.strip() or default


def confirm(label, default=False):
    hint = "Y/n" if default else "y/N"
    while True:
        response = input(f"{label} [{hint}] ").strip().lower()
        if response in {"", "y", "yes", "n", "no"}:
            return response in {"y", "yes"} if response else default


def tailscale_origin(value):
    origin = value.rstrip("/")
    url = urlsplit(origin)
    if (url.scheme != "https" or not url.hostname or not url.hostname.endswith(".ts.net")
            or url.netloc != url.hostname or url.path or url.query or url.fragment):
        raise ValueError("Enter a Tailscale HTTPS origin such as https://pantry.example.ts.net.")
    return origin


def keep_credentials(root, old):
    helper = root / "scripts" / "keep_token_helper.py"
    email, token = old.get("KEEP_EMAIL", ""), old.get("KEEP_MASTER_TOKEN", "")
    helper_available = helper.is_file()
    interactive = sys.stdin.isatty()
    if helper_available and not interactive:
        print("Skipping the Google Keep token helper because stdin is not a terminal. Enter credentials manually.")
    if helper_available and interactive and confirm("Run the Google Keep token helper?", not (email and token)):
        try:
            result = subprocess.run([sys.executable, str(helper)], cwd=root, check=True,
                                    stdout=subprocess.PIPE, text=True)
            try:
                data = json.loads(result.stdout)
            except json.JSONDecodeError:
                env = read_env(result.stdout.splitlines())
                data = {"email": env.get("KEEP_EMAIL"), "master_token": env.get("KEEP_MASTER_TOKEN")}
            if isinstance(data, dict):
                email_out, token_out = data.get("email"), data.get("master_token")
                if all(isinstance(value, str) and value.strip() for value in (email_out, token_out)):
                    return email_out.strip(), token_out.strip()
        except (OSError, subprocess.CalledProcessError):
            pass
        print("The Keep helper did not return credentials. Enter them manually.")
    email = ask("Google Keep email", email)
    token = ask("Google Keep master token", token, secret=True)
    if token.startswith("oauth2_4/"):
        raise ValueError("oauth2_4/... is a temporary OAuth token. Run scripts/keep_token_helper.py "
                         "interactively to exchange it for a master token.")
    if not (email and token):
        raise ValueError("Google Keep requires both an email and a master token.")
    return email, token


def configure(root, rotate_secrets):
    env_path = root / ".env"
    lines = env_path.read_text().splitlines() if env_path.exists() else []
    old = read_env(lines)
    updates = {key: old.get(key) or "pantrydb" for key in ("POSTGRES_USER", "POSTGRES_DB")}
    for key, size in SECRET_SIZES.items():
        previous = old.get(key, "")
        updates[key] = secrets.token_hex(size) if rotate_secrets or placeholder(previous) else previous

    legacy_url = (
        f"postgresql+psycopg://{updates['POSTGRES_USER']}:{old.get('POSTGRES_PASSWORD', '')}"
        f"@db:5432/{updates['POSTGRES_DB']}"
    )
    if old.get("DATABASE_URL") == legacy_url:
        updates["DATABASE_URL"] = None

    print("For Google Sign-In, create a free Google Cloud OAuth Web application.")
    print("Set the OAuth consent screen to Testing and add your Google account as a test user.")
    print("Authorized JavaScript Origins: http://localhost:3000 and http://localhost")
    print("If using Tailscale HTTPS, also authorize your https://<host>.ts.net origin in Google.")
    google_id = old.get("GOOGLE_CLIENT_ID", "")
    updates["GOOGLE_CLIENT_ID"] = "" if google_id and not confirm("Keep Google Sign-In enabled?", True) else ask(
        "Google OAuth client ID (leave blank to skip)", google_id
    )
    allowlist = ask(
        "Allowed Google emails (comma-separated; blank allows any verified account; '-' clears the list)",
        old.get("ALLOWED_EMAILS", ""),
    )
    updates["ALLOWED_EMAILS"] = "" if allowlist == "-" else ",".join(
        email.strip() for email in allowlist.split(",") if email.strip()
    )
    origins = old.get("CORS_ORIGINS") or LOCAL_ORIGINS
    secure = enabled(old.get("SECURE_COOKIES", ""))
    extra_origin = ask("Tailscale HTTPS origin (optional; blank adds no origin)")
    if extra_origin:
        origin = tailscale_origin(extra_origin)
        origins = ",".join(dict.fromkeys([*origins.split(","), origin]))
        secure = True
    elif secure:
        secure = confirm("Keep HTTPS-only cookies (SECURE_COOKIES) enabled?", True)
        if not secure:
            origins = ",".join(
                origin for origin in map(str.strip, origins.split(","))
                if origin and not (urlsplit(origin).hostname or "").rstrip(".").endswith(".ts.net")
            ) or LOCAL_ORIGINS
    updates["CORS_ORIGINS"] = origins
    updates["SECURE_COOKIES"] = str(secure).lower()
    demo = not updates["GOOGLE_CLIENT_ID"] and not secure and confirm(
        "Enable local demo sign-in instead of Google?", enabled(old.get("DEV_AUTH_ENABLED", ""))
    )
    updates["DEV_AUTH_ENABLED"] = str(demo).lower()

    for key, name in (("AZURE_STANDARD_ENABLED", "Azure Standard"), ("THEMEALDB_ENABLED", "TheMealDB")):
        updates[key] = str(confirm(f"Enable {name}?", enabled(old.get(key, "true")))).lower()
    llm_provider = old.get("LLM_PROVIDER", "")
    ollama = confirm("Enable local Ollama (downloads a model)?", llm_provider.lower() == "ollama")
    if ollama:
        updates["LLM_PROVIDER"] = "ollama"
        legacy_model = old.get("LLM_MODEL") if llm_provider.lower() == "ollama" else ""
        updates["OLLAMA_MODEL"] = ask("Ollama model", old.get("OLLAMA_MODEL") or legacy_model or "llama3.2")
    elif llm_provider.lower() == "ollama":
        updates["LLM_PROVIDER"] = ""

    kroger = confirm("Configure Kroger?", all(old.get(key) for key, _ in KROGER_KEYS[:3]))
    for key, label in KROGER_KEYS:
        updates[key] = ask(label, old.get(key, ""), secret=key == "KROGER_CLIENT_SECRET") if kroger else ""
    if kroger and not all(updates[key] for key, _ in KROGER_KEYS[:3]):
        raise ValueError("Kroger requires a client ID, client secret, and location ID.")

    keep = confirm("Configure Google Keep?", bool(old.get("KEEP_EMAIL") and old.get("KEEP_MASTER_TOKEN")))
    updates["KEEP_EMAIL"], updates["KEEP_MASTER_TOKEN"] = keep_credentials(root, old) if keep else ("", "")

    validate(updates)
    ensure_ignored(root)
    write_env(env_path, lines, updates)
    print("Saved .env with owner-only permissions.")
    if old.get("POSTGRES_PASSWORD") and old["POSTGRES_PASSWORD"] != updates["POSTGRES_PASSWORD"]:
        print("Existing PostgreSQL volumes keep their original password. Update the database role "
              "and any custom DATABASE_URL before restarting an existing stack.")

    command = ["docker", "compose", *(["--profile", "llm"] if ollama else []), "up", "-d", "--build"]
    print(f"App URL: {LOCAL_URL}")
    if extra_origin:
        print(f"Tailscale origin (requires your HTTPS proxy): {origin}")
    if confirm(f"Run {' '.join(command)} now?"):
        subprocess.run(command, cwd=root, check=True)
    else:
        print(f"To start PantryDB later: {' '.join(command)}")


def main():
    parser = argparse.ArgumentParser(description="Configure PantryDB for Docker Compose.")
    parser.add_argument("--rotate-secrets", action="store_true", help="Replace the PostgreSQL password and JWT secret.")
    args = parser.parse_args()
    try:
        configure(ROOT, args.rotate_secrets)
    except (EOFError, KeyboardInterrupt):
        print("\nSetup interrupted.", file=sys.stderr)
        return 1
    except ValueError as exc:
        print(f"Setup: {exc}", file=sys.stderr)
        return 1
    except (OSError, subprocess.CalledProcessError):
        print("Setup could not access its files or run Docker Compose. Check permissions and Docker.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
