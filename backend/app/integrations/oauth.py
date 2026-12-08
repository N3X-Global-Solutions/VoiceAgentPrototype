"""OAuth for integrations: N3X registers one app per provider (Zoho API Console, Google Cloud
Console, Calendly developer portal, HubSpot developer account, Salesforce External Client App); each
client signs in to its own account and approves. Refresh tokens are stored encrypted on the
Integration and access tokens are refreshed when they expire. Calendly's and Salesforce's refresh
tokens are single-use (each refresh returns a new one), so refreshes are serialised per connection.

Security:
- The state parameter is signed and carries a nonce that must match a short-lived HttpOnly cookie
  set when the client clicked Connect, so a sign-in can only finish in the browser that started it.
- Zoho tells us which data centre the account is in (accounts-server, api_domain). Our client secret
  is sent there, so only real Zoho domains are accepted.
- Calendly and Salesforce require PKCE. The code verifier is derived from the nonce cookie with the
  server's signing key, so it is never sent to the browser and needs no server-side storage.
- HubSpot can also be connected with a private app access token the client pastes (no sign-in). It is
  stored like the other tokens, marked "static": it never expires and is never refreshed; when HubSpot
  stops accepting it, the client pastes a new one.
- Salesforce says which server the org lives on (instance_url). Our access token is sent there, so
  only real Salesforce domains are accepted.
- Slack gives a bot token for the workspace. It doesn't expire unless the Slack app has token
  rotation turned on; then it comes with a refresh token like the others.
"""

