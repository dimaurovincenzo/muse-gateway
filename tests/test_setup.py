"""Setup wizard, pairing import and the experimental sign-in (against a fake server, never a real account)."""

import asyncio
import json
import os
import re
import stat
from pathlib import Path

import pytest
from aiohttp import FormData, web
from aiohttp.test_utils import TestClient, TestServer
from fake_muse import FakeMuse

from muse_gateway import admin_cli, pairing_tools, setup_state, setup_web
from muse_gateway.app import build_admin_app, build_public_app
from muse_gateway.config import Config
from muse_gateway.experimental_endpoints import Endpoints
from muse_gateway.queue import TurnQueue
from muse_gateway.store import Store

ADMIN = "a" * 40
SDK = "mgst_" + "A" * 42 + "A"
PAIRING = {
    "access_token": "device-access-1",
    "refresh_token": "hatch_refresh:r1",
    "token_type": "Bearer",
    "api_url_v2": "https://api.muse.ai",
    "noise_host": "hatch.metaaivm.com",
    "access_token_saved_at": 1700000000,
    "node_id": "homelink-abcdef",
}
SECRETS = (
    "device-access",
    "hatch_refresh",
    "temp-login",
    "user-session",
    "123456",
    "654321",
    "person@example.com",
    SDK,
)


def run(coro):
    return asyncio.run(coro)


def ok_fetch(token, api):
    return ([{"vm_id": "vm1", "vm_auth_token": "x"}], 200)


def fail_fetch(token, api):
    return ([], 401)


class Wiz:
    def __init__(self, tmp_path, *, paired=False, experimental=False, fetch=ok_fetch, endpoints=None, state_mode=0o700):
        self.state = tmp_path / "musegadget"
        self.state.mkdir(mode=state_mode)
        if paired:
            (self.state / "pairing.json").write_text(json.dumps(PAIRING))
            (self.state / "identity.json").write_text(json.dumps({"mac": "02:00:00:ab:cd:ef"}))
        self.cfg = Config(data_dir=tmp_path / "data", muse_state_dir=self.state, experimental_login=experimental)
        self.cfg.data_dir.mkdir()
        self.store = Store(self.cfg.db_path)
        self.muse = FakeMuse()
        self.fetch = fetch
        self.endpoints = endpoints
        self.token = setup_state.new_token(self.cfg.setup_file)

    async def __aenter__(self):
        app = build_admin_app(self.cfg, self.store, self.muse, TurnQueue(3, 5), ADMIN)
        app[setup_web.K_FETCH] = self.fetch
        if self.endpoints:
            app[setup_web.K_ENDPOINTS] = self.endpoints
        self.c = TestClient(TestServer(app))
        await self.c.start_server()
        return self

    async def __aexit__(self, *a):
        await self.c.close()

    async def login(self):
        r = await self.c.post("/setup/login", data={"token": self.token}, allow_redirects=False)
        assert r.status == 303, await r.text()
        return r

    async def csrf(self, path="/setup/preflight"):
        html = await (await self.c.get(path)).text()
        return re.search(r'name="csrf" value="([^"]+)"', html).group(1)

    async def post(self, path, data, **kw):
        data = {**data, "csrf": await self.csrf()}
        return await self.c.post(path, data=data, allow_redirects=kw.pop("allow_redirects", True), **kw)


def test_login_one_time_token_and_session(tmp_path):
    async def go():
        async with Wiz(tmp_path) as w:
            r = await w.c.get("/setup")
            assert r.status == 200 and "Setup token" in await r.text()
            assert (
                "Content-Security-Policy" in r.headers and "'unsafe-inline'" not in r.headers["Content-Security-Policy"]
            )
            assert r.headers["X-Frame-Options"] == "DENY" and r.headers["Cache-Control"] == "no-store"
            bad = await w.c.post("/setup/login", data={"token": "mgws_wrong"})
            assert bad.status == 401
            r = await w.login()
            cookie = r.headers["Set-Cookie"]
            assert "HttpOnly" in cookie and "SameSite=Strict" in cookie and "Path=/setup" in cookie
            assert (await w.c.get("/setup/preflight")).status == 200
            # the token is burnt after one use
            w.c.session.cookie_jar.clear()
            assert (await w.c.post("/setup/login", data={"token": w.token})).status == 401
            assert setup_state.load(w.cfg.setup_file).get("token_sha256") is None

    run(go())


