#!/usr/bin/env python3
"""SCIM 2.0 service provider that maps Pocket ID users onto Jellyfin accounts.

Pocket ID (the SCIM client) pushes the users of its Jellyfin OIDC client here, and the
accounts are used through the Jellyfin SSO plugin (K0lin/jellyfin-plugin-sso). See
README.md. Rules:
  - A Jellyfin account is named after the user's primary email (the SSO plugin's
    username claim), so SSO logins land on the account created or adopted here.
  - Only accounts listed in the state file are ever touched. Pocket ID deletes every
    listed user it does not know, so local accounts must never be listed.
  - Administrators and password (non-SSO) accounts are never adopted or changed.
  - Removing or deactivating a user disables the account. Jellyfin then rejects its
    tokens and drops its devices (checked on Jellyfin 12.3). Nothing is deleted, so watch
    history survives a re-add.
Single-threaded on purpose: every request runs alone, so state needs no locking.
"""
import datetime
import hmac
import json
import logging
import os
import secrets
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer

JF_URL = os.environ["JELLYFIN_URL"].rstrip("/")
JF_KEY = os.environ["JELLYFIN_API_KEY"]
TOKEN = os.environ["SCIM_TOKEN"]
STATE_FILE = os.environ.get("STATE_FILE", "/state/state.json")
PORT = int(os.environ.get("PORT", "8080"))

PREFIX = "/scim/v2"
# AuthenticationProviderId the SSO plugin gives its accounts
SSO_PROVIDER = os.environ.get("JELLYFIN_SSO_PROVIDER_ID", "Jellyfin.Plugin.SSO_Auth.Api.SSOController")
USER_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:User"
GROUP_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:Group"
LIST_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:ListResponse"
ERROR_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:Error"
CONTENT_TYPE = "application/scim+json"

log = logging.getLogger("scim")


class ScimError(Exception):
    def __init__(self, status, detail):
        super().__init__(detail)
        self.status = status
        self.detail = detail


def now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------- state ----------

def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            state = json.load(f)
    except FileNotFoundError:
        state = {}
    state.setdefault("users", {})
    state.setdefault("groups", {})
    return state


def save_state(state):
    directory = os.path.dirname(STATE_FILE) or "."
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".state-")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=1, sort_keys=True)
    os.replace(tmp, STATE_FILE)


# ---------- Jellyfin API ----------

def jf(method, path, body=None, query=None):
    url = JF_URL + path
    if query:
        url += "?" + urllib.parse.urlencode(query)
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": f'MediaBrowser Token="{JF_KEY}"',
        "Content-Type": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        detail = e.read()[:300].decode(errors="replace")
        raise ScimError(502, f"jellyfin {method} {path}: {e.code} {detail}") from e
    return json.loads(raw) if raw else None


def jf_user(user_id):
    return jf("GET", f"/Users/{user_id}")


def jf_users():
    users = jf("GET", "/Users")
    if not isinstance(users, list):
        raise ScimError(502, "jellyfin GET /Users returned unexpected response")
    return users


def jf_user_by_name(name):
    for u in jf_users():
        if u["Name"].lower() == name:
            return u
    return None


def set_policy(user, **changes):
    policy = user["Policy"]
    if all(policy.get(k) == v for k, v in changes.items()):
        return
    policy.update(changes)
    jf("POST", f"/Users/{user['Id']}/Policy", policy)


def unlink_sso(user_id, name):
    """Remove the SSO plugin's name -> account links for an old name."""
    configs = jf("GET", "/sso/OID/Get") or {}
    for provider, cfg in configs.items():
        links = cfg.get("CanonicalLinks") or {}
        if links.get(name) == user_id:
            del links[name]
            jf("POST", f"/sso/OID/Add/{urllib.parse.quote(provider)}", cfg)
            log.info("removed %s link %s -> %s", provider, name, user_id)


# ---------- users ----------

def primary_email(body):
    emails = body.get("emails") or []
    chosen = next((e for e in emails if e.get("primary")), emails[0] if emails else None)
    value = (chosen or {}).get("value", "").strip().lower()
    if not value:
        raise ScimError(400, f"user {body.get('userName')!r} has no email")
    return value