import asyncio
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
from app.core.db import Integration, engine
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
    "calendly": {
        "name": "Calendly",
        "app": "calendly",
        # The Calendly app must have these scopes ticked in the developer portal.
        "scopes": ["users:read", "event_types:read", "scheduled_events:write"],
    },
    "hubspot": {
        "name": "HubSpot",
        "app": "hubspot",
        # The HubSpot app's Auth settings must have exactly these scopes ticked as required: HubSpot
        # refuses the sign-in when the app requires a scope this list doesn't ask for.
        "scopes": [
            "oauth",
            "crm.objects.contacts.read",
            "crm.objects.contacts.write",
            "crm.schemas.contacts.read",
            "crm.schemas.contacts.write",
            "crm.lists.read",
            "crm.objects.deals.read",
            "crm.objects.deals.write",
        ],
    },
    "salesforce": {
        "name": "Salesforce",
        "app": "salesforce",
        # The External Client App must have these OAuth scopes selected: "Manage user data via APIs
        # (api)" and "Perform requests at any time (refresh_token, offline_access)".
        "scopes": ["api", "refresh_token"],
    },
    "bitrix24": {
        "name": "Bitrix24",
        "app": "bitrix24",
        # No OAuth app: each client pastes an inbound webhook URL from its own Bitrix24
        # (app.integrations.bitrix24). Nothing here is used for it.
        "scopes": [],
    },
    "slack": {
        "name": "Slack",
        "app": "slack",
        # Bot scopes; the Slack app (deploy/slack-app-manifest.yml) must list the same ones.
        "scopes": [
            "chat:write",  # post call summaries and alerts
            "chat:write.public",  # ...in any public channel, without being invited first
            "channels:read",  # list public channels to choose from
            "groups:read",  # ...and private channels VoicePilot was invited to
            "channels:join",  # join the chosen public channel
            "im:write",  # message people directly about hot leads
            "users:read",  # list people to mention or message
            "usergroups:read",  # list user groups (e.g. @sales) to mention
            "commands",  # the /voicepilot command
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

CALENDLY_AUTH = "https://auth.calendly.com/oauth/authorize"
CALENDLY_TOKEN = "https://auth.calendly.com/oauth/token"
CALENDLY_REVOKE = "https://auth.calendly.com/oauth/revoke"
CALENDLY_ME = "https://api.calendly.com/users/me"

HUBSPOT_AUTH = "https://app.hubspot.com/oauth/authorize"
HUBSPOT_OAUTH = f"https://api.hubapi.com/oauth/{config.HUBSPOT_API_VERSION}"
HUBSPOT_TOKEN = f"{HUBSPOT_OAUTH}/token"

SALESFORCE_LOGIN = config.SALESFORCE_LOGIN_URL
SALESFORCE_TOKEN = f"{SALESFORCE_LOGIN}/services/oauth2/token"
SALESFORCE_INSTANCE_ALLOWED = re.compile(r"^https://[a-z0-9-]+(\.[a-z0-9-]+)*\.(salesforce\.com|force\.com|cloudforce\.com|salesforce\.mil|sfcrmproducts\.cn)$", re.IGNORECASE)
SALESFORCE_ID_URL = re.compile(r"/id/([A-Za-z0-9]{15,18})/([A-Za-z0-9]{15,18})/?$")

SLACK_AUTH = "https://slack.com/oauth/v2/authorize"
SLACK_API = "https://slack.com/api"
SLACK_TOKEN = f"{SLACK_API}/oauth.v2.access"
NO_EXPIRY = 10 * 365 * 24 * 3600  # Slack bot tokens without rotation never expire


class OAuthError(Exception):
    """Connecting failed; the message is shown to the client."""


class ReconnectNeeded(Exception):
    """The stored grant no longer works (revoked, expired): the client must connect again."""


def app_credentials(app: str) -> tuple[str, str]:
    if app == "zoho":
        return config.ZOHO_CLIENT_ID, config.ZOHO_CLIENT_SECRET
    if app == "calendly":
        return config.CALENDLY_CLIENT_ID, config.CALENDLY_CLIENT_SECRET
    if app == "hubspot":
        return config.HUBSPOT_CLIENT_ID, config.HUBSPOT_CLIENT_SECRET
    if app == "salesforce":
        return config.SALESFORCE_CLIENT_ID, config.SALESFORCE_CLIENT_SECRET
    if app == "slack":
        return config.SLACK_CLIENT_ID, config.SLACK_CLIENT_SECRET
    return config.GOOGLE_CLIENT_ID, config.GOOGLE_CLIENT_SECRET


def available(provider: str) -> bool:
    """N3X's OAuth app for this provider is set up on the server."""
    if provider == "bitrix24":
        return False  # connected with the client's own webhook URL, never by signing in
    cid, secret = app_credentials(PROVIDERS[provider]["app"])
    if provider == "slack" and not config.SLACK_SIGNING_SECRET:
        return False  # buttons and /voicepilot can't be trusted without it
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


def pkce_verifier(nonce: str) -> str:
    """PKCE code verifier (43 URL-safe chars) for the sign-in started with this nonce."""
    return _b64(hmac.new(SIGNING_KEY, f"pkce|{nonce}".encode(), hashlib.sha256).digest())


def pkce_challenge(verifier: str) -> str:
    return _b64(hashlib.sha256(verifier.encode()).digest())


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


def authorize_url(provider: str, state: str, nonce: str) -> str:
    info = PROVIDERS[provider]
    client_id, _ = app_credentials(info["app"])
    if info["app"] == "calendly":
        params = {
            "client_id": client_id,
            "response_type": "code",
            "redirect_uri": redirect_uri("calendly"),
            "scope": " ".join(info["scopes"]),
            "state": state,
            "code_challenge_method": "S256",
            "code_challenge": pkce_challenge(pkce_verifier(nonce)),
        }
        return f"{CALENDLY_AUTH}?{urlencode(params)}"
    if info["app"] == "hubspot":
        params = {"client_id": client_id, "redirect_uri": redirect_uri("hubspot"), "scope": " ".join(info["scopes"]), "state": state}
        return f"{HUBSPOT_AUTH}?{urlencode(params)}"
    if info["app"] == "salesforce":
        params = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri("salesforce"),
            "scope": " ".join(info["scopes"]),
            "state": state,
            "code_challenge": pkce_challenge(pkce_verifier(nonce)),
            "code_challenge_method": "S256",
            "prompt": "login",  # always ask, so the client signs in to their own org, not one already open
        }
        return f"{SALESFORCE_LOGIN}/services/oauth2/authorize?{urlencode(params)}"
    if info["app"] == "slack":
        params = {"client_id": client_id, "scope": ",".join(info["scopes"]), "redirect_uri": redirect_uri("slack"), "state": state}
        return f"{SLACK_AUTH}?{urlencode(params)}"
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


async def _exchange_calendly(http: httpx.AsyncClient, code: str, nonce: str) -> tuple[dict, dict, str]:
    client_id, client_secret = app_credentials("calendly")
    resp = await http.post(
        CALENDLY_TOKEN,
        auth=(client_id, client_secret),
        data={"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri("calendly"), "client_id": client_id, "code_verifier": pkce_verifier(nonce)},
    )
    data = resp.json() if resp.content else {}
    if resp.status_code >= 300 or not data.get("access_token") or not data.get("refresh_token"):
        logger.warning(f"Calendly token exchange failed: {resp.status_code} {str(data)[:200]}")
        raise OAuthError(f"Calendly didn't accept the sign-in ({data.get('error', resp.status_code)}). Check the Calendly app's redirect URL, then try again.")
    granted = set(re.split(r"[\s,]+", data.get("scope") or "")) - {""}
    if granted and granted != {"default"}:
        # A :write scope includes the matching :read one.
        have = granted | {g.replace(":write", ":read") for g in granted}
        if any(s not in have for s in PROVIDERS["calendly"]["scopes"]):
            raise OAuthError("Some permissions were not allowed. Connect again and allow everything Calendly asks for.")
    me = await http.get(CALENDLY_ME, headers={"Authorization": f"Bearer {data['access_token']}"})
    user = ((me.json() if me.content else {}).get("resource") or {}) if me.status_code < 300 else {}
    settings = {"user_uri": user.get("uri") or data.get("owner", ""), "organization_uri": user.get("current_organization") or data.get("organization", "")}
    if not settings["user_uri"]:
        raise OAuthError("Calendly didn't say which account signed in. Try again.")
    tokens = {"refresh_token": data["refresh_token"], "access_token": data["access_token"], "expires_at": time.time() + int(data.get("expires_in") or 7200) - 60}
    return tokens, settings, user.get("email", "")


async def _exchange_hubspot(http: httpx.AsyncClient, code: str) -> tuple[dict, dict, str]:
    client_id, client_secret = app_credentials("hubspot")
    resp = await http.post(
        HUBSPOT_TOKEN,
        data={"grant_type": "authorization_code", "client_id": client_id, "client_secret": client_secret, "redirect_uri": redirect_uri("hubspot"), "code": code},
    )
    data = resp.json() if resp.content else {}
    if resp.status_code >= 300 or not data.get("access_token") or not data.get("refresh_token"):
        logger.warning(f"HubSpot token exchange failed: {resp.status_code} {str(data)[:200]}")
        reason = data.get("error") or data.get("status") or resp.status_code
        raise OAuthError(f"HubSpot didn't accept the sign-in ({reason}). Check the HubSpot app's redirect URL and scopes, then try again.")
    # Which HubSpot account (hub) and user signed in. The token response has the hub id; the
    # introspection adds the account's domain and the user's email.
    info: dict = {}
    look = await http.post(
        f"{HUBSPOT_TOKEN}/introspect",
        data={"client_id": client_id, "client_secret": client_secret, "token": data["access_token"], "token_type_hint": "access_token"},
    )
    if look.status_code < 300 and look.content:
        info = look.json()
    hub_id = str(data.get("hub_id") or info.get("hub_id") or "")
    if not hub_id:
        raise OAuthError("HubSpot didn't say which account signed in. Try again.")
    scopes = data.get("scopes") or info.get("scopes") or []
    settings = {"hub_id": hub_id, "hub_domain": info.get("hub_domain", ""), "user": info.get("user", ""), "scopes": scopes if isinstance(scopes, list) else str(scopes).split()}
    tokens = {"refresh_token": data["refresh_token"], "access_token": data["access_token"], "expires_at": time.time() + int(data.get("expires_in") or 1800) - 60}
    return tokens, settings, info.get("hub_domain") or f"HubSpot account {hub_id}"


async def _exchange_salesforce(http: httpx.AsyncClient, code: str, nonce: str) -> tuple[dict, dict, str]:
    client_id, client_secret = app_credentials("salesforce")
    resp = await http.post(
        SALESFORCE_TOKEN,
        data={"grant_type": "authorization_code", "code": code, "client_id": client_id, "client_secret": client_secret, "redirect_uri": redirect_uri("salesforce"), "code_verifier": pkce_verifier(nonce)},
    )
    data = resp.json() if resp.content else {}
    if resp.status_code >= 300 or not data.get("access_token"):
        logger.warning(f"Salesforce token exchange failed: {resp.status_code} {str(data)[:200]}")
        reason = data.get("error_description") or data.get("error") or resp.status_code
        raise OAuthError(f"Salesforce didn't accept the sign-in ({reason}). Check the External Client App's callback URL and Consumer Key, then try again.")
    granted = set((data.get("scope") or "").split())
    if granted and not ({"api", "full"} & granted):
        raise OAuthError("Salesforce didn't allow API access. Add the “Manage user data via APIs (api)” scope to the External Client App, then connect again.")
    if not data.get("refresh_token"):
        raise OAuthError("Salesforce didn't allow ongoing access. Add the “Perform requests at any time (refresh_token, offline_access)” scope to the External Client App, then connect again.")
    instance = (data.get("instance_url") or "").rstrip("/")
    if not SALESFORCE_INSTANCE_ALLOWED.match(instance):
        raise OAuthError("Salesforce returned an unexpected server address. Try again.")
    ids = SALESFORCE_ID_URL.search(data.get("id") or "")
    if not ids:
        raise OAuthError("Salesforce didn't say which org signed in. Try again.")
    org_id, user_id = ids.groups()
    # The org's name and who connected, for the Integrations page (best effort).
    org_name, username = "", ""
    headers = {"Authorization": f"Bearer {data['access_token']}"}
    base = f"{instance}/services/data/{config.SALESFORCE_API_VERSION}"
    try:
        org = await http.get(f"{base}/query", params={"q": "SELECT Name FROM Organization LIMIT 1"}, headers=headers)
        if org.status_code < 300:
            org_name = ((org.json().get("records") or [{}])[0]).get("Name") or ""
        me = await http.get(f"{base}/sobjects/User/{user_id}", params={"fields": "Name,Username"}, headers=headers)
        if me.status_code < 300:
            username = me.json().get("Username") or ""
    except (httpx.HTTPError, ValueError) as e:
        logger.info(f"Salesforce org lookup failed: {e!r}")
    settings = {"org_id": org_id, "user_id": user_id, "username": username, "instance_url": instance, "org_name": org_name}
    tokens = {"refresh_token": data["refresh_token"], "access_token": data["access_token"], "expires_at": time.time() + 3600 - 60}
    return tokens, settings, org_name or f"Salesforce org {org_id}"


async def _exchange_slack(http: httpx.AsyncClient, code: str) -> tuple[dict, dict, str]:
    client_id, client_secret = app_credentials("slack")
    resp = await http.post(SLACK_TOKEN, data={"client_id": client_id, "client_secret": client_secret, "code": code, "redirect_uri": redirect_uri("slack")})
    data = resp.json() if resp.content else {}
    if resp.status_code >= 300 or not data.get("ok") or not data.get("access_token"):
        logger.warning(f"Slack token exchange failed: {resp.status_code} {str(data.get('error') or data)[:200]}")
        raise OAuthError(f"Slack didn't accept the sign-in ({data.get('error', resp.status_code)}). Check the Slack app's redirect URL, then try again.")
    granted = set((data.get("scope") or "").split(","))
    missing = [s for s in PROVIDERS["slack"]["scopes"] if s not in granted]
    if any(s in missing for s in ("chat:write", "channels:read")):
        raise OAuthError("Slack didn't allow posting messages. Add VoicePilot again and allow everything it asks for.")
    team = data.get("team") or {}
    enterprise = data.get("enterprise") or {}
    team_id = team.get("id") or enterprise.get("id") or ""
    if not team_id:
        raise OAuthError("Slack didn't say which workspace VoicePilot was added to. Try again.")
    token = data["access_token"]
    team_url = ""
    look = await http.post(f"{SLACK_API}/auth.test", headers={"Authorization": f"Bearer {token}"})
    if look.status_code < 300 and look.content and look.json().get("ok"):
        team_url = (look.json().get("url") or "").rstrip("/")
    settings = {
        "team_id": team_id,
        "team_name": team.get("name") or enterprise.get("name") or "",
        "team_url": team_url if team_url.startswith("https://") else "",
        "enterprise_id": enterprise.get("id") or "",
        "bot_user_id": data.get("bot_user_id") or "",
        "app_id": data.get("app_id") or "",
        "installed_by": (data.get("authed_user") or {}).get("id") or "",
        "missing_scopes": missing,
    }
    if data.get("refresh_token"):  # token rotation is on for the Slack app
        tokens = {"access_token": token, "refresh_token": data["refresh_token"], "expires_at": time.time() + int(data.get("expires_in") or 43200) - 60}
    else:
        tokens = {"access_token": token, "expires_at": time.time() + NO_EXPIRY}
    return tokens, settings, settings["team_name"] or f"Slack workspace {team_id}"


async def exchange_code(provider: str, code: str, params: dict[str, str], nonce: str = "") -> tuple[dict, dict, str]:
    """Trade the sign-in code for tokens. Returns (tokens, settings, account label)."""
    app = PROVIDERS[provider]["app"]
    client_id, client_secret = app_credentials(app)
    async with httpx.AsyncClient(timeout=20) as http:
        if app == "calendly":
            return await _exchange_calendly(http, code, nonce)
        if app == "hubspot":
            return await _exchange_hubspot(http, code)
        if app == "salesforce":
            return await _exchange_salesforce(http, code, nonce)
        if app == "slack":
            return await _exchange_slack(http, code)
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


def _usable(stored: dict) -> bool:
    return bool(stored.get("access_token")) and stored.get("expires_at", 0) > time.time()


_refreshing: dict[str, asyncio.Lock] = {}


def _committed_secrets(integration_id: str) -> str | None:
    """The tokens as last committed (another call may have refreshed them meanwhile)."""
    with Session(engine) as fresh:
        row = fresh.get(Integration, integration_id)
        return row.secrets if row else None


async def access_token(db: Session, integration: Integration, *, force: bool = False) -> str:
    """A valid access token, refreshed when needed. Raises ReconnectNeeded if the grant is gone.
    force: the current token was just rejected (401), so get another one."""
    stored = crypto.decrypt(integration.secrets)
    if stored.get("static"):  # a pasted access token: nothing to refresh
        if force or not stored.get("access_token"):
            name = PROVIDERS[integration.provider]["name"]
            raise ReconnectNeeded(f"{name} stopped accepting the access token (the private app was deleted, or its token was rotated). Paste a new token.")
        return stored["access_token"]
    if not force and _usable(stored):
        return stored["access_token"]
    rejected = stored.get("access_token") if force else None
    # One refresh at a time per connection: Calendly's and Salesforce's refresh tokens work only once, and two calls
    # refreshing together would lock the client out.
    async with _refreshing.setdefault(integration.id, asyncio.Lock()):
        latest = _committed_secrets(integration.id)
        if latest and latest != integration.secrets:
            integration.secrets = latest
            stored = crypto.decrypt(latest)
            if _usable(stored) and stored["access_token"] != rejected:
                return stored["access_token"]
        refresh = stored.get("refresh_token")
        if not refresh:
            raise ReconnectNeeded("Not connected. Connect again.")
        app = PROVIDERS[integration.provider]["app"]
        name = PROVIDERS[integration.provider]["name"]
        client_id, client_secret = app_credentials(app)
        async with httpx.AsyncClient(timeout=20) as http:
            if app == "calendly":
                resp = await http.post(CALENDLY_TOKEN, auth=(client_id, client_secret), data={"grant_type": "refresh_token", "refresh_token": refresh, "client_id": client_id})
            elif app == "hubspot":
                resp = await http.post(HUBSPOT_TOKEN, data={"grant_type": "refresh_token", "client_id": client_id, "client_secret": client_secret, "refresh_token": refresh})
            elif app == "salesforce":
                resp = await http.post(SALESFORCE_TOKEN, data={"grant_type": "refresh_token", "client_id": client_id, "client_secret": client_secret, "refresh_token": refresh})
            elif app == "slack":  # Slack answers 200 with {"ok": false, "error": ...} when it refuses
                resp = await http.post(SLACK_TOKEN, data={"grant_type": "refresh_token", "client_id": client_id, "client_secret": client_secret, "refresh_token": refresh})
            else:
                url = f"{integration.settings.get('accounts_server', ZOHO_ACCOUNTS)}/oauth/v2/token" if app == "zoho" else GOOGLE_TOKEN
                resp = await http.post(url, data={"grant_type": "refresh_token", "client_id": client_id, "client_secret": client_secret, "refresh_token": refresh})
        data = resp.json() if resp.content else {}
        if resp.status_code >= 500 or resp.status_code == 429:
            raise RuntimeError(f"{name} sign-in service is busy ({resp.status_code}). Try again shortly.")
        if resp.status_code >= 300 or "error" in data or not data.get("access_token"):
            raise ReconnectNeeded(f"{name} access was revoked or expired. Connect again.")
        _save_tokens(
            integration,
            {"access_token": data["access_token"], "refresh_token": data.get("refresh_token", ""), "expires_at": time.time() + int(data.get("expires_in") or 3600) - 60},
        )
        instance = (data.get("instance_url") or "").rstrip("/")
        if app == "salesforce" and SALESFORCE_INSTANCE_ALLOWED.match(instance) and instance != integration.settings.get("instance_url"):
            integration.settings = {**integration.settings, "instance_url": instance}  # the org moved to another server
        integration.updated_at = now()
        db.add(integration)
        db.commit()
        return data["access_token"]


async def revoke(integration: Integration) -> None:
    """Best effort: tell the provider to forget our access when the client disconnects."""
    stored = crypto.decrypt(integration.secrets)
    if PROVIDERS[integration.provider]["app"] == "slack":
        # Revoking the bot token removes VoicePilot from the workspace.
        if stored.get("access_token") and stored.get("expires_at", 0) > time.time():
            try:
                async with httpx.AsyncClient(timeout=10) as http:
                    await http.post(f"{SLACK_API}/auth.revoke", headers={"Authorization": f"Bearer {stored['access_token']}"})
            except httpx.HTTPError as e:
                logger.warning(f"Could not revoke the Slack token: {e}")
        return
    refresh = stored.get("refresh_token")
    if not refresh:
        return
    try:
        async with httpx.AsyncClient(timeout=10) as http:
            app = PROVIDERS[integration.provider]["app"]
            if app == "zoho":
                await http.post(f"{integration.settings.get('accounts_server', ZOHO_ACCOUNTS)}/oauth/v2/token/revoke", params={"token": refresh})
            elif app == "calendly":
                client_id, client_secret = app_credentials("calendly")
                await http.post(CALENDLY_REVOKE, data={"client_id": client_id, "client_secret": client_secret, "token": refresh})
            elif app == "hubspot":
                client_id, client_secret = app_credentials("hubspot")
                await http.post(f"{HUBSPOT_TOKEN}/revoke", data={"client_id": client_id, "client_secret": client_secret, "token": refresh, "token_type_hint": "refresh_token"})
            elif app == "salesforce":
                await http.post(f"{SALESFORCE_LOGIN}/services/oauth2/revoke", data={"token": refresh})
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
