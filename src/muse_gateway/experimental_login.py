"""EXPERIMENTAL, UNOFFICIAL phone-less login: email/phone + one-time code, then a device token is minted.

Off by default (MGW_EXPERIMENTAL_LOGIN=1 enables it) and reachable only from the loopback admin listener
or the admin CLI, never from the public API. This is an independent implementation written from a
protocol description; it does not reuse code from other projects.

Secret handling:
- the contact point and the one-time codes are sent once and never stored or logged;
- the temporary login token and the user session token live only in this object, in memory, and are
  wiped right after the device token is minted (or on any failure, or when the flow is abandoned);
- the only thing written to disk is the resulting pairing.json (0600), through pairing_tools.install;
- the audit log records steps and outcomes only.

The gadget node id used for the mint is the gateway's own identity (identity.json in the Muse state dir,
created if missing), never the phone's or another device's.
"""

from __future__ import annotations

import time
import uuid
from pathlib import Path

import aiohttp

from . import pairing_tools
from .experimental_endpoints import API_VERSION, Endpoints

RISK_PHRASE = "I UNDERSTAND THE RISK"
TERMS_EU_UK = "https://muse.ai/terms-eu-uk"
TERMS_SDK = "https://gadgets.muse.ai/sdk-terms"
TIMEOUT = aiohttp.ClientTimeout(total=20)
FLOW_TTL_S = 15 * 60

TERMINAL_PHASES = {
    "checkpoint_required": "Meta asked for a security checkpoint: finish it in the Muse app, then retry.",
    "registration_completion_required": "The account must finish sign-up in the Muse app first.",
    "additional_login_step_required": "The server asked for a login step this tool does not support.",
}


class ExperimentalError(Exception):
    pass


