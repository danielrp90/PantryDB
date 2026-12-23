import getpass
import json
import secrets
import sys
from concurrent.futures import Future
from threading import Thread

EXCHANGE_TIMEOUT = 15


def read_line(prompt):
    print(prompt, end="", file=sys.stderr, flush=True)
    return sys.stdin.readline().strip()


def exchange_with_timeout(exchange, email, oauth_token):
    result = Future()

    def run():
        try:
            result.set_result(exchange(email, oauth_token, secrets.token_hex(8)))
        except Exception as exc:
            result.set_exception(exc)

    Thread(target=run, daemon=True).start()
    return result.result(timeout=EXCHANGE_TIMEOUT)


def main():
    try:
        import gpsoauth
    except ImportError:
        print("Google Keep token setup requires gpsoauth. Install it with python -m pip install gpsoauth.",
              file=sys.stderr)
        return 1

    print("Follow gpsoauth's Alternative Flow as far as obtaining the short-lived oauth_token cookie:",
          "https://github.com/simon-weber/gpsoauth#alternative-flow",
          "Use the oauth_token from that flow, not your Google password.",
          sep="\n", file=sys.stderr)
    try:
        email = read_line("Google Keep email: ")
        if sys.stdin.isatty():
            oauth_token = getpass.getpass("Google OAuth token: ", stream=sys.stderr).strip()
        else:
            oauth_token = read_line("Google OAuth token: ")
    except (EOFError, KeyboardInterrupt):
        print("\nGoogle Keep token setup interrupted.", file=sys.stderr)
        return 1
    if not email or not oauth_token.startswith("oauth2_4/") or oauth_token == "oauth2_4/":
        print("Enter your Google Keep email and a complete oauth2_4/ sign-in token.", file=sys.stderr)
        return 1

    try:
        response = exchange_with_timeout(gpsoauth.exchange_token, email, oauth_token)
    except TimeoutError:
        print("Google Keep token exchange timed out. Obtain a fresh OAuth token and retry.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nGoogle Keep token setup interrupted.", file=sys.stderr)
        return 1
    except Exception:
        response = None
    master_token = response.get("Token") if isinstance(response, dict) else None
    if not isinstance(master_token, str) or not master_token.strip():
        print("Google rejected the token exchange or could not be reached. Obtain a fresh OAuth token and retry.",
              file=sys.stderr)
        return 1

    print(json.dumps({"email": email, "master_token": master_token.strip()}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
