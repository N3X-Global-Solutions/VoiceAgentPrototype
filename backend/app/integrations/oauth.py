"""OAuth for integrations: N3X registers one app per provider (Zoho API Console, Google Cloud
Console); each client signs in to its own account and approves. Refresh tokens are stored encrypted
on the Integration and access tokens are refreshed when they expire.

Security:
- The state parameter is signed and carries a nonce that must match a short-lived HttpOnly cookie
  set when the client clicked Connect, so a sign-in can only finish in the browser that started it.
- Zoho tells us which data centre the account is in (accounts-server, api_domain). Our client secret
  is sent there, so only real Zoho domains are accepted.
"""

import base64
import hashlib
import hmac
import json
import re
import secrets
import time
from urllib.parse import urlencode

import httpx
from loguru import logger
from sqlmodel import Session

from app.core import config, crypto
from app.core.db import Integration
from app.core.security import SIGNING_KEY
from app.outreach.leads import now

PROVIDERS: dict[str, dict] = {
    "zoho_crm": {
        "name": "Zoho CRM",
        "app": "zoho",
        "scopes": [
            "ZohoCRM.modules.leads.ALL",
            "ZohoCRM.modules.notes.ALL",
            "ZohoCRM.settings.fields.READ",
            "ZohoCRM.org.READ",
        ],
    },
    "google_sheets": {
        "name": "Google Sheets",
        "app": "google",
        "scopes": ["openid", "email", "https://www.googleapis.com/auth/spreadsheets"],
    },
    "google_calendar": {
        "name": "Google Calendar",
        "app": "google",
        "scopes": [
            "openid",
            "email",
            "https://www.googleapis.com/auth/calendar.readonly",
            "https://www.googleapis.com/auth/calendar.events",
        ],
    },
}

NONCE_COOKIE = "vas_oauth"
STATE_TTL_SECS = 15 * 60

# Zoho: sign-in starts at .com and Zoho sends the user on to their own data centre.
ZOHO_ACCOUNTS = "https://accounts.zoho.com"
ZOHO_DCS = r"(com|eu|in|com\.au|jp|ca|sa|uk|com\.cn)"
ZOHO_ACCOUNTS_ALLOWED = re.compile(rf"^https://accounts\.zoho\.{ZOHO_DCS}$")
ZOHO_API_ALLOWED = re.compile(rf"^https://www\.zohoapis\.{ZOHO_DCS}$")

GOOGLE_AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"
GOOGLE_REVOKE = "https://oauth2.googleapis.com/revoke"
GOOGLE_USERINFO = "https://openidconnect.googleapis.com/v1/userinfo"


class OAuthError(Exception):
    """Connecting failed; the message is shown to the client."""


class ReconnectNeeded(Exception):
    """The stored grant no longer works (revoked, expired): the client must connect again."""


def app_credentials(app: str) -> tuple[str, str]:
    if app == "zoho":
        return config.ZOHO_CLIENT_ID, config.ZOHO_CLIENT_SECRET
    return config.GOOGLE_CLIENT_ID, config.GOOGLE_CLIENT_SECRET


def available(provider: str) -> bool:
    """N3X's OAuth app for this provider is set up on the server."""
    cid, secret = app_credentials(PROVIDERS[provider]["app"])
    return bool(cid and secret and config.OAUTH_REDIRECT_BASE)


def redirect_uri(app: str) -> str:
    return f"{config.OAUTH_REDIRECT_BASE}/api/integrations/{app}/callback"


# ---------------------------------------------------------------- state


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def new_nonce() -> str:
    return secrets.token_urlsafe(24)


def make_state(client_id: str, provider: str, nonce: str) -> str:
    payload = _b64(json.dumps({"c": client_id, "p": provider, "n": hashlib.sha256(nonce.encode()).hexdigest()[:32], "e": int(time.time()) + STATE_TTL_SECS}).encode())
    sig = _b64(hmac.new(SIGNING_KEY, f"oauth|{payload}".encode(), hashlib.sha256).digest())
    return f"{payload}.{sig}"