def is_protected(user):
    policy = user["Policy"]
    return policy.get("IsAdministrator") or policy.get("AuthenticationProviderId") != SSO_PROVIDER


def user_resource(user, rec):
    return {
        "schemas": [USER_SCHEMA],
        "id": user["Id"],
        "externalId": rec["externalId"],
        "userName": user["Name"],
        "displayName": user["Name"],
        "active": not user["Policy"].get("IsDisabled"),
        "emails": [{"value": user["Name"], "primary": True}],
        "meta": {
            "resourceType": "User",
            "created": rec["created"],
            "lastModified": rec["lastModified"],
            "location": f"{PREFIX}/Users/{user['Id']}",
        },
    }


def apply_user(user, body):
    """Bring an adopted account in line with the SCIM payload: name and active flag."""
    if is_protected(user):
        raise ScimError(409, f"{user['Name']} is an administrator or password account")
    email = primary_email(body)
    old_name = user["Name"]
    if email != old_name.lower():
        other = jf_user_by_name(email)
        if other and other["Id"] != user["Id"]:
            raise ScimError(409, f"another account is already named {email}")
        user["Name"] = email
        jf("POST", "/Users", user, query={"userId": user["Id"]})
        unlink_sso(user["Id"], old_name)
        log.info("renamed %s -> %s", old_name, email)
    active = body.get("active", True) is not False
    was_disabled = user["Policy"].get("IsDisabled")
    set_policy(user, IsDisabled=not active)
    if not active and not was_disabled:
        log.info("disabled %s", email)
    elif active and was_disabled:
        log.info("enabled %s", email)
    return jf_user(user["Id"])


def create_user(state, body):
    external_id = body.get("externalId") or ""
    email = primary_email(body)
    for user_id, rec in state["users"].items():
        if external_id and rec["externalId"] == external_id:
            user = jf_user(user_id)
            if user:
                return 200, user_resource(apply_user(user, body), touch(rec))
    user = jf_user_by_name(email)
    if user:
        if is_protected(user):
            raise ScimError(409, f"{email} exists as an administrator or password account")
        if user["Id"] in state["users"]:
            raise ScimError(409, f"{email} is already linked to another Pocket ID user")
        log.info("adopted %s (%s)", email, user["Id"])
    else:
        # Random password plus the SSO provider: the ordinary login form can never succeed.
        user = jf("POST", "/Users/New", {"Name": email, "Password": secrets.token_urlsafe(48)})
        user = jf_user(user["Id"])
        set_policy(user, AuthenticationProviderId=SSO_PROVIDER, EnableAllFolders=True, EnabledFolders=[])
        user = jf_user(user["Id"])
        log.info("created %s (%s)", email, user["Id"])
    rec = {"externalId": external_id, "created": now(), "lastModified": now()}
    user = apply_user(user, body)
    state["users"][user["Id"]] = rec
    return 201, user_resource(user, rec)


def touch(rec):
    rec["lastModified"] = now()
    return rec


def managed_user(state, user_id):
    rec = state["users"].get(user_id)
    user = jf_user(user_id) if rec else None
    if not user:
        state["users"].pop(user_id, None)
        raise ScimError(404, f"user {user_id} not found")
    return user, rec


def delete_user(state, user_id):
    user, _ = managed_user(state, user_id)
    if not is_protected(user):
        set_policy(user, IsDisabled=True)
        log.info("removed %s (disabled, kept)", user["Name"])
    del state["users"][user_id]


# ---------- groups (stored only; Jellyfin has no groups) ----------

def group_resource(group_id, rec):
    return {
        "schemas": [GROUP_SCHEMA],
        "id": group_id,
        "externalId": rec["externalId"],
        "displayName": rec["displayName"],
        "members": [{"value": m} for m in rec["members"]],
        "meta": {
            "resourceType": "Group",
            "created": rec["created"],
            "lastModified": rec["lastModified"],
            "location": f"{PREFIX}/Groups/{group_id}",
        },
    }


def store_group(rec, body):
    rec["displayName"] = body.get("displayName", "")
    rec["members"] = [m["value"] for m in body.get("members") or [] if m.get("value")]
    rec["lastModified"] = now()
    return rec


# ---------- HTTP ----------

def list_response(resources):
    return {"schemas": [LIST_SCHEMA], "totalResults": len(resources), "startIndex": 1,
            "itemsPerPage": len(resources), "Resources": resources}


