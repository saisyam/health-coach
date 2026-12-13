"""Wearable credentials, kept in the macOS Keychain, never in files.

    python -m health_mcp.auth login CLIENT_ID [--person NAME] [--provider oura|google]
    python -m health_mcp.auth login [--person NAME] [--provider ...]   again, with the saved app
    python -m health_mcp.auth token [--person NAME]          paste an Oura personal access token
    python -m health_mcp.auth status [--person NAME]
    python -m health_mcp.auth logout [--person NAME] [--provider oura|google]

Each person signs in with their own account and gets their own tokens. One
registered app per provider serves the whole household. When signing in a
second person, use a private browser window so the first login isn't reused.

Oura: register a free app at cloud.ouraring.com (My Applications) with redirect
URI http://localhost:8765/callback. Up to 10 users until Oura approves it.

Google Health (Fitbit, Pixel Watch): in a Google Cloud project, enable the
Google Health API, set up the OAuth consent screen (External, Testing) with each
person's Google account as a test user, and create an OAuth client of type
"Desktop app". Desktop clients accept any loopback redirect, so nothing to
register. While the app is in Testing, Google expires refresh tokens after
7 days: sign in again weekly, or publish the app.

OURA_TOKEN or GOOGLE_HEALTH_TOKEN in the environment override the Keychain, for testing.
"""

from __future__ import annotations

import base64
import getpass
import hashlib
import http.server
import json
import os
import secrets
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import webbrowser

from .providers.oura import USER_AGENT

SERVICE = "health-mcp"
PORT = 8765
PROVIDERS = {
    "oura": {
        "name": "Oura",
        "authorize": "https://cloud.ouraring.com/oauth/authorize",
        "token": "https://api.ouraring.com/oauth/token",
        "redirect": f"http://localhost:{PORT}/callback",
        "scopes": "daily heartrate spo2 heart_health personal tag stress workout",
        "extra": {},
        "account": "{person}:oauth", "client": "oauth-client", "env": "OURA_TOKEN",
    },
    "google": {
        "name": "Google Health",
        "authorize": "https://accounts.google.com/o/oauth2/v2/auth",
        "token": "https://oauth2.googleapis.com/token",
        "redirect": f"http://127.0.0.1:{PORT}/",
        "scopes": " ".join("https://www.googleapis.com/auth/googlehealth." + s for s in
                           ("sleep.readonly", "health_metrics_and_measurements.readonly",
                            "activity_and_fitness.readonly")),
        "extra": {"access_type": "offline", "prompt": "consent"},  # consent: always return a refresh token
        "account": "{person}:google", "client": "google-client", "env": "GOOGLE_HEALTH_TOKEN",
    },
}


class AuthError(RuntimeError):
    pass


# --- keychain --------------------------------------------------------------

def _kc_get(account: str) -> str | None:
    r = subprocess.run(["security", "find-generic-password", "-s", SERVICE, "-a", account, "-w"],
                       capture_output=True, text=True)
    return r.stdout.strip() or None if r.returncode == 0 else None


def _kc_set(account: str, value: str) -> None:
    # -U updates an existing item. The value is briefly visible to other local
    # processes as an argument; acceptable on a single-user Mac.
    subprocess.run(["security", "add-generic-password", "-U", "-s", SERVICE, "-a", account, "-w", value],
                   check=True, capture_output=True)


def _kc_del(account: str) -> None:
    subprocess.run(["security", "delete-generic-password", "-s", SERVICE, "-a", account],
                   capture_output=True)


# --- OAuth -----------------------------------------------------------------