class ExperimentalLogin:
    """One login attempt. Create a new object per attempt; call wipe() when done."""

    def __init__(self, endpoints: Endpoints, user_agent: str = "muse-gateway"):
        self.ep = endpoints
        self.user_agent = user_agent
        self.phase = "new"
        self.started = time.monotonic()
        self._login_device_id = str(uuid.uuid4())  # random per attempt, never reused
        self._temp_token = ""
        self._auth_state = ""
        self._pending: dict = {}
        self._session_token = ""

    # ------------------------------------------------------------------ helpers
    @property
    def expired(self) -> bool:
        return time.monotonic() - self.started > FLOW_TTL_S

    def wipe(self) -> None:
        self._temp_token = self._auth_state = self._session_token = ""
        self._pending = {}

    async def _post(self, base: str, path: str, body: dict, bearer: str) -> dict:
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "X-API-Version": API_VERSION,
            "User-Agent": self.user_agent,
        }
        if bearer:
            headers["Authorization"] = f"Bearer {bearer}"
        try:
            async with aiohttp.ClientSession(timeout=TIMEOUT) as s:
                async with s.post(base + path, json=body, headers=headers) as r:
                    if r.status >= 400:
                        # The body may echo the contact point: never surface it.
                        raise ExperimentalError(f"{path} failed: HTTP {r.status}")
                    data = await r.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError) as exc:
            raise ExperimentalError(f"{path} failed: {type(exc).__name__}") from exc
        except ValueError as exc:
            raise ExperimentalError(f"{path} returned invalid JSON") from exc
        if isinstance(data, dict) and isinstance(data.get("payload"), dict):
            data = data["payload"]
        if not isinstance(data, dict):
            raise ExperimentalError(f"{path} returned an unexpected response")
        return data

    def _require(self, *phases: str) -> None:
        if self.expired:
            self.wipe()
            raise ExperimentalError("the login attempt expired; start again")
        if self.phase not in phases:
            raise ExperimentalError(f"unexpected step (current: {self.phase})")

    def _accept(self, result: dict) -> str:
        """Pending challenges win over credentials, as the server may send both."""
        self._pending = result
        if result.get("checkpoint_required"):
            self.phase = "checkpoint_required"
        elif result.get("account_selection_required"):
            self.phase = "account_selection_required"
        elif result.get("two_factor_required"):
            self.phase = "two_factor_required"
        elif any(result.get(k) for k in ("requires_birthday", "requires_name", "requires_consent")):
            self.phase = "registration_completion_required"
        elif isinstance(result.get("abra_access_token"), str) and result["abra_access_token"]:
            self._session_token = result["abra_access_token"]
            self._pending = {}
            self._temp_token = self._auth_state = ""
            self.phase = "authenticated"
        else:
            self.phase = "additional_login_step_required"
        if self.phase in TERMINAL_PHASES:
            self.wipe()
            raise ExperimentalError(TERMINAL_PHASES[self.phase])
        return self.phase

    # ------------------------------------------------------------------ public view (no secrets)
    def accounts(self) -> list[dict]:
        return [
            {"ref": str(a.get("account_ref", "")), "label": str(a.get("name") or a.get("account_type") or "account")}
            for a in self._pending.get("accounts", [])
            if isinstance(a, dict) and a.get("account_ref")
        ]

    def two_factor_methods(self) -> list[dict]:
        return [
            {"id": str(m.get("method_id", "")), "type": str(m.get("method_type") or "code")}
            for m in self._pending.get("two_factor_methods", [])
            if isinstance(m, dict) and m.get("method_id")
        ]

    # ------------------------------------------------------------------ steps
    async def send_code(self, contact: str, region: str = "") -> str:
        """Start the login and ask the server to send a one-time code to ``contact`` (email or phone)."""
        self._require("new")
        contact = contact.strip()
        if not contact or len(contact) > 254:
            raise ExperimentalError("enter an email address or a phone number")
        try:
            start = await self._post(
                self.ep.auth_base,
                self.ep.start,
                {"device_id": self._login_device_id, "waterfall_id": str(uuid.uuid4())},
                "",
            )
            self._temp_token = str(start.get("access_token") or "")
            if not self._temp_token:
                raise ExperimentalError("login start returned no temporary token")
            await self._post(self.ep.auth_base, self.ep.login_options, {}, self._temp_token)
            body = {"contact_point": contact}
            if region.strip():
                body["region"] = region.strip()
            sent = await self._post(self.ep.auth_base, self.ep.send_otp, body, self._temp_token)
        except ExperimentalError:
            self.wipe()
            self.phase = "failed"
            raise
        self._auth_state = str(sent.get("auth_state") or "")
        if not self._auth_state:
            self.wipe()
            self.phase = "failed"
            raise ExperimentalError("the server did not accept the contact (no auth state)")
        self.phase = "otp_sent"
        return self.phase

    async def confirm_code(self, code: str) -> str:
        self._require("otp_sent")
        code = code.strip()
        if not code.isdigit() or not 4 <= len(code) <= 10:
            raise ExperimentalError("the code must be 4 to 10 digits")
        result = await self._post(
            self.ep.auth_base,
            self.ep.confirm_otp,
            {"auth_state": self._auth_state, "otp_code": code, "supports_account_selection": True},
            self._temp_token,
        )
        return self._accept(result)

    async def select_account(self, ref: str) -> str:
        self._require("account_selection_required")
        if ref not in [a["ref"] for a in self.accounts()]:
            raise ExperimentalError("that account was not offered by the server")
        result = await self._post(
            self.ep.auth_base,
            self.ep.select_account,
            {"selection_state": self._pending.get("selection_state", ""), "account_ref": ref},
            self._temp_token,
        )
        return self._accept(result)

    async def two_factor(self, method_id: str, code: str = "") -> str:
        self._require("two_factor_required")
        if method_id not in [m["id"] for m in self.two_factor_methods()]:
            raise ExperimentalError("that second-factor method was not offered by the server")
        fields = {"two_factor_state": self._pending.get("two_factor_state", ""), "method_id": method_id}
        if not code:
            await self._post(self.ep.auth_base, self.ep.two_factor_send, fields, self._temp_token)
            return "two_factor_code_sent"
        result = await self._post(
            self.ep.auth_base, self.ep.two_factor, {**fields, "code": code.strip()}, self._temp_token
        )
        return self._accept(result)

    async def mint_pairing(self, sdk_token: str, node_id: str) -> dict:
        """Mint device tokens for ``node_id``, verify them (fetch_vms), return the pairing record.

        The user session token is wiped before this returns, whatever the outcome.
        """
        self._require("authenticated")
        try:
            if pairing_tools.validate_sdk_token(sdk_token):
                raise ExperimentalError("the SDK token is not valid")
            minted = await self._post(
                self.ep.device_base,
                self.ep.mint,
                {"device_id": node_id, "sdk_token": sdk_token.strip()},
                self._session_token,
            )
        finally:
            self.wipe()
            self.phase = "minted"
        access, refresh = minted.get("access_token"), minted.get("refresh_token")
        if not (isinstance(access, str) and access and isinstance(refresh, str) and refresh):
            raise ExperimentalError("the mint response did not contain device tokens")
        await self._verify(access)
        return {
            "access_token": access,
            "refresh_token": refresh,
            "token_type": str(minted.get("token_type") or "Bearer"),
            "api_url": pairing_tools.API_URLS[1],
            "api_url_v2": pairing_tools.API_URLS[0],
            "noise_host": pairing_tools.NOISE_HOSTS[0],
            "access_token_saved_at": int(time.time()),
            "node_id": node_id,
        }

    async def _verify(self, access: str) -> None:
        headers = {"Authorization": f"Bearer {access}", "X-API-Version": API_VERSION, "User-Agent": self.user_agent}
        try:
            async with aiohttp.ClientSession(timeout=TIMEOUT) as s:
                async with s.get(self.ep.device_base + self.ep.fetch_vms, headers=headers) as r:
                    if r.status != 200:
                        raise ExperimentalError(f"the new device token failed the VM check (HTTP {r.status})")
                    data = await r.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            raise ExperimentalError(f"VM check failed: {type(exc).__name__}") from exc
        vms = data.get("vm_list") if isinstance(data, dict) else None
        if not isinstance(vms, list) or not vms:
            raise ExperimentalError("the account has no Muse VM for this device")