def read_state(state: str, nonce: str | None) -> dict:
    """The verified state, or OAuthError. The nonce cookie must match: same browser that started."""
    try:
        payload, sig = state.split(".", 1)
    except ValueError as e:
        raise OAuthError("The sign-in link is invalid. Start again from the Integrations page.") from e
    expected = _b64(hmac.new(SIGNING_KEY, f"oauth|{payload}".encode(), hashlib.sha256).digest())
    if not hmac.compare_digest(sig, expected):
        raise OAuthError("The sign-in link is invalid. Start again from the Integrations page.")
    data = json.loads(_unb64(payload))
    if data.get("e", 0) < time.time():
        raise OAuthError("The sign-in took too long. Start again from the Integrations page.")
    if not nonce or not hmac.compare_digest(hashlib.sha256(nonce.encode()).hexdigest()[:32], data.get("n", "")):
        raise OAuthError("Finish connecting in the same browser you started in, on the same web address. Start again from the Integrations page.")
    if data.get("p") not in PROVIDERS:
        raise OAuthError("Unknown integration.")
    return data


def authorize_url(provider: str, state: str) -> str:
    info = PROVIDERS[provider]
    client_id, _ = app_credentials(info["app"])
    if info["app"] == "zoho":
        params = {
            "scope": ",".join(info["scopes"]),
            "client_id": client_id,
            "response_type": "code",
            "access_type": "offline",
            "prompt": "consent",
            "redirect_uri": redirect_uri("zoho"),
            "state": state,
        }
        return f"{ZOHO_ACCOUNTS}/oauth/v2/auth?{urlencode(params)}"
    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri("google"),
        "response_type": "code",
        "scope": " ".join(info["scopes"]),
        "access_type": "offline",
        "prompt": "consent",
        "state": state,
    }
    return f"{GOOGLE_AUTH}?{urlencode(params)}"


# ---------------------------------------------------------------- tokens


def _save_tokens(integration: Integration, tokens: dict) -> None:
    stored = crypto.decrypt(integration.secrets)
    stored.update({k: v for k, v in tokens.items() if v})
    integration.secrets = crypto.encrypt(stored)


async def exchange_code(provider: str, code: str, params: dict[str, str]) -> tuple[dict, dict, str]:
    """Trade the sign-in code for tokens. Returns (tokens, settings, account label)."""
    app = PROVIDERS[provider]["app"]
    client_id, client_secret = app_credentials(app)
    async with httpx.AsyncClient(timeout=20) as http:
        if app == "zoho":
            accounts = (params.get("accounts-server") or ZOHO_ACCOUNTS).rstrip("/")
            if not ZOHO_ACCOUNTS_ALLOWED.match(accounts):
                raise OAuthError("Zoho sent an unexpected sign-in server. Try again.")
            resp = await http.post(
                f"{accounts}/oauth/v2/token",
                data={"grant_type": "authorization_code", "client_id": client_id, "client_secret": client_secret, "redirect_uri": redirect_uri("zoho"), "code": code},
            )
            data = resp.json() if resp.content else {}
            if resp.status_code >= 300 or "error" in data or not data.get("refresh_token"):
                logger.warning(f"Zoho token exchange failed: {resp.status_code} {str(data)[:200]}")
                raise OAuthError(f"Zoho didn't accept the sign-in ({data.get('error', resp.status_code)}). Check the Zoho app's redirect URL, then try again.")
            api_domain = (data.get("api_domain") or "").rstrip("/")
            if not ZOHO_API_ALLOWED.match(api_domain):
                raise OAuthError("Zoho returned an unexpected API address. Try again.")
            tokens = {"refresh_token": data["refresh_token"], "access_token": data.get("access_token", ""), "expires_at": time.time() + int(data.get("expires_in", 3600)) - 60}
            return tokens, {"accounts_server": accounts, "api_domain": api_domain, "location": params.get("location", "")}, ""
        resp = await http.post(
            GOOGLE_TOKEN,
            data={"grant_type": "authorization_code", "client_id": client_id, "client_secret": client_secret, "redirect_uri": redirect_uri("google"), "code": code},
        )
        data = resp.json() if resp.content else {}
        if resp.status_code >= 300 or not data.get("access_token"):
            logger.warning(f"Google token exchange failed: {resp.status_code} {str(data)[:200]}")
            raise OAuthError(f"Google didn't accept the sign-in ({data.get('error', resp.status_code)}). Check the Google app's redirect URL, then try again.")
        granted = set((data.get("scope") or "").split())
        missing = [s for s in PROVIDERS[provider]["scopes"] if s.startswith("https://") and s not in granted]
        if missing:
            raise OAuthError("Some permissions were not allowed. Connect again and tick every box Google shows.")
        if not data.get("refresh_token"):
            raise OAuthError("Google didn't grant offline access. Remove VoicePilot from your Google account's third-party access, then connect again.")
        email = ""
        info = await http.get(GOOGLE_USERINFO, headers={"Authorization": f"Bearer {data['access_token']}"})
        if info.status_code < 300:
            email = info.json().get("email", "")
        tokens = {"refresh_token": data["refresh_token"], "access_token": data["access_token"], "expires_at": time.time() + int(data.get("expires_in", 3600)) - 60}
        return tokens, {}, email


