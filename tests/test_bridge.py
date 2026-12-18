"""End-to-end tests: the bridge's HTTP server against an in-process fake Jellyfin.

Run with: python -m unittest discover -s tests
"""
import json
import os
import re
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer

SSO = "Jellyfin.Plugin.SSO_Auth.Api.SSOController"
DEFAULT = "Jellyfin.Server.Implementations.Users.DefaultAuthenticationProvider"
API_KEY = "jellyfin-test-key"
TOKEN = "scim-test-token"


class FakeJellyfin:
    """Just the Jellyfin and SSO-plugin endpoints the bridge calls."""

    def __init__(self):
        self.users = {}
        self.passwords = {}
        self.sso = {"pocketid": {"CanonicalLinks": {}, "OidClientId": "x"}}
        self.requests = []
        self.users_list_response = None

    def add(self, name, admin=False, provider=SSO, disabled=False):
        uid = uuid.uuid4().hex
        self.users[uid] = {"Id": uid, "Name": name, "Policy": {
            "IsAdministrator": admin, "IsDisabled": disabled, "AuthenticationProviderId": provider,
            "EnableAllFolders": False, "EnabledFolders": []}}
        return uid

    def handle(self, method, path, query, body):
        self.requests.append((method, path))
        if method == "GET" and path == "/Users":
            if self.users_list_response is not None:
                return self.users_list_response
            return 200, list(self.users.values())
        if method == "POST" and path == "/Users/New":
            uid = self.add(body["Name"], provider=DEFAULT)
            self.passwords[uid] = body.get("Password", "")
            return 200, self.users[uid]
        if method == "POST" and path == "/Users":
            self.users[query["userId"]]["Name"] = body["Name"]
            return 204, None
        m = re.fullmatch(r"/Users/(\w+)(/Policy)?", path)
        if m:
            user = self.users.get(m.group(1))
            if not user:
                return 404, None
            if method == "GET" and not m.group(2):
                return 200, user
            if method == "POST" and m.group(2):
                user["Policy"] = body
                return 204, None
        if method == "GET" and path == "/sso/OID/Get":
            return 200, self.sso
        m = re.fullmatch(r"/sso/OID/Add/(\w+)", path)
        if method == "POST" and m:
            self.sso[m.group(1)] = body
            return 200, None
        return 404, None


def serve(handler_cls):
    server = HTTPServer(("127.0.0.1", 0), handler_cls)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


FAKE = FakeJellyfin()


class FakeHandler(BaseHTTPRequestHandler):
    def respond(self):
        assert self.headers["Authorization"] == f'MediaBrowser Token="{API_KEY}"'
        url = urllib.parse.urlsplit(self.path)
        query = dict(urllib.parse.parse_qsl(url.query))
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length)) if length else None
        status, payload = FAKE.handle(self.command, url.path, query, body)
        data = json.dumps(payload).encode() if payload is not None else b""
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = do_DELETE = respond

    def log_message(self, *args):
        pass


JF_SERVER = serve(FakeHandler)
STATE_DIR = tempfile.mkdtemp()
os.environ.update({
    "JELLYFIN_URL": f"http://127.0.0.1:{JF_SERVER.server_port}",
    "JELLYFIN_API_KEY": API_KEY,
    "SCIM_TOKEN": TOKEN,
    "STATE_FILE": os.path.join(STATE_DIR, "state.json"),
})
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import jellyfin_scim  # noqa: E402

jellyfin_scim.log.disabled = True
BRIDGE = serve(jellyfin_scim.Handler)
BASE = f"http://127.0.0.1:{BRIDGE.server_port}/scim/v2"


def call(method, path, body=None, token=TOKEN):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/scim+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(BASE + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req) as resp:
            raw = resp.read()
            return resp.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        raw = e.read()
        return e.code, json.loads(raw) if raw else None


def scim_user(external_id, email, active=True):
    return {"schemas": ["urn:ietf:params:scim:schemas:core:2.0:User"], "externalId": external_id,
            "userName": email.split("@")[0], "active": active,
            "emails": [{"value": email, "primary": True}]}


