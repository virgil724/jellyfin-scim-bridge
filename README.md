# jellyfin-scim-bridge

> Written by Claude (Anthropic's AI assistant) for virgil724's homelab, reviewed and published
> by them. Experimental: it has been run against one real Jellyfin 12.3 server and has a test
> suite, but no wider use yet.

A small SCIM 2.0 service provider that lets [Pocket ID](https://github.com/pocket-id/pocket-id)
manage Jellyfin accounts for people who log in through the
[K0lin SSO plugin](https://github.com/K0lin/jellyfin-plugin-sso).

Without it, the SSO plugin creates an account the first time someone logs in, and nothing ever
removes it: take a person out of Pocket ID and their Jellyfin account, and every TV or phone
app they signed in with Quick Connect, keep working. With the bridge, Pocket ID's user list
(usually one group) is the source of truth:

| In Pocket ID | In Jellyfin |
|---|---|
| user added to the client (or its allowed group) | account created, named after the email, SSO-only |
| user already has a Jellyfin SSO account with that email | that account is adopted |
| user disabled, or removed from the group / client | account **disabled** (Jellyfin then rejects its tokens and drops its devices) |
| user enabled again or re-added | account re-enabled, watch history intact |
| email changed | account renamed, the plugin's link for the old email removed |

One Python file, standard library only, no dependencies.

## Rules it keeps

- **Only accounts it created or adopted are listed or changed.** Pocket ID deletes every listed
  user it does not know, so local accounts must never show up in the list.
- **Never touches administrators or password accounts.** Adoption only happens when the existing
  account already uses the SSO plugin's auth provider; anything else gets `409`.
- **Never deletes.** Removal disables the account.
- New accounts get the SSO plugin's auth provider and a random 64-character password, so the
  ordinary login form can never succeed (the same thing the plugin does for its own accounts).
- Pocket ID authenticates with a bearer token, compared in constant time.

## Requirements

- Jellyfin 12 (tested on 12.3.0) with an admin API key (Dashboard → API Keys).
- K0lin SSO plugin 5.1.x with the Pocket ID provider set to `DefaultUsernameClaim: email`.
  The bridge names accounts after the email, so the plugin must too, or logins will not land
  on the accounts the bridge manages.
- Pocket ID with SCIM support (tested on v2.19.3).
- Python 3.11+ to run it directly, or the container image.

## Configuration

| Variable | Required | Meaning |
|---|---|---|
| `JELLYFIN_URL` | yes | e.g. `http://jellyfin:8096` |
| `JELLYFIN_API_KEY` | yes | Jellyfin admin API key |
| `SCIM_TOKEN` | yes | bearer token Pocket ID sends; generate a long random one |
| `STATE_FILE` | no | default `/state/state.json`; keep it on a volume |
| `PORT` | no | default `8080` |
| `JELLYFIN_SSO_PROVIDER_ID` | no | default `Jellyfin.Plugin.SSO_Auth.Api.SSOController` |

The state file maps Jellyfin user ids to Pocket ID ids. If it is lost, the next sync shows an
empty list, Pocket ID creates every user again, and the bridge adopts the existing accounts by
email. Users removed while the state was missing are not disabled, so keep it on a volume.

## Running

```sh
docker run -d --name jellyfin-scim -p 8080:8080 -v jellyfin-scim:/state \
  -e JELLYFIN_URL=http://jellyfin:8096 -e JELLYFIN_API_KEY=... -e SCIM_TOKEN=... \
  ghcr.io/virgil724/jellyfin-scim-bridge:main
```

Kubernetes: see [`deploy/kubernetes/jellyfin-scim.yaml`](deploy/kubernetes/jellyfin-scim.yaml)
(Deployment, PVC, Service, and a NetworkPolicy that only lets Pocket ID in).

The bridge serves plain HTTP. Keep it on an internal network next to Pocket ID; do not expose
it publicly.

## Pocket ID setup

1. Create a user group, e.g. `jellyfin`, and restrict the Jellyfin OIDC client to it.
   Only users of allowed groups are synced; taking someone out of the group disables them.
2. In the client's SCIM section set the endpoint to `http://<bridge>:8080/scim/v2` and the token.
3. Press sync once and check the bridge log. Pocket ID then syncs five minutes after each change
   and every hour.

## Security notes

The bridge trusts the email Pocket ID sends, and so does the SSO plugin at login (it finds
existing accounts by name). Pocket ID does not verify emails by default. Someone who can choose
their own email, through a signup token or by editing their account, can claim another person's
address and with it their Jellyfin account. Before letting users sign up or edit their profile:

- set **email verification to required** (needs SMTP). Unverified accounts cannot be used,
  unverified signups are deleted after their deadline, and email changes must be confirmed;
- do **not** put the Jellyfin group on signup tokens. Add people to it after they have verified.
  Pocket ID syncs unverified users too.

## Limitations

- Groups are accepted and stored only so the sync succeeds; they do not map to anything in
  Jellyfin (no admin-by-group yet).
- No `PATCH`, filtering or `ServiceProviderConfig`: Pocket ID's client does not use them.
- Single-threaded on purpose (no locking needed). Fine for a household, not for thousands of users.
- `/healthz` is unauthenticated and returns only `{"ok": true}`.

## Development

```sh
python -m unittest discover -s tests -v
```

The tests run the bridge's HTTP server against an in-process fake Jellyfin.

## License

MIT