def test_requires_session_and_csrf(tmp_path):
    async def go():
        async with Wiz(tmp_path) as w:
            r = await w.c.get("/setup/preflight", allow_redirects=False)
            assert r.status == 303 and r.headers["Location"] == "/setup"
            assert (await w.c.get("/setup/api/status")).status == 401
            await w.login()
            assert (await w.c.post("/setup/finish", data={})).status == 403
            assert (await w.c.post("/setup/finish", data={"csrf": "nope"})).status == 403
            assert setup_state.is_open(w.cfg.setup_file)

    run(go())


def test_host_proxy_headers_and_origin(tmp_path):
    async def go():
        async with Wiz(tmp_path) as w:
            assert (await w.c.get("/setup", headers={"Host": "gateway.example.com"})).status == 421
            assert (await w.c.get("/setup", headers={"Host": "localhost:18791"})).status == 200
            assert (await w.c.get("/setup", headers={"Host": "[::1]:8791"})).status == 200
            for h in ("X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto", "Forwarded", "X-Real-IP"):
                assert (await w.c.get("/setup", headers={h: "1.2.3.4"})).status == 403, h
            await w.login()
            csrf = await w.csrf()
            r = await w.c.post("/setup/finish", data={"csrf": csrf}, headers={"Origin": "http://evil.example"})
            assert r.status == 403 and setup_state.is_open(w.cfg.setup_file)

    run(go())


def test_login_lockout(tmp_path):
    async def go():
        async with Wiz(tmp_path) as w:
            for _ in range(setup_state.MAX_FAILURES):
                await w.c.post("/setup/login", data={"token": "x"})
            assert (await w.c.post("/setup/login", data={"token": w.token})).status == 429

    run(go())


def test_already_paired_is_recognised_and_untouched(tmp_path):
    async def go():
        async with Wiz(tmp_path, paired=True) as w:
            before = {p.name: p.read_bytes() for p in w.state.iterdir()}
            await w.login()
            assert "already configured" in await (await w.c.get("/setup/preflight")).text()
            page = await (await w.c.get("/setup/pairing")).text()
            assert "Already paired" in page and "homelink-abcdef" in page and "device-access" not in page
            assert (await w.c.get("/setup/api/status")).status == 200
            assert (await (await w.c.get("/setup/api/status")).json())["paired"] is True
            r = await w.post("/setup/verify", {})
            assert "up" in await r.text()
            after = {p.name: p.read_bytes() for p in w.state.iterdir()}
            assert before == after

    run(go())


def test_wizard_import_validates_verifies_and_writes_0600(tmp_path):
    async def go():
        async with Wiz(tmp_path) as w:
            await w.login()
            fd = FormData()
            fd.add_field("csrf", await w.csrf())
            fd.add_field("pairing", json.dumps({"access_token": "x"}), filename="pairing.json")
            r = await w.c.post("/setup/import", data=fd)
            assert "missing refresh_token" in await r.text()
            assert not (w.state / "pairing.json").exists()
            fd = FormData()
            fd.add_field("csrf", await w.csrf())
            fd.add_field("pairing", json.dumps(PAIRING), filename="pairing.json")
            fd.add_field("identity", json.dumps({"mac": "02:00:00:ab:cd:ef"}), filename="identity.json")
            r = await w.c.post("/setup/import", data=fd)
            assert "imported and verified" in await r.text()
            for name in ("pairing.json", "identity.json"):
                assert stat.S_IMODE((w.state / name).stat().st_mode) == 0o600
            audit = w.cfg.audit_file.read_text()
            assert not any(s in audit for s in SECRETS)

    run(go())


def test_wizard_import_rejected_by_muse_writes_nothing(tmp_path):
    async def go():
        async with Wiz(tmp_path, fetch=fail_fetch) as w:
            await w.login()
            fd = FormData()
            fd.add_field("csrf", await w.csrf())
            fd.add_field("pairing", json.dumps(PAIRING), filename="pairing.json")
            r = await w.c.post("/setup/import", data=fd)
            assert "HTTP 401" in await r.text()
            assert not (w.state / "pairing.json").exists()

    run(go())


