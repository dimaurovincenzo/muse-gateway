from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _f(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    return float(raw) if raw else default


def _i(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    return int(raw) if raw else default


def _s(name: str, default: str) -> str:
    raw = os.environ.get(name)
    return raw.strip() if raw is not None and raw.strip() else default


def _b(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


# Texts sent to Muse (overridable from the environment). {name}/{extra}/{system} are placeholders.
DEFAULT_INTRO = (
    '[Muse Gateway] This is a side chat dedicated to the API service "{name}". '
    "Messages in this chat come from a software service through an API. {extra}Reply only: ready"
)
DEFAULT_SPEECH_PROMPT = (
    "Read the following text aloud exactly as written, word for word, without adding, "
    "removing or commenting anything:\n\n"
)
DEFAULT_TRANSCRIBE_PROMPT = "Transcribe this audio verbatim in its original language. Output only the transcript."
DEFAULT_SYSTEM_PREFIX = "[Service instructions for this chat: {system}]\n\n"


@dataclass(frozen=True)
class Config:
    host: str = "127.0.0.1"
    port: int = 8790
    admin_port: int = 8791
    data_dir: Path = Path("/var/lib/muse-gateway")
    admin_token_file: Path = Path("/etc/muse-gateway/admin.token")
    vm_id: str = ""
    device_name: str = "Muse Gateway"
    turn_timeout_s: float = 300.0
    max_concurrent_turns: int = 3
    queue_wait_s: float = 120.0
    voice_quiet_s: float = 4.5
    voice_linger_max_s: float = 100.0
    text_quiet_s: float = 2.5
    # No stream activity for this long during a turn: check the chat history, which is authoritative.
    stall_check_s: float = 12.0
    rate_per_min: float = 30.0
    rate_burst: int = 10
    max_body_mb: int = 12
    public_prefix: str = ""
    user_agent: str = "muse-gateway"
    chat_intro: str = DEFAULT_INTRO
    speech_prompt: str = DEFAULT_SPEECH_PROMPT
    transcribe_prompt: str = DEFAULT_TRANSCRIBE_PROMPT
    system_prefix: str = DEFAULT_SYSTEM_PREFIX
    # Muse Gadget SDK state directory (pairing.json, identity.json, sdk_token). The SDK reads the same variable.
    muse_state_dir: Path = Path("/var/lib/musegadget")
    # Refresh and rewrite the device tokens in muse_state_dir. Leave 0 when the musegadget service owns that
    # directory (it already refreshes them); set 1 for a directory only the gateway uses.
    manage_pairing: bool = False
    # Unofficial phone-less login (experimental, off by default). See docs/setup.md before enabling it.
    experimental_login: bool = False

    @property
    def db_path(self) -> Path:
        return self.data_dir / "gateway.db"

    @property
    def files_dir(self) -> Path:
        return self.data_dir / "files"

    @property
    def setup_file(self) -> Path:
        return self.data_dir / "setup.json"

    @property
    def audit_file(self) -> Path:
        return self.data_dir / "audit.log"

    @property
    def backups_dir(self) -> Path:
        return self.data_dir / "pairing-backups"

    @classmethod
    def from_env(cls) -> Config:
        return cls(
            host=_s("MGW_HOST", "127.0.0.1"),
            port=_i("MGW_PORT", 8790),
            admin_port=_i("MGW_ADMIN_PORT", 8791),
            data_dir=Path(_s("MGW_DATA_DIR", "/var/lib/muse-gateway")),
            admin_token_file=Path(_s("MGW_ADMIN_TOKEN_FILE", "/etc/muse-gateway/admin.token")),
            vm_id=os.environ.get("MGW_VM_ID", "").strip(),
            device_name=_s("MGW_DEVICE_NAME", "Muse Gateway"),
            turn_timeout_s=_f("MGW_TURN_TIMEOUT_S", 300.0),
            max_concurrent_turns=_i("MGW_MAX_CONCURRENT_TURNS", 3),
            queue_wait_s=_f("MGW_QUEUE_WAIT_S", 120.0),
            voice_quiet_s=_f("MGW_VOICE_QUIET_S", 4.5),
            voice_linger_max_s=_f("MGW_VOICE_LINGER_MAX_S", 100.0),
            text_quiet_s=_f("MGW_TEXT_QUIET_S", 2.5),
            stall_check_s=_f("MGW_STALL_CHECK_S", 12.0),
            rate_per_min=_f("MGW_RATE_PER_MIN", 30.0),
            rate_burst=_i("MGW_RATE_BURST", 10),
            max_body_mb=_i("MGW_MAX_BODY_MB", 12),
            public_prefix=os.environ.get("MGW_PUBLIC_PREFIX", "").strip().rstrip("/"),
            user_agent=_s("MGW_HTTP_USER_AGENT", "muse-gateway"),
            chat_intro=_s("MGW_CHAT_INTRO", DEFAULT_INTRO),
            speech_prompt=_s("MGW_SPEECH_PROMPT", DEFAULT_SPEECH_PROMPT),
            transcribe_prompt=_s("MGW_TRANSCRIBE_PROMPT", DEFAULT_TRANSCRIBE_PROMPT),
            system_prefix=_s("MGW_SYSTEM_PREFIX", DEFAULT_SYSTEM_PREFIX),
            muse_state_dir=Path(_s("MUSEGADGET_STATE_DIR", "/var/lib/musegadget")),
            manage_pairing=_b("MGW_MANAGE_PAIRING"),
            experimental_login=_b("MGW_EXPERIMENTAL_LOGIN"),
        )
