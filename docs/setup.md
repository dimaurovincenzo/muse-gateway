# Setup and sign-in

Muse Gateway talks to Muse through a **pairing**: device credentials that the Muse Gadget SDK keeps in its
state directory (`/var/lib/musegadget` by default: `pairing.json`, `identity.json`, `sdk_token`, all 0600).
The gateway can get a pairing in two ways, both in the same package:

| Mode | How | Status |
|---|---|---|
| **Official** (default) | Bluetooth pairing with the Muse app through the SDK, or import of the files of a device paired on another machine | Supported by the SDK |
| **Experimental** | Email or phone number plus a one-time code, through unofficial endpoints | Off by default, at your own risk |

Both can be driven from the **setup page** or from the **admin CLI**.

## The setup page

After `deploy/install.sh` the gateway serves a small setup page on the loopback admin listener. The installer
prints a one-time setup token and the URL. From your computer, open an SSH tunnel and browse to it:

```sh
ssh -N -L 8791:127.0.0.1:8791 USER@SERVER
# then open http://localhost:8791/setup
```

```mermaid
flowchart TD
  I[install.sh] -->|prints one-time token| T[Sign in at /setup]
  T --> P1[1 Preflight]
  P1 --> P2[2 SDK token<br/>accept the SDK terms]
  P2 --> P3[3 Sign-in mode]
  P3 -->|official| P4[4 Pairing<br/>Bluetooth or import]
  P3 -->|experimental, opt-in| X[Risk screen<br/>typed confirmation]
  X --> XO[Email or phone + code<br/>device token minted]
  XO --> P5
  P4 --> P5[5 Verify link]
  P5 --> P6[6 First API token<br/>shown once]
  P6 --> P7[7 Close setup]
  P7 --> C["/setup answers 404"]
  C -. "setup --reopen" .-> T
```

The steps:

1. **Preflight**: SDK, ffmpeg, directories, listeners, pairing state, experimental flag.
2. **SDK token**: the token from [gadgets.muse.ai](https://gadgets.muse.ai), saved only after you accept the
   [SDK token terms](https://gadgets.muse.ai/sdk-terms). Shown afterwards only as a fingerprint.
3. **Sign-in mode**: official, or experimental if enabled in the configuration.
4. **Pairing**: `sudo musegadget pair` plus the Muse app, or upload `pairing.json` (and `identity.json`).
   The page polls and moves on when the pairing appears. Uploaded files are validated, checked live with
   Muse (`fetch_vms`) and only then written (0600, atomic, previous files backed up).
5. **Verify link**: connects to the Muse VM and runs a lookup that writes nothing.
6. **First API token**: creates a token and its side chat; the token is shown once.
7. **Finish**: closes the setup. From then on every `/setup` URL answers 404.

A host that is **already paired** is recognised: the page says so, the pairing step shows the node id and the
token age, and nothing in the pairing is changed. Replacing a pairing is only possible from the CLI with
`--force`, which keeps a backup.

### Security of the page

- Served only by the admin listener on `127.0.0.1`; the public listener and the proxy never route it.
- Requests with `Forwarded`, `X-Forwarded-*` or `X-Real-IP` are refused, and the `Host` must be a loopback
  name (`localhost`, `127.0.0.1`, `[::1]`, any port, as an SSH tunnel keeps it).
- Sign-in with a one-time setup token: the installer prints it, only its SHA-256 is stored
  (`<data dir>/setup.json`), it works once and expires after 24 hours. Ten failed attempts lock sign-in for
  five minutes.
- The session is an in-memory cookie (`HttpOnly`, `SameSite=Strict`, `Path=/setup`, 15 minutes).
- Every form carries a CSRF token; a browser `Origin` must match the page.
- Strict Content Security Policy (no inline script or style), `no-store`, no framing, no third-party assets.
- New setup token: `sudo muse-gateway-admin setup` (or `setup --reopen` once closed).

### Writing the SDK state directory

The service is sandboxed (`ProtectSystem=strict`). While the host has no pairing, `install.sh` adds a systemd
drop-in (`muse-gateway.service.d/10-setup-write.conf`) that lets the service write the Muse state directory,
so the page can save the SDK token and imported files. When a pairing exists, the next run of `install.sh`
removes it. If the directory is not writable, the page shows the equivalent CLI command instead.

## Admin CLI

| Command | What it does |
|---|---|
| `setup [--reopen] [--out FILE]` | issue a one-time setup token (printed, or written 0600 to `FILE`) |
| `setup-status` / `setup-close` | show or close the setup page |
| `pairing-status` | pairing state without secrets (node id, token age, fingerprints) |
| `set-sdk-token` | save the SDK token, read from stdin without echo |
| `import-pairing FILE [--identity F] [--sdk-token-file F] [--force]` | validate, verify live, back up, write 0600 |
| `experimental-login [--force]` | the experimental sign-in, interactive (needs `MGW_EXPERIMENTAL_LOGIN=1`) |

After an import or a new pairing, restart the service: `sudo systemctl restart muse-gateway`.

### Headless hosts

A host without Bluetooth can be paired on another Linux machine running the same SDK version, then the
files copied over, as the SDK describes for headless devices:

```sh
# on the machine that paired
sudo tar -C /var/lib/musegadget -czf pairing.tgz pairing.json identity.json sdk_token
# on the gateway host
tar -xzf pairing.tgz
sudo muse-gateway-admin import-pairing pairing.json --identity identity.json --sdk-token-file sdk_token
shred -u pairing.json identity.json sdk_token pairing.tgz
```

Stop using the pairing on the first machine afterwards: the same device must not run in two places.

## Experimental sign-in

> **Warning.** This mode uses internal Muse/Meta endpoints that are not part of the Muse Gadget SDK, are not
> documented and may change at any time. It may breach the
> [Muse Supplemental Terms for the EU/UK](https://muse.ai/terms-eu-uk), which forbid reverse engineering and
> circumventing access controls, and the [SDK token terms](https://gadgets.muse.ai/sdk-terms) (personal,
> non-commercial use of your own account). Your account may be limited or suspended. It is off by default;
> use it only with your own account and at your own risk. The official pairing is the supported path.

How it is contained:

- Enabled only with `MGW_EXPERIMENTAL_LOGIN=1` **and**, each time, a typed confirmation on the risk screen
  (or in the CLI).
- Available only on the loopback admin listener and the CLI, never on the public API.
- The contact point and the one-time codes are sent once and never stored or logged. The temporary login
  token and the user session live only in memory and are wiped right after the device token is minted, on
  any error, on cancel, and after 15 minutes.
- The device token is minted for the gateway's **own** gadget id (its `identity.json`, created if missing),
  never for the phone or another device, then verified with `fetch_vms`. Only `pairing.json` (0600) is
  written, and an existing pairing is never replaced without `--force`.
- An audit log (`<data dir>/audit.log`, 0600) records steps and outcomes, never contacts, codes or tokens.
- All unofficial endpoints live in one module, `src/muse_gateway/experimental_endpoints.py`, and can be
  overridden with `MGW_EXP_AUTH_BASE` / `MGW_EXP_DEVICE_BASE` (https only, except loopback test servers).
- The code is an independent implementation written from a protocol description; it contains no code from
  other projects. Tests run it only against a local fake server.

A pairing made this way is not refreshed by a `musegadget` service unless one uses the same directory. For a
directory only the gateway uses, set `MGW_MANAGE_PAIRING=1` so the gateway rotates the device tokens itself
when Muse rejects them.

Removing the device: delete it from the Muse app (the SDK has no device-side revoke), then remove
`pairing.json` on the host.