def dedicated_node_id(state_dir: Path) -> tuple[str, dict | None]:
    """The gateway's own gadget node id and, if it must be created, the identity record to install."""
    existing = pairing_tools.node_id_of(state_dir)
    if existing:
        return existing, None
    from musegadget import identity

    mac = identity.generate_mac()
    return "homelink-" + mac.replace(":", "")[-6:], {"mac": mac}


async def finish(
    flow: ExperimentalLogin,
    *,
    state_dir: Path,
    backups_dir: Path,
    audit_file: Path,
    sdk_token: str,
    force: bool = False,
) -> dict:
    """Mint, verify and install the pairing (refuses to replace an existing one unless ``force``)."""
    if (state_dir / pairing_tools.PAIRING_FILE).exists() and not force:
        flow.wipe()
        raise ExperimentalError("this host is already paired; nothing was changed")
    node_id, new_identity = dedicated_node_id(state_dir)
    try:
        stored = (state_dir / pairing_tools.SDK_TOKEN_FILE).read_text(encoding="utf-8").strip()
    except OSError:
        stored = ""
    new_sdk = None if stored == sdk_token.strip() else sdk_token
    try:
        record = await flow.mint_pairing(sdk_token, node_id)
        result = pairing_tools.install(
            state_dir, backups_dir, pairing=record, identity=new_identity, sdk_token=new_sdk, force=force
        )
    except (ExperimentalError, pairing_tools.PairingError) as exc:
        pairing_tools.audit(audit_file, "experimental_login", outcome="failed", reason=str(exc)[:120])
        raise
    pairing_tools.audit(audit_file, "experimental_login", outcome="paired", node_id=node_id)
    return {"node_id": node_id, **result}