def route(method, parts, body):
    """parts: path segments after /scim/v2. Returns (status, payload)."""
    state = load_state()
    kind = parts[0] if parts else ""
    rid = parts[1] if len(parts) > 1 else None
    if kind == "Users":
        if method == "GET" and rid is None:
            resources = []
            if state["users"]:
                users_by_id = {u["Id"]: u for u in jf_users()}
                for user_id in list(state["users"]):
                    user = users_by_id.get(user_id)
                    if user:
                        resources.append(user_resource(user, state["users"][user_id]))
                    else:
                        del state["users"][user_id]
            result = 200, list_response(resources)
        elif method == "GET":
            user, rec = managed_user(state, rid)
            result = 200, user_resource(user, rec)
        elif method == "POST" and rid is None:
            result = create_user(state, body)
        elif method == "PUT" and rid:
            user, rec = managed_user(state, rid)
            if body.get("externalId"):
                rec["externalId"] = body["externalId"]
            result = 200, user_resource(apply_user(user, body), touch(rec))
        elif method == "DELETE" and rid:
            delete_user(state, rid)
            result = 204, None
        else:
            raise ScimError(405, f"{method} not supported")
    elif kind == "Groups":
        groups = state["groups"]
        if method == "GET" and rid is None:
            result = 200, list_response([group_resource(g, r) for g, r in groups.items()])
        elif method == "GET":
            if rid not in groups:
                raise ScimError(404, f"group {rid} not found")
            result = 200, group_resource(rid, groups[rid])
        elif method == "POST" and rid is None:
            existing = next((g for g, r in groups.items() if r["externalId"] == body.get("externalId")), None)
            group_id = existing or uuid.uuid4().hex
            rec = groups.setdefault(group_id, {"externalId": body.get("externalId", ""), "created": now()})
            result = (200 if existing else 201), group_resource(group_id, store_group(rec, body))
        elif method == "PUT" and rid:
            if rid not in groups:
                raise ScimError(404, f"group {rid} not found")
            result = 200, group_resource(rid, store_group(groups[rid], body))
        elif method == "DELETE" and rid:
            if groups.pop(rid, None) is None:
                raise ScimError(404, f"group {rid} not found")
            result = 204, None
        else:
            raise ScimError(405, f"{method} not supported")
    else:
        raise ScimError(404, f"unknown resource {kind!r}")
    save_state(state)
    return result


class Handler(BaseHTTPRequestHandler):
    server_version = "jellyfin-scim"

    def handle_any(self):
        path = urllib.parse.urlsplit(self.path).path.rstrip("/")
        if path == "/healthz" and self.command == "GET":
            return self.send(200, {"ok": True}, "application/json")
        auth = self.headers.get("Authorization", "")
        if not hmac.compare_digest(auth.encode(), f"Bearer {TOKEN}".encode()):
            return self.send(401, error(401, "invalid token"))
        if path != PREFIX and not path.startswith(PREFIX + "/"):
            return self.send(404, error(404, "not found"))
        parts = [urllib.parse.unquote(p) for p in path[len(PREFIX):].split("/") if p]
        try:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length)) if length else {}
            status, payload = route(self.command, parts, body)
        except ScimError as e:
            log.warning("%s %s -> %d %s", self.command, path, e.status, e.detail)
            return self.send(e.status, error(e.status, e.detail))
        except Exception as e:  # keep serving; report the failure to Pocket ID
            log.exception("%s %s failed", self.command, path)
            return self.send(500, error(500, str(e)))
        self.send(status, payload)

    do_GET = do_POST = do_PUT = do_DELETE = handle_any

    def send(self, status, payload, content_type=CONTENT_TYPE):
        data = json.dumps(payload).encode() if payload is not None else b""
        self.send_response(status)
        if data:
            self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt, *args):
        if not self.path.startswith("/healthz"):
            log.info("%s %s", self.address_string(), fmt % args)


def error(status, detail):
    return {"schemas": [ERROR_SCHEMA], "status": str(status), "detail": detail}


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    log.info("listening on :%d, jellyfin %s, state %s", PORT, JF_URL, STATE_FILE)
    HTTPServer(("", PORT), Handler).serve_forever()
