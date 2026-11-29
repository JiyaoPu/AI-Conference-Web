# Deployment

The gateway is a single Python process that serves the built frontend and the API on **127.0.0.1**. Production setup takes three parts: a build, a service, and a secure way in.

## 1. Build and configure

```bash
npm ci && npm run build
python3 -m pip install -r backend/requirements.txt
cp .env.example .env    # set AICONF_RESEARCH_ROOT, AICONF_PROJECTS_CONFIG, AICONF_STATE_DIR …
python3 scripts/make_password_hash.py .local/secrets/site-password.json     # if published beyond localhost
python3 scripts/make_password_hash.py .local/secrets/operator.json          # only to enable Research Commands
```

Then set `AICONF_PASSWORD_HASH_FILE` / `AICONF_OPERATOR_HASH_FILE` in `.env` to those files.

## 2. Run as a service

Use [`deploy/aiconf-workspace.service.example`](../deploy/aiconf-workspace.service.example) as a systemd user unit:

```bash
systemctl --user status aiconf-workspace.service
journalctl --user -u aiconf-workspace.service -n 50 --no-pager
```

**Updating:**
- Frontend only: `npm run build`. The gateway serves the new `dist/` immediately, with no restart and no port change.
- Python or `.env` changes: `systemctl --user restart aiconf-workspace.service`. Restarting also signs everyone out (session keys live in memory).

## 3. Access from other machines

Pick one of these. The gateway itself never listens on a public interface.

| Option | Setup | Notes |
|---|---|---|
| SSH port forward | `ssh -N -L 18436:127.0.0.1:18436 user@server` → <http://127.0.0.1:18436> | No server change; needs SSH access |
| Private network (e.g. Tailscale Serve) | `tailscale serve --bg 18436` | Only tailnet devices; set `AICONF_PUBLIC_HOST` to the served hostname |
| Tunnel / reverse proxy (e.g. Cloudflare Tunnel, Caddy, nginx) | Route `https://workspace.example.org` → `http://localhost:18436` | Set `AICONF_PUBLIC_HOST=workspace.example.org` **and** a site password or Cloudflare Access |

With **Cloudflare Tunnel**, set the origin service to `http://localhost:18436` (HTTP, not HTTPS). Keep the gateway's Host check intact: either forward the original Host and set `AICONF_PUBLIC_HOST`, or set the tunnel's HTTP Host header to `localhost`.

With **Cloudflare Access**, also set `AICONF_ACCESS_TEAM` (`<team>.cloudflareaccess.com`) and `AICONF_ACCESS_AUD` (the application's AUD tag). The gateway then verifies the Access JWT signature, audience, issuer and expiry on every API request.

A 502 from the tunnel almost always means nothing is listening on the origin port, or the origin was configured as HTTPS.

## 4. Operational notes

- The research root is only read. Command outputs go to `AICONF_STATE_DIR`; back it up if you keep them.
- To disable Research Commands, remove `AICONF_OPERATOR_HASH_FILE` and restart.
- To check a deployment end to end: `AICONF_TEST_URL=https://workspace.example.org AICONF_PASSWORD=… npm run test:remote`.
