"""Steam mobile confirmation support for market listings.

Market sell listings need a mobile confirmation. Two ways to satisfy it:

  - Manual: create the listing, then approve it in the Steam mobile app
    (Confirmations screen). Needs no secret. Always available.

  - Automatic: with your authenticator's identity_secret, the app can list
    and confirm the pending confirmations itself. The secret lives in a
    local .steamguard file — same trust level as .steamcookies, which
    already grants full account access, so this is not a new exposure. It
    can't be hashed (the app has to use it to sign each confirmation) and
    unattended use means the app must read it back, so this is local-file
    protection, not true encryption against someone who has both the file
    and this code.

Getting the secret requires setting up the authenticator via Steam Desktop
Authenticator (SDA) or extracting a maFile; the stock Steam app never
exposes it.
"""
import base64
import json
import os
import time
from pathlib import Path
from urllib.parse import unquote

import requests

from steam import guard as _guard

SECRET_FILE = ".steamguard"

MOBILECONF = "https://steamcommunity.com/mobileconf"
# Steam renamed the confirmation tags across app versions; try the modern
# react-flow value first, fall back to the older one.
LIST_TAGS = ("conf", "list")
ACCEPT_TAGS = ("conf", "allow")


def load_secret():
    """Return {identity_secret, steamid, device_id} or None."""
    if not os.path.exists(SECRET_FILE):
        return None
    try:
        with open(SECRET_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if data.get("identity_secret") and data.get("steamid"):
            data.setdefault("device_id", _guard.generate_device_id(int(data["steamid"])))
            return data
    except Exception:
        return None
    return None


def save_secret(identity_secret, steamid):
    identity_secret = (identity_secret or "").strip()
    steamid = str(steamid or "").strip()
    if not identity_secret or not steamid.isdigit():
        raise ValueError("Need the identity_secret and your numeric SteamID64.")
    data = {"identity_secret": identity_secret, "steamid": steamid,
            "device_id": _guard.generate_device_id(int(steamid))}
    with open(SECRET_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f)
    try:
        os.chmod(SECRET_FILE, 0o600)
    except Exception:
        pass
    return True


def clear_secret():
    try:
        os.remove(SECRET_FILE)
        return True
    except FileNotFoundError:
        return False


def has_secret():
    return load_secret() is not None


def _params(secret, tag):
    ts = int(time.time())
    key = _guard.generate_confirmation_key(
        base64.b64decode(secret["identity_secret"], validate=True), tag, ts)
    return {"p": secret["device_id"], "a": secret["steamid"],
            "k": base64.b64encode(key).decode("ascii"), "t": ts, "m": "react"}


def _cli_mobile_session(session, secret):
    """Read the matching CLI account without copying its access token to app settings."""
    root = os.environ.get("APPDATA")
    if not root:
        return None
    steamid = secret["steamid"]
    if not any(cookie.name == "steamLoginSecure"
               and unquote(cookie.value or "").split("||", 1)[0] == steamid
               for cookie in session.cookies):
        return None
    for path in (Path(root) / "steamguard-cli" / "maFiles").glob("*.maFile"):
        try:
            account = json.loads(path.read_text(encoding="utf-8-sig"))
            if (str(account.get("steam_id")) != steamid
                    or account.get("identity_secret") != secret["identity_secret"]):
                continue
            token = (account.get("tokens") or {}).get("access_token")
            device_id = account.get("device_id")
            if token and device_id:
                return device_id, {
                    "steamid": steamid, "dob": "",
                    "steamLoginSecure": steamid + "||" + token,
                }
        except (OSError, ValueError, AttributeError):
            continue
    return None


def _confirmation_request(session, secret, endpoint, tag, **fields):
    cli = _cli_mobile_session(session, secret)
    signed = dict(secret, device_id=cli[0]) if cli else secret
    params = {**_params(signed, tag), "tag": tag, **fields}
    options = {"params": params, "allow_redirects": False, "timeout": 30}
    try:
        if cli:
            return requests.get(f"{MOBILECONF}/{endpoint}", cookies=cli[1], **options).json()
        return session.get(f"{MOBILECONF}/{endpoint}", **options).json()
    except ValueError:
        raise RuntimeError("Steam did not return confirmation data.") from None
    except requests.RequestException:
        raise RuntimeError("Could not contact Steam for confirmation.") from None


def fetch_confirmations(session):
    """List pending mobile confirmations. Read-only — safe to call anytime,
    which makes it the way to validate a freshly saved secret. Returns a list
    of {id, nonce, type, title, summary}."""
    secret = load_secret()
    if secret is None:
        raise RuntimeError("No identity_secret saved — add it in Settings, or confirm on your phone.")
    last_err = ""
    for tag in LIST_TAGS:
        try:
            data = _confirmation_request(session, secret, "getlist", tag)
        except RuntimeError as error:
            last_err = str(error)
            continue
        if data.get("needauth") or data.get("needsauth"):
            raise RuntimeError("Steam needs a valid mobile session. Sign in again in Steam Guard CLI.")
        if data.get("success"):
            out = []
            for c in data.get("conf", []) or []:
                out.append({
                    "id": c.get("id"),
                    "nonce": c.get("nonce"),
                    "type": c.get("type"),
                    "title": (c.get("headline") or c.get("type_name") or "").strip(),
                    "summary": " ".join(c.get("summary", []) or []).strip(),
                    "creator_id": c.get("creator_id"),
                })
            return out
        last_err = data.get("message") or "Steam rejected the confirmation request."
    raise RuntimeError(last_err or "Could not fetch confirmations.")


def accept_confirmation(session, conf_id, nonce):
    """Approve a single pending confirmation."""
    secret = load_secret()
    if secret is None:
        raise RuntimeError("No identity_secret saved.")
    last_err = ""
    for tag in ACCEPT_TAGS:
        try:
            data = _confirmation_request(
                session, secret, "ajaxop", tag, op="allow", cid=conf_id, ck=nonce)
        except RuntimeError as error:
            last_err = str(error)
            continue
        if data.get("needauth") or data.get("needsauth"):
            raise RuntimeError("Steam needs a valid mobile session. Sign in again in Steam Guard CLI.")
        if data.get("success"):
            return True
        last_err = data.get("message") or "Steam rejected the confirmation."
    raise RuntimeError(last_err or "Could not accept confirmation.")


def accept_new_market_confirmations(session, existing_ids, expected_count):
    """Approve a new Market batch only when its confirmation count matches."""
    if expected_count <= 0:
        return 0
    confs = [c for c in fetch_confirmations(session)
             if c["id"] and c["nonce"] and c["id"] not in existing_ids
             and str(c["type"]) in ("3", "MarketListing", "market")]
    if len(confs) != expected_count:
        raise RuntimeError("New Market confirmations did not match this batch. Review them in Steam Guard.")
    for c in confs:
        accept_confirmation(session, c["id"], c["nonce"])
        time.sleep(0.5)
    return len(confs)