async def access_token(db: Session, integration: Integration, *, force: bool = False) -> str:
    """A valid access token, refreshed when needed. Raises ReconnectNeeded if the grant is gone."""
    stored = crypto.decrypt(integration.secrets)
    if not force and stored.get("access_token") and stored.get("expires_at", 0) > time.time():
        return stored["access_token"]
    refresh = stored.get("refresh_token")
    if not refresh:
        raise ReconnectNeeded("Not connected. Connect again.")
    app = PROVIDERS[integration.provider]["app"]
    client_id, client_secret = app_credentials(app)
    url = f"{integration.settings.get('accounts_server', ZOHO_ACCOUNTS)}/oauth/v2/token" if app == "zoho" else GOOGLE_TOKEN
    async with httpx.AsyncClient(timeout=20) as http:
        resp = await http.post(url, data={"grant_type": "refresh_token", "client_id": client_id, "client_secret": client_secret, "refresh_token": refresh})
    data = resp.json() if resp.content else {}
    if resp.status_code >= 500:
        raise RuntimeError(f"{PROVIDERS[integration.provider]['name']} sign-in service error {resp.status_code}")
    if resp.status_code >= 300 or "error" in data or not data.get("access_token"):
        name = PROVIDERS[integration.provider]["name"]
        raise ReconnectNeeded(f"{name} access was revoked or expired. Connect again.")
    _save_tokens(integration, {"access_token": data["access_token"], "expires_at": time.time() + int(data.get("expires_in", 3600)) - 60})
    integration.updated_at = now()
    db.add(integration)
    db.commit()
    return data["access_token"]


async def revoke(integration: Integration) -> None:
    """Best effort: tell the provider to forget our access when the client disconnects."""
    refresh = crypto.decrypt(integration.secrets).get("refresh_token")
    if not refresh:
        return
    try:
        async with httpx.AsyncClient(timeout=10) as http:
            if PROVIDERS[integration.provider]["app"] == "zoho":
                await http.post(f"{integration.settings.get('accounts_server', ZOHO_ACCOUNTS)}/oauth/v2/token/revoke", params={"token": refresh})
            else:
                await http.post(GOOGLE_REVOKE, data={"token": refresh})
    except httpx.HTTPError as e:
        logger.warning(f"Could not revoke {integration.provider} token: {e}")


def store_connection(integration: Integration, tokens: dict, settings: dict, account: str) -> None:
    _save_tokens(integration, tokens)
    integration.settings = {**(integration.settings or {}), **settings}
    integration.account = account or integration.account
    integration.status = "connected"
    integration.last_error = ""
    integration.updated_at = now()


async def request(db: Session, integration: Integration, method: str, url: str, **kwargs) -> httpx.Response:
    """An API call with the integration's token (refreshed and retried once on 401)."""
    scheme = "Zoho-oauthtoken" if PROVIDERS[integration.provider]["app"] == "zoho" else "Bearer"
    headers = kwargs.pop("headers", {})
    async with httpx.AsyncClient(timeout=30) as http:
        for attempt in range(2):
            token = await access_token(db, integration, force=attempt == 1)
            resp = await http.request(method, url, headers={"Authorization": f"{scheme} {token}", **headers}, **kwargs)
            if resp.status_code != 401:
                return resp
    return resp