class BridgeTest(unittest.TestCase):
    def setUp(self):
        FAKE.__init__()
        try:
            os.remove(os.environ["STATE_FILE"])
        except FileNotFoundError:
            pass
        self.admin = FAKE.add("admin", admin=True, provider=DEFAULT)

    def test_rejects_missing_or_wrong_token(self):
        self.assertEqual(call("GET", "/Users", token=None)[0], 401)
        self.assertEqual(call("GET", "/Users", token="wrong")[0], 401)

    def test_create_makes_sso_only_account(self):
        status, user = call("POST", "/Users", scim_user("pid-1", "New.User@Example.org"))
        self.assertEqual(status, 201)
        jf = FAKE.users[user["id"]]
        self.assertEqual(jf["Name"], "new.user@example.org")
        self.assertEqual(jf["Policy"]["AuthenticationProviderId"], SSO)
        self.assertTrue(jf["Policy"]["EnableAllFolders"])
        self.assertGreaterEqual(len(FAKE.passwords[user["id"]]), 32)
        self.assertEqual(user["externalId"], "pid-1")
        self.assertTrue(user["meta"]["lastModified"].endswith("Z"))

    def test_create_is_idempotent(self):
        _, first = call("POST", "/Users", scim_user("pid-1", "a@example.org"))
        status, again = call("POST", "/Users", scim_user("pid-1", "a@example.org"))
        self.assertEqual(status, 200)
        self.assertEqual(first["id"], again["id"])
        self.assertEqual(len(FAKE.users), 2)

    def test_adopts_existing_sso_account_by_email(self):
        uid = FAKE.add("friend@example.org")
        status, user = call("POST", "/Users", scim_user("pid-2", "Friend@example.org"))
        self.assertEqual(status, 201)
        self.assertEqual(user["id"], uid)
        self.assertEqual(len(FAKE.users), 2)

    def test_never_adopts_admin_or_password_accounts(self):
        local = FAKE.add("local@example.org", provider=DEFAULT)
        for name, uid in (("admin", self.admin), ("local@example.org", local)):
            before = json.dumps(FAKE.users[uid], sort_keys=True)
            status, _ = call("POST", "/Users", scim_user("evil", name))
            self.assertEqual(status, 409)
            self.assertEqual(json.dumps(FAKE.users[uid], sort_keys=True), before)
        self.assertEqual(call("GET", "/Users")[1]["totalResults"], 0)

    def test_deactivate_and_reactivate(self):
        _, user = call("POST", "/Users", scim_user("pid-1", "a@example.org"))
        status, out = call("PUT", f"/Users/{user['id']}", scim_user("pid-1", "a@example.org", active=False))
        self.assertEqual(status, 200)
        self.assertFalse(out["active"])
        self.assertTrue(FAKE.users[user["id"]]["Policy"]["IsDisabled"])
        _, out = call("PUT", f"/Users/{user['id']}", scim_user("pid-1", "a@example.org"))
        self.assertTrue(out["active"])
        self.assertFalse(FAKE.users[user["id"]]["Policy"]["IsDisabled"])

    def test_email_change_renames_and_drops_old_sso_link(self):
        _, user = call("POST", "/Users", scim_user("pid-1", "old@example.org"))
        FAKE.sso["pocketid"]["CanonicalLinks"]["old@example.org"] = user["id"]
        _, out = call("PUT", f"/Users/{user['id']}", scim_user("pid-1", "new@example.org"))
        self.assertEqual(out["userName"], "new@example.org")
        self.assertEqual(FAKE.users[user["id"]]["Name"], "new@example.org")
        self.assertNotIn("old@example.org", FAKE.sso["pocketid"]["CanonicalLinks"])

    def test_email_change_onto_another_account_is_refused(self):
        FAKE.add("taken@example.org")
        _, user = call("POST", "/Users", scim_user("pid-1", "a@example.org"))
        status, _ = call("PUT", f"/Users/{user['id']}", scim_user("pid-1", "taken@example.org"))
        self.assertEqual(status, 409)
        self.assertEqual(FAKE.users[user["id"]]["Name"], "a@example.org")

    def test_delete_disables_but_keeps_the_account(self):
        _, user = call("POST", "/Users", scim_user("pid-1", "a@example.org"))
        self.assertEqual(call("DELETE", f"/Users/{user['id']}")[0], 204)
        self.assertIn(user["id"], FAKE.users)
        self.assertTrue(FAKE.users[user["id"]]["Policy"]["IsDisabled"])
        self.assertEqual(call("GET", "/Users")[1]["totalResults"], 0)
        self.assertEqual(call("DELETE", f"/Users/{user['id']}")[0], 404)
        # added back later: adopted again and re-enabled
        status, again = call("POST", "/Users", scim_user("pid-1", "a@example.org"))
        self.assertEqual((status, again["id"]), (201, user["id"]))
        self.assertFalse(FAKE.users[user["id"]]["Policy"]["IsDisabled"])

    def test_list_shows_only_managed_accounts(self):
        FAKE.add("unmanaged@example.org")
        _, user = call("POST", "/Users", scim_user("pid-1", "a@example.org"))
        _, listing = call("GET", "/Users?startIndex=1&count=1000")
        self.assertEqual([r["id"] for r in listing["Resources"]], [user["id"]])
        del FAKE.users[user["id"]]  # removed in Jellyfin by hand
        self.assertEqual(call("GET", "/Users")[1]["totalResults"], 0)

    def test_list_skips_jellyfin_when_no_managed_users(self):
        FAKE.add("unmanaged@example.org")
        FAKE.requests.clear()
        status, listing = call("GET", "/Users")
        self.assertEqual(status, 200)
        self.assertEqual(listing, {
            "schemas": [jellyfin_scim.LIST_SCHEMA],
            "totalResults": 0,
            "startIndex": 1,
            "itemsPerPage": 0,
            "Resources": [],
        })
        self.assertEqual(FAKE.requests, [])

    def test_list_batches_jellyfin_lookup_and_prunes_stale_users(self):
        FAKE.add("unmanaged@example.org")
        _, u1 = call("POST", "/Users", scim_user("pid-1", "a@example.org"))
        _, u2 = call("POST", "/Users", scim_user("pid-2", "b@example.org", active=False))
        _, u3 = call("POST", "/Users", scim_user("pid-3", "c@example.org"))

        FAKE.requests.clear()
        status, listing = call("GET", "/Users")
        self.assertEqual(status, 200)
        self.assertEqual(FAKE.requests, [("GET", "/Users")])
        self.assertEqual(listing["schemas"], [jellyfin_scim.LIST_SCHEMA])
        self.assertEqual(listing["totalResults"], 3)
        self.assertEqual(listing["startIndex"], 1)
        self.assertEqual(listing["itemsPerPage"], 3)
        self.assertEqual(
            [(r["id"], r["externalId"], r["userName"], r["active"]) for r in listing["Resources"]],
            sorted([
                (u1["id"], "pid-1", "a@example.org", True),
                (u2["id"], "pid-2", "b@example.org", False),
                (u3["id"], "pid-3", "c@example.org", True),
            ]),
        )

        # Delete one managed user directly in Jellyfin and verify single-call pruning
        del FAKE.users[u2["id"]]
        FAKE.requests.clear()
        status, listing = call("GET", "/Users")
        self.assertEqual(status, 200)
        self.assertEqual(FAKE.requests, [("GET", "/Users")])
        self.assertEqual([r["id"] for r in listing["Resources"]], sorted([u1["id"], u3["id"]]))
        with open(os.environ["STATE_FILE"], encoding="utf-8") as f:
            saved = json.load(f)
        self.assertEqual(set(saved["users"]), {u1["id"], u3["id"]})

    def test_list_does_not_wipe_state_on_unexpected_jellyfin_response(self):
        _, u1 = call("POST", "/Users", scim_user("pid-1", "a@example.org"))
        for bad_response in ((404, None), (200, {"not": "a list"})):
            FAKE.users_list_response = bad_response
            status, payload = call("GET", "/Users")
            self.assertEqual(status, 502)
            self.assertEqual(payload["status"], "502")
            with open(os.environ["STATE_FILE"], encoding="utf-8") as f:
                saved = json.load(f)
            self.assertIn(u1["id"], saved["users"])
        FAKE.users_list_response = None
        status, listing = call("GET", "/Users")
        self.assertEqual(status, 200)
        self.assertEqual([r["id"] for r in listing["Resources"]], [u1["id"]])

    def test_user_without_email_is_rejected(self):
        body = scim_user("pid-1", "a@example.org")
        body["emails"] = []
        self.assertEqual(call("POST", "/Users", body)[0], 400)

    def test_groups_are_stored(self):
        status, group = call("POST", "/Groups", {"externalId": "g1", "displayName": "jellyfin",
                                                 "members": [{"value": "u1"}]})
        self.assertEqual(status, 201)
        _, group2 = call("PUT", f"/Groups/{group['id']}", {"externalId": "g1", "displayName": "jf",
                                                           "members": []})
        self.assertEqual((group2["displayName"], group2["members"]), ("jf", []))
        self.assertEqual(call("GET", "/Groups")[1]["totalResults"], 1)
        self.assertEqual(call("DELETE", f"/Groups/{group['id']}")[0], 204)
        self.assertEqual(call("GET", "/Groups")[1]["totalResults"], 0)


if __name__ == "__main__":
    unittest.main()