def test_first_api_token_shown_once_then_close_gives_404(tmp_path):
    async def go():
        async with Wiz(tmp_path, paired=True) as w:
            await w.login()
            r = await w.post("/setup/api-token", {"name": "first"})
            page = await r.text()
            tok = re.search(r'<code id="new-token">(mgw_[^<]+)</code>', page).group(1)
            assert w.store.by_token(tok) is not None
            assert tok not in await (await w.c.get("/setup/api-token")).text()
            r = await w.post("/setup/finish", {})
            assert r.status == 200 and "closed" in await r.text()
            for path in ("/setup", "/setup/preflight", "/setup/static/setup.css", "/setup/api/status"):
                assert (await w.c.get(path)).status == 404, path
            assert (await w.c.post("/setup/login", data={"token": w.token})).status == 404
            # reopen issues a new token and the page comes back
            w.token = setup_state.new_token(w.cfg.setup_file, reopen=True)
            assert (await w.c.get("/setup")).status == 200
            await w.login()

    run(go())


def test_setup_not_on_public_listener(tmp_path):
    async def go():
        cfg = Config(data_dir=tmp_path)
        app = build_public_app(cfg, Store(cfg.db_path), FakeMuse(), TurnQueue(3, 5))
        async with TestClient(TestServer(app)) as c:
            for path in ("/setup", "/setup/preflight", "/setup/static/setup.css"):
                assert (await c.get(path)).status in (401, 404), path
            r = await c.post("/setup/login", data={"token": "x"})
            assert r.status in (401, 404) and r.content_type == "application/json"

    run(go())


def test_static_assets(tmp_path):
    async def go():
        async with Wiz(tmp_path) as w:
            css = await w.c.get("/setup/static/setup.css")
            assert css.status == 200 and css.content_type == "text/css"
            assert (await w.c.get("/setup/static/setup.js")).status == 200
            assert (await w.c.get("/setup/static/..%2fapp.py")).status == 404

    run(go())


def test_experimental_disabled_by_default(tmp_path):
    async def go():
        async with Wiz(tmp_path) as w:
            await w.login()
            assert "Disabled" in await (await w.c.get("/setup/mode")).text()
            r = await w.post("/setup/mode", {"mode": "experimental"})
            assert "disabled in the configuration" in await r.text()
            assert (await w.c.get("/setup/experimental")).status == 404
            assert (await w.post("/setup/experimental/send", {"contact": "x@example.com"})).status == 404

    run(go())


# ----------------------------------------------------------------------------- fake unofficial server
class FakeHatch:
    def __init__(self, two_factor=True):
        self.calls: list[tuple[str, dict, str]] = []
        self.two_factor = two_factor

    def app(self):
        app = web.Application()

        async def h(request):
            body = await request.json() if request.can_read_body else {}
            path = request.path
            self.calls.append((path, body, request.headers.get("Authorization", "")))
            if path == "/hatch/auth/start":
                return web.json_response({"access_token": "temp-login"})
            if path == "/hatch/auth/login_options":
                return web.json_response({"options": ["otp"]})
            if path == "/hatch/auth/send_otp":
                return web.json_response({"auth_state": "otp-state"})
            if path == "/hatch/auth/confirm_otp":
                if body.get("otp_code") != "123456":
                    return web.json_response({"error": "bad code"}, status=400)
                if self.two_factor:
                    return web.json_response(
                        {
                            "two_factor_required": True,
                            "two_factor_state": "2fa",
                            "two_factor_methods": [{"method_id": "totp", "method_type": "Authenticator app"}],
                        }
                    )
                return web.json_response({"abra_access_token": "user-session", "abra_user_id": "u1"})
            if path == "/hatch/auth/two_factor":
                assert body["two_factor_state"] == "2fa" and body["code"] == "654321"
                return web.json_response({"abra_access_token": "user-session", "abra_user_id": "u1"})
            if path == "/device_token/mint":
                assert request.headers["Authorization"] == "Bearer user-session"
                return web.json_response(
                    {"payload": {"access_token": "device-access-9", "refresh_token": "hatch_refresh:r9"}}
                )
            if path == "/fetch_vms":
                return web.json_response({"vm_list": [{"vm_id": "vm1"}]})
            return web.json_response({}, status=404)

        app.router.add_route("*", "/{tail:.*}", h)
        return app


