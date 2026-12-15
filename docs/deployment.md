# Deployment

MCP clients need to reach the server over public HTTPS and complete an OAuth redirect, so a laptop on `localhost` won't do. You can run the Docker image on any host that gives you:

- A public HTTPS URL that routes to port 8000.
- A **persistent volume** at `/data`, for encrypted OAuth state. Without it, you'll have to sign in again after every restart.
- **One replica.** OAuth state and the document cache are local to the instance.

The repo includes a `railway.toml` for [Railway](https://railway.com), which is what it was originally deployed on. The steps below use Railway, and they translate directly to Fly.io, Render or a VPS.

## 1. Create the service

```sh
railway init                         # new project
railway up --detach                  # builds the Dockerfile's runtime stage
railway volume add --mount-path /data
railway domain                       # prints https://<name>.up.railway.app
```

`railway.toml` sets the Dockerfile build, the `/health` health check and one replica.

Railway volumes start out owned by root. Set `RAILWAY_RUN_UID=0` so `scripts/entrypoint.py` can take ownership of the OAuth directory; it then permanently drops to UID 10001 before starting the server. Don't override the start command, or you'll skip that step. See [Railway volume permissions](https://docs.railway.com/volumes/reference).

Until it's configured, the service fails closed: `/health` returns `setup_required` and every other path returns 503. You can safely deploy it before adding secrets.

## 2. Create the GitHub OAuth App

At [github.com/settings/developers](https://github.com/settings/developers), create a new OAuth App:

- **Homepage URL:** `https://<your-host>`
- **Authorization callback URL:** `https://<your-host>/auth/callback`

Sign-in only needs `read:user`. FastMCP handles OAuth discovery, PKCE and dynamic client registration for MCP clients. Only the numeric ID in `GITHUB_ALLOWED_USER_ID` is let in, and anyone else who signs in with GitHub is rejected.

## 3. Configure secrets

Run the helper locally. It writes a git-ignored `.env` with mode 0600 and checks the Canvas token before saving anything:

```sh
docker compose build reader
docker compose run --rm --no-deps -v "$PWD:/setup" --entrypoint python reader scripts/configure.py
```

Copy the values into your host's secret store (Railway: service → Variables), then redeploy. The full list is in the [README](../README.md#configuration).

Keep `JWT_SIGNING_KEY` and `STORAGE_ENCRYPTION_KEY` stable. Rotating either one invalidates existing OAuth sessions and stored state.

## 4. Verify and connect

1. `GET https://<your-host>/health` returns `{"status": "ok"}`.
2. An unauthenticated `POST https://<your-host>/mcp` returns 401 with a `WWW-Authenticate` header that points at OAuth discovery.
3. Add `https://<your-host>/mcp` to your MCP client as a remote server with OAuth, then sign in with GitHub. Examples:
   - **Claude:** Settings → Connectors → Add custom connector.
   - **ChatGPT:** add a connector in developer mode. See [OpenAI's instructions](https://developers.openai.com/plugins/deploy/connect-chatgpt).
   - **Codex:** `codex mcp add canvas-reader --url https://<your-host>/mcp`
4. Optionally run `scripts/live_check.py` (see the [README](../README.md#development)) to check real Canvas reads end to end.

## Retiring a deployment

1. Delete the service or project on your host.
2. In Canvas, revoke the token under Account → Settings → Approved Integrations.
3. Delete the GitHub OAuth App.
4. Remove the connector from your MCP clients.
