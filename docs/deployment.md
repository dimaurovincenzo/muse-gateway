# Deployment

## Requirements

- Linux host for the gateway. The installer brings the pinned Muse Gadget SDK; pairing happens afterwards on
  the setup page or with the admin CLI (see [setup.md](setup.md)), or the host may already be paired. The
  pairing lives in `/var/lib/musegadget` (root only), which is why the service runs as root inside a systemd
  sandbox.
- Bluetooth for the official pairing, or a pairing made on another machine to import.
- Python 3.11+, `python3-venv`, `ffmpeg`, `curl`, systemd.
- For internet access: a TLS reverse proxy (the examples use Caddy) and a DNS name pointing at the host.

## Install or upgrade

Deploy an exact commit so the running code matches the repository:

```sh
SHA=$(git rev-parse HEAD)
git archive "$SHA" | ssh host "mkdir -p /tmp/mgw && tar -x -C /tmp/mgw"
ssh host "echo $SHA > /tmp/mgw/VERSION && sudo /tmp/mgw/deploy/install.sh /tmp/mgw"
```

`deploy/install.sh`:

1. creates `/opt/muse-gateway/venv` and installs the pinned `musegadget` SDK (`MUSEGADGET_REF`) and the
   gateway;
2. generates `/etc/muse-gateway/admin.token` once (0600, never printed);
3. copies `.env.example` to `/etc/muse-gateway/gateway.env` if it does not exist (existing settings are kept);
4. installs `muse-gateway.service`, the `/usr/local/sbin/muse-gateway-admin` wrapper and, if the host has
   none, a `musegadget` command for the SDK CLI;
5. while the host has no pairing, adds a drop-in that lets the service write the SDK state directory (removed
   by the first install after pairing);
6. restarts the service and waits until `/v1/health` reports the Muse link `up` (or 30 s);
7. while the setup is open, issues a one-time setup token and prints it with the setup page address
   (`MGW_SETUP_TOKEN_OUT=/root/setup.token` writes it to that file, 0600, instead of printing it).

Upgrades are the same command; tokens, chats and files in `/var/lib/muse-gateway` are untouched.

## Configuration

Edit `/etc/muse-gateway/gateway.env` (all keys are listed in `.env.example`) and restart:

```sh
sudo systemctl restart muse-gateway
```

Set `MGW_PUBLIC_PREFIX` to the path the proxy publishes (for example `/muse-api`), so file URLs in responses
and the OpenAPI `servers` entry are correct.

## Reverse proxy (Caddy)

Add the block from `deploy/Caddyfile.snippet` inside your existing site, before the catch-all `handle`:

```caddyfile
your-host.example.com {
	handle_path /muse-api/* {
		request_body {
			max_size 16MB
		}
		reverse_proxy 127.0.0.1:8790 {
			flush_interval -1
		}
	}
	handle {
		# your other services
	}
}
```

- `flush_interval -1` is required for SSE streaming.
- Never proxy port 8791 (admin and metrics).
- Validate before reloading, and reload instead of restarting:

```sh
sudo cp /etc/caddy/Caddyfile /etc/caddy/Caddyfile.bak-$(date +%Y%m%d%H%M%S)
sudo caddy validate --config /etc/caddy/Caddyfile
sudo systemctl reload caddy
curl -s https://your-host.example.com/muse-api/v1/health
```

## First setup

Open the setup page through an SSH tunnel and follow the steps (details in [setup.md](setup.md)):

```sh
ssh -N -L 8791:127.0.0.1:8791 USER@SERVER
# http://localhost:8791/setup
```

Lost the setup token? `sudo muse-gateway-admin setup` issues a new one. Closed setup:
`sudo muse-gateway-admin setup --reopen`.

## More tokens

```sh
sudo muse-gateway-admin create my-service --out /etc/muse-gateway/tokens/my-service.token
sudo muse-gateway-admin list
```

Hand the token to the consuming service through its own secret store.

## Uninstall

```sh
sudo systemctl disable --now muse-gateway
sudo rm -r /etc/systemd/system/muse-gateway.service /etc/systemd/system/muse-gateway.service.d \
  /usr/local/sbin/muse-gateway-admin
```

`/opt/muse-gateway`, `/etc/muse-gateway` and `/var/lib/muse-gateway` are left in place; remove them only if
you no longer need the tokens and the record of chats.