def test_experimental_flow_against_fake_server(tmp_path):
    async def go():
        hatch = FakeHatch()
        server = TestServer(hatch.app())
        await server.start_server()
        base = str(server.make_url("")).rstrip("/")
        ep = Endpoints(auth_base=base, device_base=base)
        try:
            async with Wiz(tmp_path, experimental=True, endpoints=ep) as w:
                (w.state / "sdk_token").write_text(SDK)
                await w.login()
                page = await (await w.c.get("/setup/experimental")).text()
                assert "terms-eu-uk" in page and "sdk-terms" in page and "I UNDERSTAND THE RISK" in page
                # steps refuse to run before the phrase
                await w.post("/setup/experimental/send", {"contact": "person@example.com"})
                assert not hatch.calls
                r = await w.post("/setup/experimental/accept", {"phrase": "yes"})
                assert "does not match" in await r.text()
                await w.post("/setup/experimental/accept", {"phrase": "I UNDERSTAND THE RISK"})
                r = await w.post("/setup/experimental/send", {"contact": "person@example.com"})
                assert "Code sent" in await r.text()
                r = await w.post("/setup/experimental/confirm", {"code": "000000"})
                assert "HTTP 400" in await r.text()
                assert "person@example.com" not in await r.text()
                # a failed confirm keeps the attempt; start a new one
                r = await w.post("/setup/experimental/send", {"contact": "person@example.com"})
                r = await w.post("/setup/experimental/confirm", {"code": "123456"})
                assert "second factor" in (await r.text()).lower()
                r = await w.post("/setup/experimental/two-factor", {"method": "totp", "code": "654321"})
                assert "Signed in" in await r.text()
                r = await w.post("/setup/experimental/finish", {})
                assert "Pairing created" in await r.text()
                saved = json.loads((w.state / "pairing.json").read_text())
                assert saved["access_token"] == "device-access-9" and saved["node_id"].startswith("homelink-")
                assert set(saved) == {
                    "access_token",
                    "refresh_token",
                    "token_type",
                    "api_url",
                    "api_url_v2",
                    "noise_host",
                    "access_token_saved_at",
                    "node_id",
                }
                assert stat.S_IMODE((w.state / "pairing.json").stat().st_mode) == 0o600
                mint = [c for c in hatch.calls if c[0] == "/device_token/mint"][0]
                assert mint[1]["device_id"] == saved["node_id"]
                assert (
                    json.loads((w.state / "identity.json").read_text())["mac"]
                    .replace(":", "")
                    .endswith(saved["node_id"][-6:])
                )
                # nothing secret on disk besides pairing.json / sdk_token, nothing secret in the audit log
                for p in w.cfg.data_dir.rglob("*"):
                    if p.is_file() and p.name != "gateway.db":
                        assert not any(s in p.read_text(errors="ignore") for s in SECRETS), p
                # the user session and OTP state were dropped from memory
                sess = list(w.c.server.app[setup_web.K_SESSIONS]._items.values())[0]
                assert "exp" not in sess.data
        finally:
            await server.close()

    run(go())


def test_experimental_refuses_to_overwrite_pairing(tmp_path):
    async def go():
        async with Wiz(tmp_path, paired=True, experimental=True) as w:
            before = (w.state / "pairing.json").read_bytes()
            await w.login()
            await w.post("/setup/experimental/accept", {"phrase": "I UNDERSTAND THE RISK"})
            page = await (await w.c.get("/setup/experimental")).text()
            assert "already paired" in page and 'action="/setup/experimental/send"' not in page
            assert (w.state / "pairing.json").read_bytes() == before

    run(go())


def test_endpoints_require_https_except_loopback():
    Endpoints(auth_base="http://127.0.0.1:1", device_base="https://api.muse.ai").check()
    with pytest.raises(ValueError):
        Endpoints(auth_base="http://example.com").check()


# ----------------------------------------------------------------------------- pairing tools + CLI
def test_import_pairing_backup_and_force(tmp_path):
    state, backups = tmp_path / "s", tmp_path / "b"
    pairing_tools.import_pairing(state, backups, pairing=PAIRING, fetch=ok_fetch)
    with pytest.raises(pairing_tools.PairingError, match="already present"):
        pairing_tools.import_pairing(state, backups, pairing={**PAIRING, "access_token": "new"}, fetch=ok_fetch)
    res = pairing_tools.import_pairing(
        state, backups, pairing={**PAIRING, "access_token": "new"}, fetch=ok_fetch, force=True
    )
    assert json.loads((state / "pairing.json").read_text())["access_token"] == "new"
    old = json.loads((backups / os.path.basename(res["backup"]) / "pairing.json").read_text())
    assert old["access_token"] == PAIRING["access_token"]
    assert stat.S_IMODE((backups / os.path.basename(res["backup"]) / "pairing.json").stat().st_mode) == 0o600


