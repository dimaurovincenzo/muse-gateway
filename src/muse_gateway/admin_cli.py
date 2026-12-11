"""Admin CLI (on the server, as root).

Token commands go through the admin listener on 127.0.0.1. Setup and pairing commands work on local files.
Secrets are shown only once; with --out they are written ONLY to that file (0600) and not printed.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

from . import experimental_login, pairing_tools, setup_state
from .config import Config


def _call(cfg: Config, method: str, path: str, body: dict | None = None, timeout: float = 400) -> tuple[int, dict]:
    admin = cfg.admin_token_file.read_text().strip()
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        f"http://127.0.0.1:{cfg.admin_port}{path}",
        data=data,
        method=method,
        headers={"Authorization": f"Bearer {admin}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def _write_secret(path: str, value: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(value + "\n")


def _print(obj: dict) -> None:
    print(json.dumps(obj, indent=2, ensure_ascii=False))


def _err(msg: str, code: int = 1) -> int:
    print(f"error: {msg}", file=sys.stderr)
    return code


def cmd_setup(cfg: Config, a) -> int:
    if a.if_open and not setup_state.is_open(cfg.setup_file):
        print("setup is closed: nothing to do")
        return 0
    try:
        token = setup_state.new_token(cfg.setup_file, reopen=a.reopen)
    except RuntimeError as exc:
        return _err(str(exc), 2)
    pairing_tools.audit(cfg.audit_file, "setup_token_issued", reopen=bool(a.reopen))
    port = cfg.admin_port
    if a.out:
        out = Path(a.out)
        out.unlink(missing_ok=True)  # an older setup token is void anyway
        _write_secret(a.out, token)
        where = f"Setup token written to {a.out} (0600). It works once and expires in 24 hours."
    else:
        where = f"Setup token (shown once, works once, expires in 24 hours):\n\n    {token}\n"
    st = pairing_tools.status(cfg.muse_state_dir)
    print(where)
    print(f"Open http://localhost:{port}/setup on this machine, or from your computer through an SSH tunnel:")
    print(f"    ssh -N -L {port}:127.0.0.1:{port} <user>@<this-server>")
    if st.get("paired"):
        print("This host is already paired: the wizard will show it and will not change the pairing.")
    return 0


def cmd_import(cfg: Config, a) -> int:
    try:
        pairing = pairing_tools.load_file(Path(a.file), "pairing")
        ident = pairing_tools.load_file(Path(a.identity), "identity") if a.identity else None
        sdk = pairing_tools.load_file(Path(a.sdk_token_file), "sdk_token") if a.sdk_token_file else None
        assert isinstance(pairing, dict) and (ident is None or isinstance(ident, dict))
        assert sdk is None or isinstance(sdk, str)
        res = pairing_tools.import_pairing(
            cfg.muse_state_dir, cfg.backups_dir, pairing=pairing, identity=ident, sdk_token=sdk, force=a.force
        )
    except pairing_tools.PairingError as exc:
        pairing_tools.audit(cfg.audit_file, "pairing_import", source="cli", outcome="failed", reason=str(exc)[:120])
        return _err(str(exc))
    pairing_tools.audit(cfg.audit_file, "pairing_import", source="cli", outcome="ok", vms=res["vms"])
    _print({"ok": True, **res, "next": "systemctl restart muse-gateway (and musegadget, if it uses this directory)"})
    return 0


def cmd_set_sdk_token(cfg: Config, a) -> int:
    raw = getpass.getpass("SDK token (not echoed): ") if sys.stdin.isatty() else sys.stdin.readline()
    try:
        token = pairing_tools.parse(raw, "sdk_token")
        assert isinstance(token, str)
        res = pairing_tools.install(cfg.muse_state_dir, cfg.backups_dir, sdk_token=token)
    except pairing_tools.PairingError as exc:
        return _err(str(exc))
    pairing_tools.audit(cfg.audit_file, "sdk_token_saved", source="cli")
    _print({"ok": True, "sdk_token": pairing_tools.fingerprint(token), "backup": res["backup"]})
    return 0


def _ask(prompt: str, secret: bool = False) -> str:
    return getpass.getpass(prompt) if secret else input(prompt)


async def _experimental(cfg: Config, a) -> int:
    from .experimental_endpoints import Endpoints

    print(
        "EXPERIMENTAL AND UNOFFICIAL. This sign-in uses internal Muse/Meta endpoints that are not part of the\n"
        "Muse Gadget SDK. It may breach the Muse Supplemental Terms for the EU/UK\n"
        f"({experimental_login.TERMS_EU_UK}) and the SDK token terms ({experimental_login.TERMS_SDK}).\n"
        "Your account may be limited or suspended. Use only your own account, at your own risk.\n"
    )
    if _ask(f"Type '{experimental_login.RISK_PHRASE}' to continue: ").strip() != experimental_login.RISK_PHRASE:
        return _err("phrase not confirmed: nothing was done", 2)
    sdk = os.environ.get("MUSEGADGET_SDK_TOKEN", "").strip()
    if not sdk:
        try:
            sdk = (cfg.muse_state_dir / pairing_tools.SDK_TOKEN_FILE).read_text(encoding="utf-8").strip()
        except OSError:
            return _err("no SDK token: run 'muse-gateway-admin set-sdk-token' first")
    pairing_tools.audit(cfg.audit_file, "experimental_risk_accepted", source="cli")
    flow = experimental_login.ExperimentalLogin(Endpoints.from_env(), cfg.user_agent)
    try:
        await flow.send_code(_ask("Email or phone number: "), _ask("Region code for phone numbers (Enter to skip): "))
        phase = await flow.confirm_code(_ask("Code received: ", secret=True))
        while phase in ("account_selection_required", "two_factor_required"):
            if phase == "account_selection_required":
                accounts = flow.accounts()
                for i, acc in enumerate(accounts, 1):
                    print(f"  {i}. {acc['label']}")
                phase = await flow.select_account(accounts[int(_ask("Account number: ")) - 1]["ref"])
            else:
                methods = flow.two_factor_methods()
                for i, m in enumerate(methods, 1):
                    print(f"  {i}. {m['type']}")
                mid = methods[int(_ask("Second factor number: ")) - 1]["id"]
                code = _ask("Second-factor code (Enter to have it sent): ", secret=True)
                if not code:
                    await flow.two_factor(mid)
                    code = _ask("Second-factor code: ", secret=True)
                phase = await flow.two_factor(mid, code)
        res = await experimental_login.finish(
            flow,
            state_dir=cfg.muse_state_dir,
            backups_dir=cfg.backups_dir,
            audit_file=cfg.audit_file,
            sdk_token=sdk,
            force=a.force,
        )
    except (experimental_login.ExperimentalError, pairing_tools.PairingError, ValueError, IndexError) as exc:
        return _err(str(exc) or type(exc).__name__)
    finally:
        flow.wipe()
    _print({"ok": True, **res, "next": "systemctl restart muse-gateway"})
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="muse-gateway-admin", description="Muse Gateway administration (run on the server)."
    )
    sub = p.add_subparsers(dest="cmd", required=True, metavar="COMMAND")
    c = sub.add_parser("create", help="create an API token bound to a new side chat")
    c.add_argument("name")
    c.add_argument("--rate-per-min", type=float)
    c.add_argument("--instructions", default="", help="initial instructions for the side chat")
    c.add_argument("--out", help="write the token to this file (0600) instead of printing it")
    sub.add_parser("list", help="list API tokens (no secrets)")
    r = sub.add_parser("revoke", help="revoke an API token")
    r.add_argument("token_id")
    sub.add_parser("health", help="gateway and Muse link status")
    s = sub.add_parser("setup", help="issue a one-time token for the setup page")
    s.add_argument("--reopen", action="store_true", help="reopen a closed setup")
    s.add_argument("--out", help="write the setup token to this file (0600) instead of printing it")
    s.add_argument("--if-open", action="store_true", help="do nothing if the setup is closed (for installers)")
    sub.add_parser("setup-status", help="show whether the setup page is open")
    sub.add_parser("setup-close", help="close the setup page (it answers 404 afterwards)")
    sub.add_parser("pairing-status", help="show the Muse pairing on this host (no secrets)")
    i = sub.add_parser(
        "import-pairing", help="import pairing.json (validated and checked live) into the Muse state dir"
    )
    i.add_argument("file")
    i.add_argument("--identity", help="identity.json from the same device")
    i.add_argument("--sdk-token-file", help="file with the SDK token")
    i.add_argument("--force", action="store_true", help="replace an existing pairing (a backup is kept)")
    sub.add_parser("set-sdk-token", help="save the SDK token (read from stdin, never echoed)")
    e = sub.add_parser("experimental-login", help="UNOFFICIAL phone-less sign-in (needs MGW_EXPERIMENTAL_LOGIN=1)")
    e.add_argument("--force", action="store_true", help="replace an existing pairing (a backup is kept)")
    return p


def main(argv=None) -> int:
    a = build_parser().parse_args(argv)
    cfg = Config.from_env()
    if a.cmd == "setup":
        return cmd_setup(cfg, a)
    if a.cmd == "setup-status":
        _print(setup_state.status(cfg.setup_file))
        return 0
    if a.cmd == "setup-close":
        setup_state.close(cfg.setup_file, "cli")
        pairing_tools.audit(cfg.audit_file, "setup_closed", source="cli")
        print("setup closed: /setup now answers 404")
        return 0
    if a.cmd == "pairing-status":
        _print(pairing_tools.status(cfg.muse_state_dir))
        return 0
    if a.cmd == "import-pairing":
        return cmd_import(cfg, a)
    if a.cmd == "set-sdk-token":
        return cmd_set_sdk_token(cfg, a)
    if a.cmd == "experimental-login":
        if not cfg.experimental_login:
            return _err("experimental sign-in is disabled; set MGW_EXPERIMENTAL_LOGIN=1 to enable it", 2)
        return asyncio.run(_experimental(cfg, a))
    if a.cmd == "create":
        if a.out and Path(a.out).exists():
            return _err(f"{a.out} already exists: not overwriting it", 2)
        st, out = _call(
            cfg,
            "POST",
            "/admin/tokens",
            {"name": a.name, "rate_per_min": a.rate_per_min, "instructions": a.instructions},
        )
        if st != 201:
            print(json.dumps(out, indent=2, ensure_ascii=False), file=sys.stderr)
            return 1
        token = out.pop("token")
        if a.out:
            _write_secret(a.out, token)
            out["token_file"] = a.out
        else:
            out["token"] = token
            out["note"] = "token shown only once: store it now"
        _print(out)
        return 0
    if a.cmd == "list":
        st, out = _call(cfg, "GET", "/admin/tokens")
    elif a.cmd == "revoke":
        st, out = _call(cfg, "POST", f"/admin/tokens/{a.token_id}/revoke")
    else:
        st, out = _call(cfg, "GET", "/admin/health")
    _print(out)
    return 0 if 200 <= st < 300 else 1


if __name__ == "__main__":
    sys.exit(main())
