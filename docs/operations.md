# Operations

## Health

```sh
curl -s http://127.0.0.1:8790/v1/health            # {"status":"ok","muse_link":"up"}
sudo muse-gateway-admin health                       # link, queue, active tokens
systemctl status muse-gateway
journalctl -u muse-gateway -f -o cat                 # JSON lines
```

`status: degraded` means the LinkSession is down; the gateway retries on its own
(`mgw_link_reconnects_total`). Check the Muse Gadget SDK pairing and network if it stays down.

## Tokens

```sh
sudo muse-gateway-admin create NAME [--rate-per-min 20] [--instructions "..."] [--out FILE]
sudo muse-gateway-admin list
sudo muse-gateway-admin revoke tok_xxxxxxxxxxxx
```

- `create` opens a new side chat and fails (revoking the token) if Muse does not confirm it.
- Revocation is immediate and permanent; records are never deleted.
- To rotate a token, create a new one, switch the client, then revoke the old one. The new token has a new,
  empty chat.
- To rotate the admin token: replace `/etc/muse-gateway/admin.token` (0600) and restart the service.

## Setup and pairing

```sh
sudo muse-gateway-admin setup-status        # is /setup open?
sudo muse-gateway-admin setup --reopen      # new one-time token, page open again
sudo muse-gateway-admin setup-close         # /setup answers 404
sudo muse-gateway-admin pairing-status      # node id, token age, fingerprints (no secrets)
sudo muse-gateway-admin import-pairing pairing.json --identity identity.json [--force]
```

- Setup, pairing and experimental sign-in events go to `/var/lib/muse-gateway/audit.log` (0600, JSON lines,
  no secrets).
- Files replaced by an import are kept in `/var/lib/muse-gateway/pairing-backups/<timestamp>/` (0600).
- After an import, restart the service.

## Metrics

Scrape `http://127.0.0.1:8791/metrics` from the host itself (loopback only, no token; for example a local
Prometheus agent or Grafana Alloy). Useful alerts:

| Alert | Expression |
|---|---|
| Link down | `mgw_link_up == 0` for 5m |
| Slow turns | `histogram_quantile(0.95, rate(mgw_turn_seconds_bucket[15m])) > 60` |
| Queue pressure | `mgw_turns_queued > 0` for 10m |
| Auth probing | `rate(mgw_auth_failures_total[5m]) > 1` |
| Errors | `sum(rate(mgw_http_requests_total{status=~"5.."}[5m])) > 0.1` |

## Logs

One JSON object per line with `ts`, `level`, `msg` and fields such as `method`, `route`, `status`, `ms`,
`ip` (client address, from `X-Forwarded-For` when the peer is the local proxy), `token` (token **id**),
`kind`, `outcome`. Tokens and message text are never logged.

## Backups

Back up `/var/lib/muse-gateway/gateway.db` (token hashes, chat ids, file index) and
`/etc/muse-gateway/` (admin token, env, token files). Use `sqlite3 gateway.db ".backup copy.db"` for a
consistent copy while the service runs. The conversations themselves live in Muse.

## Live end-to-end checks

`scripts/live_e2e.py` runs real turns against a running gateway (it uses real Muse turns, so run it
sparingly). Tokens are read from files and never printed:

```sh
sudo /opt/muse-gateway/venv/bin/python scripts/live_e2e.py \
  --token-a /etc/muse-gateway/tokens/test-a.token --token-b /etc/muse-gateway/tokens/test-b.token \
  --only auth,isolation,text,stream,image,voice,history,load --city Rome
```

`scripts/openai_client_e2e.py` does the same through the official `openai` client
(`pip install openai`, `OPENAI_BASE_URL=<base>/v1`, `--token-file FILE`).

## Troubleshooting

| Symptom | Check |
|---|---|
| `503 busy` | another request on the same token is still running; requests per token are serialized |
| Voice answers take ~20 s | expected: the gateway waits for quiet to catch Muse's second round |
| `invalid_image_url` | the message says why (HTTP status, not an image, DNS, address not allowed) |
| SSE arrives all at once | the proxy buffers: set `flush_interval -1` |
| `chat_not_created` on create | the Muse link is down or Muse rejected the intro; check health and retry |