def test_validation_rejects_foreign_hosts_and_bad_tokens():
    assert "api_url_v2 is not a known Muse API origin" in pairing_tools.validate_pairing(
        {**PAIRING, "api_url_v2": "https://evil.example"}
    )
    assert pairing_tools.validate_pairing({**PAIRING, "noise_host": "evil.example"})
    assert pairing_tools.validate_pairing([]) == ["pairing must be a JSON object"]
    assert pairing_tools.validate_sdk_token("mgst_short")
    assert not pairing_tools.validate_sdk_token(SDK)
    no_node = {k: v for k, v in PAIRING.items() if k != "node_id"}
    with pytest.raises(pairing_tools.PairingError, match="no node_id"):
        pairing_tools.import_pairing(Path("/nonexistent-dir"), Path("/nonexistent-b"), pairing=no_node, fetch=ok_fetch)


def _cli_env(monkeypatch, tmp_path):
    monkeypatch.setenv("MGW_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MUSEGADGET_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("MGW_EXPERIMENTAL_LOGIN", raising=False)
    (tmp_path / "data").mkdir()


def test_cli_setup_and_import(monkeypatch, tmp_path, capsys):
    _cli_env(monkeypatch, tmp_path)
    out = tmp_path / "setup.token"
    assert admin_cli.main(["setup", "--out", str(out)]) == 0
    printed = capsys.readouterr().out
    token = out.read_text().strip()
    assert token.startswith("mgws_") and token not in printed and "ssh -N -L 8791:127.0.0.1:8791" in printed
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    assert admin_cli.main(["setup-close"]) == 0
    assert admin_cli.main(["setup", "--if-open"]) == 0 and "closed" in capsys.readouterr().out
    assert admin_cli.main(["setup"]) == 2
    assert admin_cli.main(["setup", "--reopen"]) == 0
    capsys.readouterr()
    pf = tmp_path / "p.json"
    pf.write_text(json.dumps(PAIRING))
    monkeypatch.setattr(pairing_tools, "default_fetcher", ok_fetch)
    assert admin_cli.main(["import-pairing", str(pf)]) == 0
    assert admin_cli.main(["import-pairing", str(pf)]) == 1
    assert "already present" in capsys.readouterr().err
    assert admin_cli.main(["pairing-status"]) == 0
    status = capsys.readouterr().out
    assert '"paired": true' in status and "device-access" not in status
    assert admin_cli.main(["experimental-login"]) == 2


def test_manage_pairing_refresh_rewrites_tokens(monkeypatch, tmp_path):
    from musegadget import muse_api

    from muse_gateway.muse import MuseError, MuseLink

    state = tmp_path / "state"
    state.mkdir()
    (state / "pairing.json").write_text(json.dumps(PAIRING))
    link = MuseLink(Config(data_dir=tmp_path, muse_state_dir=state, manage_pairing=True))
    seen = {}

    def refresh(refresh_token, device_id, root, sdk_token=None):
        seen.update(refresh=refresh_token, device=device_id)
        return {"access_token": "device-access-2", "refresh_token": "hatch_refresh:r2"}, 200

    monkeypatch.setattr(muse_api, "refresh_device_token", refresh)
    fresh = link._refresh(dict(PAIRING), "homelink-abcdef", "https://api.muse.ai")
    saved = json.loads((state / "pairing.json").read_text())
    assert saved["access_token"] == fresh["access_token"] == "device-access-2"
    assert seen == {"refresh": "hatch_refresh:r1", "device": "homelink-abcdef"}
    assert stat.S_IMODE((state / "pairing.json").stat().st_mode) == 0o600
    monkeypatch.setattr(muse_api, "refresh_device_token", lambda *a, **k: (None, 401))
    with pytest.raises(MuseError):
        link._refresh(dict(PAIRING), "homelink-abcdef", "https://api.muse.ai")
    assert json.loads((state / "pairing.json").read_text())["access_token"] == "device-access-2"
