# Security policy

## Reporting a vulnerability

Please do not open a public issue. Use the repository's private vulnerability reporting
("Security" tab, "Report a vulnerability") or contact the maintainers privately. Include the version,
the affected endpoint and steps to reproduce. You will get an answer within a few days.

## Supported versions

Only the latest release receives fixes while the project is at 0.x.

## Design notes

- API tokens are random 256-bit values stored as SHA-256 hashes; the clear token is shown once.
- Each token can reach only its own Muse side chat and its own files; the owner's main chat is never used.
- The admin API and metrics listen on a separate loopback port and must never be exposed by the proxy.
- `image_url` fetches are restricted to public addresses (SSRF protection) with size and time limits.
- Logs contain metadata only.
- The service runs as root only to read the Muse Gadget SDK pairing, inside a restrictive systemd sandbox.
- The setup page is served only on the loopback admin listener: one-time setup token (only its hash is
  stored), short in-memory session, CSRF tokens, loopback `Host` check, proxy headers refused, strict CSP.
  It answers 404 once the setup is closed.
- Pairing files are validated and checked live with Muse before they are written (0600, atomic, previous
  files backed up); an existing pairing is never replaced without `--force`.

## Experimental sign-in

The optional phone-less sign-in (`MGW_EXPERIMENTAL_LOGIN=1`, off by default) uses unofficial, undocumented
Muse/Meta endpoints. Using it may breach the
[Muse Supplemental Terms for the EU/UK](https://muse.ai/terms-eu-uk) and the
[SDK token terms](https://gadgets.muse.ai/sdk-terms), and the account may be limited or suspended. It is
available only locally (admin listener or CLI) after a typed risk confirmation; contact points, one-time
codes and session tokens stay in memory and are never logged. Reports about this mode are welcome, but it
is provided as is and may stop working at any time. Details: [docs/setup.md](docs/setup.md#experimental-sign-in).

Operators are responsible for TLS termination, for keeping the admin port private and for protecting
`/etc/muse-gateway` and `/var/lib/muse-gateway`.