def _token_request(cfg: dict, form: dict) -> dict:
    req = urllib.request.Request(cfg["token"], data=urllib.parse.urlencode(form).encode(),
                                 headers={"User-Agent": USER_AGENT,
                                          "Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            tok = json.load(r)
    except urllib.error.HTTPError as e:
        raise AuthError(f"{cfg['name']} token request failed ({e.code}): {e.read()[:200].decode(errors='replace')}") from None
    tok["expires_at"] = time.time() + tok.get("expires_in", 0)
    return tok


def _wait_for_code(state: str, name: str) -> str:
    got: dict = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            got.update({k: v[0] for k, v in q.items()})
            ok = "code" in got and got.get("state") == state
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write((f"Connected to {name}. You can close this tab." if ok
                              else f"{name} login did not complete. Check the terminal.").encode())

        def log_message(self, *args):
            pass

    with http.server.HTTPServer(("127.0.0.1", PORT), Handler) as srv:
        srv.timeout = 300
        srv.handle_request()
    if got.get("state") != state:
        raise AuthError("State mismatch; login aborted.")
    if "code" not in got:
        raise AuthError(f"No code returned: {got.get('error', 'timed out')}")
    return got["code"]


def login(person: str, client_id: str, client_secret: str, provider: str = "oura",
          redirect: str | None = None) -> None:
    cfg = dict(PROVIDERS[provider], **({"redirect": redirect} if redirect else {}))
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(16)
    url = cfg["authorize"] + "?" + urllib.parse.urlencode({
        "response_type": "code", "client_id": client_id, "redirect_uri": cfg["redirect"],
        "scope": cfg["scopes"], "state": state,
        "code_challenge": challenge, "code_challenge_method": "S256", **cfg["extra"],
    })
    print(f"Opening {cfg['name']} in your browser. If it doesn't open, visit:\n" + url)
    webbrowser.open(url)
    code = _wait_for_code(state, cfg["name"])
    tok = _token_request(cfg, {"grant_type": "authorization_code", "code": code, "redirect_uri": cfg["redirect"],
                               "code_verifier": verifier, "client_id": client_id, "client_secret": client_secret})
    _kc_set(cfg["client"], json.dumps({"client_id": client_id, "client_secret": client_secret,
                                       "redirect": cfg["redirect"]}))
    _kc_set(cfg["account"].format(person=person), json.dumps(tok))


def access_token(person: str = "me", provider: str = "oura") -> str:
    """The token to call the provider with, refreshing an expired OAuth token first."""
    cfg = PROVIDERS[provider]
    if os.environ.get(cfg["env"]):
        return os.environ[cfg["env"]]
    account = cfg["account"].format(person=person)
    raw = _kc_get(account)
    if raw:
        tok = json.loads(raw)
        if tok.get("expires_at", 0) > time.time() + 60:
            return tok["access_token"]
        client = json.loads(_kc_get(cfg["client"]) or "{}")
        new = _token_request(cfg, {"grant_type": "refresh_token", "refresh_token": tok["refresh_token"],
                                   "client_id": client.get("client_id"),
                                   "client_secret": client.get("client_secret")})
        new.setdefault("refresh_token", tok["refresh_token"])  # Google keeps the old one; Oura issues a new one
        _kc_set(account, json.dumps(new))
        return new["access_token"]
    if provider == "oura":
        pat = _kc_get(f"{person}:pat")
        if pat:
            return pat
    raise AuthError(f"{person} is not connected to {cfg['name']}. Run: python -m health_mcp.auth "
                    f"login CLIENT_ID --person {person} --provider {provider}")


def connected(person: str) -> list[str]:
    """Providers this person has credentials for, Oura first."""
    out = []
    for p, cfg in PROVIDERS.items():
        if os.environ.get(cfg["env"]) or _kc_get(cfg["account"].format(person=person)) or \
                (p == "oura" and _kc_get(f"{person}:pat")):
            out.append(p)
    return out


def _flag(args: list[str], name: str, default: str) -> str:
    if name in args:
        i = args.index(name)
        value = args[i + 1]
        del args[i:i + 2]
        return value
    return default


def main() -> None:
    args = sys.argv[1:]
    person = _flag(args, "--person", "me")
    provider = _flag(args, "--provider", "oura")
    if provider not in PROVIDERS:
        sys.exit(f"--provider must be one of: {', '.join(PROVIDERS)}")
    cfg = PROVIDERS[provider]
    cmd = args[0] if args else "status"
    if cmd == "token":
        _kc_set(f"{person}:pat", getpass.getpass(f"Oura personal access token for {person}: ").strip())
        print("Saved to Keychain.")
    elif cmd == "login":
        saved = json.loads(_kc_get(cfg["client"]) or "{}")
        if len(args) < 2 and not saved:
            sys.exit("usage: python -m health_mcp.auth login CLIENT_ID|CLIENT_JSON [--person NAME] "
                     "[--provider oura|google]")
        redirect = saved.get("redirect")
        if len(args) < 2 or args[1] == saved.get("client_id"):
            # sign in again (new scopes, expired refresh token) with the app already in the Keychain
            client_id, secret = saved["client_id"], saved["client_secret"]
        elif args[1].endswith(".json"):
            # Google's downloaded client file: {"installed": {"client_id": ..., "client_secret": ...}}
            with open(os.path.expanduser(args[1])) as f:
                c = json.load(f)
            c = c.get("installed") or c.get("web") or c
            client_id, secret = c["client_id"], c["client_secret"]
            # A Web-application client only accepts the exact redirect URIs registered
            # for it; use the registered one on our port. Desktop clients accept any loopback.
            redirect = next((u for u in c.get("redirect_uris", [])
                             if urllib.parse.urlparse(u).hostname in ("localhost", "127.0.0.1")
                             and urllib.parse.urlparse(u).port == PORT), None)
        else:
            client_id, secret = args[1], getpass.getpass("Client secret: ").strip()
            redirect = None
        login(person, client_id, secret, provider, redirect)
        print(f"{person} connected to {cfg['name']}. Tokens saved to Keychain.")
    elif cmd == "logout":
        _kc_del(cfg["account"].format(person=person))
        if provider == "oura":
            _kc_del(f"{person}:pat")
        print(f"Removed {person}'s {cfg['name']} credentials from Keychain.")
    else:
        found = connected(person)
        print(f"{person}: {', '.join(PROVIDERS[p]['name'] for p in found) if found else 'not connected'}")


if __name__ == "__main__":
    main()
