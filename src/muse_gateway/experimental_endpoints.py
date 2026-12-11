"""UNOFFICIAL endpoints used only by the experimental phone-less login.

These are internal Muse/Meta endpoints observed from the Muse mobile app by third parties. They are not
part of the Muse Gadget SDK, not documented, not supported, and may change or disappear at any time.
Using them may breach the Muse Supplemental Terms for the EU/UK (https://muse.ai/terms-eu-uk) and the
SDK token terms (https://gadgets.muse.ai/sdk-terms). Everything that names them lives in this module so
it can be reviewed, overridden or removed in one place.

Overrides (for tests or if the endpoints move): MGW_EXP_AUTH_BASE, MGW_EXP_DEVICE_BASE.
Plain http is refused except towards a loopback address (test servers).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from urllib.parse import urlsplit

DEFAULT_AUTH_BASE = "https://hatch-api.meta.ai"
DEFAULT_DEVICE_BASE = "https://api.muse.ai"
API_VERSION = "1.0.0"


@dataclass(frozen=True)
class Endpoints:
    auth_base: str = DEFAULT_AUTH_BASE
    device_base: str = DEFAULT_DEVICE_BASE
    start: str = "/hatch/auth/start"
    login_options: str = "/hatch/auth/login_options"
    send_otp: str = "/hatch/auth/send_otp"
    confirm_otp: str = "/hatch/auth/confirm_otp"
    select_account: str = "/hatch/auth/select_account"
    two_factor: str = "/hatch/auth/two_factor"
    two_factor_send: str = "/hatch/auth/two_factor/send_code"
    mint: str = "/device_token/mint"
    fetch_vms: str = "/fetch_vms"

    @classmethod
    def from_env(cls) -> Endpoints:
        ep = cls(
            auth_base=os.environ.get("MGW_EXP_AUTH_BASE", "").strip().rstrip("/") or DEFAULT_AUTH_BASE,
            device_base=os.environ.get("MGW_EXP_DEVICE_BASE", "").strip().rstrip("/") or DEFAULT_DEVICE_BASE,
        )
        ep.check()
        return ep

    def check(self) -> None:
        for base in (self.auth_base, self.device_base):
            parts = urlsplit(base)
            loopback = parts.hostname in ("127.0.0.1", "::1", "localhost")
            if parts.scheme != "https" and not (parts.scheme == "http" and loopback):
                raise ValueError(f"endpoint base must be https: {base}")
