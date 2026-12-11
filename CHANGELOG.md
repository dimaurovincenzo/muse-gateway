# Changelog

All notable changes are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.1.0] - 2026-12-11

### Added
- Native API: text (sync and SSE), image input, audio input, voice output, history, files, health.
- One API token per isolated Muse side chat, tokens stored as SHA-256 hashes, admin CLI and loopback-only
  admin API.
- OpenAI-compatible endpoints: models, chat completions (stream and non-stream, `image_url`,
  `input_audio`, audio output), audio speech and transcriptions.
- OpenAPI 3.1 spec and Swagger UI.
- Per-token rate limit, per-chat serialization with a global concurrency cap, LinkSession reconnection,
  final answer settled from the chat history (second-round voice answers, and turns whose event stream
  stalls without a completion signal: `MGW_STALL_CHECK_S`).
- JSON logs and Prometheus metrics.
- systemd unit, install script and Caddy snippet.
- Setup page on the loopback admin listener (`/setup`): preflight, SDK token with terms acceptance, sign-in
  mode, pairing (Bluetooth or file import), link check, first API token, close (then 404). One-time setup
  token, CSRF, loopback `Host` check, strict CSP. The installer prints the token and the address.
- Admin CLI: `setup`, `setup-status`, `setup-close`, `pairing-status`, `set-sdk-token`, `import-pairing`
  (validation, live `fetch_vms` check, backup, 0600) and `experimental-login`.
- Experimental phone-less sign-in, off by default (`MGW_EXPERIMENTAL_LOGIN`), behind a typed risk
  confirmation, with secrets kept in memory only and an audit log without secrets.
- `MUSEGADGET_STATE_DIR` and `MGW_MANAGE_PAIRING` (device token refresh when the gateway owns the state dir).
- Apache-2.0 license and NOTICE.
- README banner and social preview image (`docs/assets/`).
