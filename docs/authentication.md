# Authentication

In production, Transfers authenticates agents through **ProConnect** (AgentConnect)
over OIDC. For local development there is no ProConnect instance, so the dev stack
ships a **local Keycloak** that plays the same role: the app runs the *real* OIDC
code flow, just against a self-hosted provider.

## Signing in locally

1. `docker compose up -d` (or `make bootstrap`) — this starts the `keycloak` service.
2. Open http://localhost:8980 and click **Sign in**.
3. Log in with one of the seeded test users:

   | Username / email        | Password |
   |-------------------------|----------|
   | `user1@example.local`   | `user1`  |
   | `user2@example.local`   | `user2`  |
   | `user3@example.local`   | `user3`  |

   `make superuser` creates two superusers for the Django admin at
   http://localhost:8981/admin: `admin@admin.local` / `admin`, and
   `user1@example.local` / `user1`.

That's it — you land back in the app, authenticated. Logout works the same way
(it clears both the Django session and the Keycloak SSO session).

**Keycloak admin console:** http://localhost:8902 — realm `master`, `admin` / `admin`.
This admin manages *Keycloak itself*; it is unrelated to the app's test users
(which live in the `transfers` realm). Both the admin credentials and the realm
are dev-only — see [Security note](#security-note).

## How it's wired

```text
 Browser ──Sign in──▶ /api/v1.0/authenticate/ (backend)
        ◀──302── redirect to Keycloak authorize  (http://localhost:8902/...)
 Browser ──login form──▶ Keycloak
        ◀──302── redirect to /api/v1.0/callback/?code=...  (backend)
 Backend ──exchange code──▶ Keycloak token/userinfo  (http://keycloak:8802/...)
        ── creates/updates the User, sets the session cookie ──▶ app
```

### The two-hostname split

The browser and the backend reach Keycloak on **different hostnames**:

- the **browser** is redirected to the authorize / logout endpoints on
  `http://localhost:8902` (the published host port);
- the **backend** calls the token / userinfo / JWKS endpoints on
  `http://keycloak:8802` (the in-network service name — `localhost:8902` is
  unreachable from inside the backend container).

To keep the two consistent, Keycloak is started with
`--hostname=http://localhost:8902`, so every URL and the `iss` claim it issues
are stamped with `localhost:8902` regardless of which host answered the request.
This split is configured in `env.d/development/backend.defaults`:

```bash
# browser-facing
OIDC_OP_AUTHORIZATION_ENDPOINT=http://localhost:8902/realms/transfers/protocol/openid-connect/auth
OIDC_OP_LOGOUT_ENDPOINT=http://localhost:8902/realms/transfers/protocol/openid-connect/logout
# backend-facing (in-network)
OIDC_OP_TOKEN_ENDPOINT=http://keycloak:8802/realms/transfers/protocol/openid-connect/token
OIDC_OP_USER_ENDPOINT=http://keycloak:8802/realms/transfers/protocol/openid-connect/userinfo
OIDC_OP_JWKS_ENDPOINT=http://keycloak:8802/realms/transfers/protocol/openid-connect/certs
```

> This is the same pattern as the S3 dev setup (`AWS_S3_DOMAIN_REPLACE`):
> internal service name for backend calls, `localhost` for the browser.

### The realm

The `transfers` realm — client `transfers` (confidential, secret
`transfers-dev-secret`) and the test users — is imported on startup from
[`src/keycloak/realm.json`](../src/keycloak/realm.json) via `--import-realm`.
The client allows redirects to `localhost:8980` (frontend) and `localhost:8981`
(the backend OIDC callback). Keycloak runs with `start-dev`, so its database is
an **ephemeral H2** that resets whenever the container is recreated — the realm
(and the admin) are re-imported each fresh start.

### Adding or editing users

Either edit `src/keycloak/realm.json` and recreate Keycloak
(`docker compose up -d --force-recreate keycloak`), or add them at runtime in the
admin console (realm `transfers`). Runtime changes are lost on the next recreate
since the H2 store is ephemeral — put anything you want to keep in `realm.json`.

## Switching to the real ProConnect

The dev OIDC config lives in the committed `env.d/development/backend.defaults`
and points at the local Keycloak. To target the real AgentConnect integration env
instead, uncomment the ProConnect block in your (git-ignored)
`env.d/development/backend.local` — it overrides the defaults and restores the
`fca.integ01.dev-agentconnect.fr` endpoints plus the real client id/secret.

## Security note

Everything here is **dev-only**: weak admin credentials, a committed dev client
secret, `sslRequired: none`, `start-dev`, and an ephemeral database. None of it
applies to production, where a real ProConnect/Keycloak deployment is configured
through environment variables (real endpoints, real secrets, persistent storage).

## Who can sign in

Two settings decide who can use an instance:

- `OIDC_CREATE_USER` creates an account at the first login. It defaults to
  `False`: then only accounts that already exist can sign in. A new instance
  must set it to `True`.
- `ENTITLEMENTS_BACKEND` decides at each login if the account can use the
  instance. The default `StaticEntitlementsBackend` allows every account. With
  ProConnect, every agent of the federation can then use the instance. To
  limit access, set `ENTITLEMENTS_BACKEND` to
  `core.entitlements.backends.deploycenter.DeployCenterEntitlementsBackend`.
  `ENTITLEMENTS_BACKEND_PARAMETERS` must then give `base_url`, `service_id`
  and `api_key`. DeployCenter also requires a `siret`: store the OIDC claim
  with `OIDC_STORE_CLAIMS=siret`. Use `claim_defaults` only for local
  development: it gives the same `siret` to every user without the claim.

To stop new sign-ups on an instance in use, set `OIDC_CREATE_USER` back to
`False`. A refused first login goes to `/errors?reason=not_provisioned`, and
the backend logs a warning.

## Troubleshooting

- **"Invalid redirect uri"** on login/logout → the URL isn't in the client's
  `redirectUris` / `post.logout.redirect.uris` in `realm.json`. Both
  `localhost:8980/*` and `localhost:8981/*` must be allowed.
- **"Invalid parameter: id_token_hint"** on logout → you recreated Keycloak while
  a session held an id_token signed by the *previous* Keycloak key. Log in again;
  the fresh token logs out cleanly.
- **Empty `full_name`** → `OIDC_USERINFO_FULLNAME_FIELDS` must be a bare
  comma-separated list (`given_name,family_name`), not JSON — django-configurations
  `ListValue` splits on commas.

## Security notes

- **Session cookie only.** The API authenticates with the Django session set
  by the OIDC login flow. Bearer access tokens are not accepted: validating
  them only through the provider's userinfo endpoint cannot tell whether the
  token was issued to this client, so a token minted for another ProConnect
  service would otherwise act as its user here. Anonymous API calls answer
  401.
- **No account linking by email by default.**
  `OIDC_FALLBACK_TO_EMAIL_FOR_IDENTIFICATION` defaults to `False`: a login is
  matched on `sub` only. With it on, an unknown `sub` is attached to the
  existing account holding the same email, which hands that account to any
  identity provider of the federation asserting the address. Turn it on only
  for a one-off migration of accounts created without a `sub`.
- **Anonymous sends trust the identity email.** An inbox send (files sent
  straight to an agent's address) attaches at once to the single active
  account with that email. The ProConnect hub only logs a warning
  (`fqdn_mismatch`) when a provider whose domain check is not blocking
  asserts an address outside its domains, and it does not forward
  `email_verified`: such a provider can collect the sends to an address it
  asserts. This is accepted.
- **A claim link covers everything else.** With no account or several, the
  send waits unowned and its email carries a signed link. A shared mailbox
  looks the same as an agent without an account yet, so the first account
  to open the link collects the send, if its email is that address or on
  the same domain. A forwarded link therefore works within the domain, and
  can take a send from an agent who has no account yet: the page then names
  the account that collected it. Only an account on the exact address also
  collects the other pending sends to it.
- **Deposits trust the identity email too.** A depositor signed in with
  ProConnect deposits without a code, under the account's email, shown as
  verified. A deposit space shared with an address opens to whichever
  account has that email, including one created after the share.
- **The `sub` of an account that has one is never rewritten.**
  `OIDC_USER_SUB_FIELD_IMMUTABLE` is declared `True` rather than inherited:
  django-lasuite would otherwise derive it from the setting above, so enabling
  the email fallback for a migration would also allow the overwrite that makes
  a takeover persist. An account with no `sub` yet still receives its first
  one, so a migration is unaffected. A refused rewrite is logged with the
  account id — if a login legitimately arrives with a new `sub` (the agent's
  upstream provider changed), that log line is the signal, and the fix is
  deliberate rather than automatic.
