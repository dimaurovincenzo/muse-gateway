"""Pairing files of the Muse Gadget SDK: status, validation, live verification and safe installation.

Used by the setup wizard and by ``muse-gateway-admin import-pairing``. Nothing here prints or logs
credential values: summaries carry only presence flags, node ids and SHA-256 fingerprints.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import time
from collections.abc import Callable, Iterator
from pathlib import Path

from .setup_state import write_private_json

PAIRING_FILE = "pairing.json"
IDENTITY_FILE = "identity.json"
SDK_TOKEN_FILE = "sdk_token"
LOCK_FILE = ".owner.lock"  # the SDK takes the same lock while it saves a pairing
MAX_FILE_BYTES = 64 * 1024

SDK_TOKEN_RE = re.compile(r"mgst_[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048]")
MAC_RE = re.compile(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}")
NODE_ID_RE = re.compile(r"[a-z]+-[0-9a-f]{6}")
API_URLS = ("https://api.muse.ai", "https://hatch-api.meta.ai")
NOISE_HOSTS = ("hatch.metaaivm.com",)

# (vms, http_status) for a device access token; patched in tests.
VmFetcher = Callable[[str, str], tuple[list[dict], int | None]]


class PairingError(Exception):
    pass


def fingerprint(secret: str | None) -> str:
    if not secret:
        return "none"
    return f"{len(secret)} chars, sha256 {hashlib.sha256(secret.encode()).hexdigest()[:8]}"


def _read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def writable(state_dir: Path) -> bool:
    """Whether this process may write the state dir (false under the service sandbox by default)."""
    target = state_dir if state_dir.exists() else state_dir.parent
    return os.access(target, os.W_OK)


def validate_pairing(record: object) -> list[str]:
    """Problems with a pairing record, described without credential values. Empty list = valid shape."""
    if not isinstance(record, dict):
        return ["pairing must be a JSON object"]
    problems = []
    for key in ("access_token", "refresh_token"):
        value = record.get(key)
        if not isinstance(value, str) or not value.strip():
            problems.append(f"missing {key}")
        elif len(value) > 8192:
            problems.append(f"{key} is too long")
    stamp = record.get("access_token_saved_at", 0)
    if type(stamp) not in (int, float) or not 0 <= stamp < float("inf"):
        problems.append("access_token_saved_at must be a number")
    for key in ("api_url", "api_url_v2"):
        value = record.get(key)
        if value not in (None, "") and value not in API_URLS:
            problems.append(f"{key} is not a known Muse API origin")
    host = record.get("noise_host")
    if host not in (None, "") and host not in NOISE_HOSTS:
        problems.append("noise_host is not a known Muse host")
    node = record.get("node_id")
    if node is not None and not (isinstance(node, str) and NODE_ID_RE.fullmatch(node)):
        problems.append("node_id has an unexpected format")
    return problems


def validate_identity(record: object) -> list[str]:
    if not isinstance(record, dict) or not isinstance(record.get("mac"), str) or not MAC_RE.fullmatch(record["mac"]):
        return ["identity.json must contain a lowercase MAC address in 'mac'"]
    return []


def validate_sdk_token(token: str) -> list[str]:
    return (
        []
        if SDK_TOKEN_RE.fullmatch(token.strip())
        else ["the SDK token is not valid; copy it again from gadgets.muse.ai"]
    )


def default_fetcher(access_token: str, api_url_v2: str) -> tuple[list[dict], int | None]:
    from musegadget import muse_api

    return muse_api.fetch_vms_with_status(access_token, muse_api.api_root(api_url_v2))


def verify_pairing(record: dict, fetch: VmFetcher | None = None) -> dict:
    """Live check, as the SDK does before it saves a pairing: the device token must list at least one VM."""
    vms, status = (fetch or default_fetcher)(record["access_token"], record.get("api_url_v2") or "")
    if status == 401:
        raise PairingError("Muse rejected the device token (HTTP 401): pair the device again")
    if status != 200:
        raise PairingError(f"VM lookup failed (HTTP {status if status is not None else 'no response'})")
    if not vms:
        raise PairingError("the account has no Muse VM for this device")
    return {"vms": len(vms)}


def node_id_of(state_dir: Path, pairing: dict | None = None) -> str | None:
    pairing = pairing if pairing is not None else _read_json(state_dir / PAIRING_FILE)
    node = (pairing or {}).get("node_id")
    if isinstance(node, str) and NODE_ID_RE.fullmatch(node):
        return node
    ident = _read_json(state_dir / IDENTITY_FILE) or {}
    mac = ident.get("mac")
    if isinstance(mac, str) and MAC_RE.fullmatch(mac):
        return "homelink-" + mac.replace(":", "")[-6:]
    return None


def status(state_dir: Path) -> dict:
    """What the wizard and the CLI show: no secrets, only presence, node id, age and fingerprints."""
    out: dict = {"state_dir": str(state_dir), "readable": True, "writable": writable(state_dir)}
    try:
        pairing = _read_json(state_dir / PAIRING_FILE) if (state_dir / PAIRING_FILE).exists() else None
        has_identity = (state_dir / IDENTITY_FILE).exists()
        sdk_path = state_dir / SDK_TOKEN_FILE
        sdk = sdk_path.read_text(encoding="utf-8").strip() if sdk_path.exists() else ""
    except PermissionError:
        out.update(readable=False, paired=False)
        return out
    problems = validate_pairing(pairing) if pairing is not None else ["no pairing"]
    out.update(
        paired=pairing is not None and not problems,
        problems=problems if pairing is not None else [],
        identity=has_identity,
        node_id=node_id_of(state_dir, pairing),
        sdk_token=fingerprint(sdk) if sdk else "none",
        sdk_token_env=bool(os.environ.get("MUSEGADGET_SDK_TOKEN")),
    )
    if pairing and isinstance(pairing.get("access_token_saved_at"), (int, float)):
        out["token_age_hours"] = round((time.time() - pairing["access_token_saved_at"]) / 3600, 1)
    return out


@contextlib.contextmanager
def _locked(state_dir: Path) -> Iterator[None]:
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(state_dir / LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _backup(state_dir: Path, backups_dir: Path, names: list[str]) -> Path | None:
    present = [n for n in names if (state_dir / n).exists()]
    if not present:
        return None
    target = backups_dir / time.strftime("%Y%m%d-%H%M%S")
    target.mkdir(mode=0o700, parents=True, exist_ok=False)
    for n in present:
        shutil.copy2(state_dir / n, target / n)
        os.chmod(target / n, 0o600)
    return target


def _write_text_private(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def install(
    state_dir: Path,
    backups_dir: Path,
    *,
    pairing: dict | None = None,
    identity: dict | None = None,
    sdk_token: str | None = None,
    force: bool = False,
) -> dict:
    """Write the given files (0600, atomic) after backing up any file they replace.

    Refuses to replace an existing pairing or identity unless ``force``: the default never overwrites a
    working setup. Backups go to ``backups_dir`` (outside the SDK state dir, which the SDK may sweep).
    """
    names = []
    if pairing is not None:
        names.append(PAIRING_FILE)
    if identity is not None:
        names.append(IDENTITY_FILE)
    if sdk_token is not None:
        names.append(SDK_TOKEN_FILE)
    if not names:
        raise PairingError("nothing to install")
    with _locked(state_dir):
        existing = [n for n in names if (state_dir / n).exists() and n != SDK_TOKEN_FILE]
        if existing and not force:
            raise PairingError(
                f"{', '.join(existing)} already present in {state_dir}; use --force to replace (a backup is kept)"
            )
        backup = _backup(state_dir, backups_dir, names)
        if identity is not None:
            write_private_json(state_dir / IDENTITY_FILE, identity)
        if sdk_token is not None:
            _write_text_private(state_dir / SDK_TOKEN_FILE, sdk_token.strip() + "\n")
        if pairing is not None:
            write_private_json(state_dir / PAIRING_FILE, pairing)  # last: the device counts as paired only now
    return {"installed": names, "backup": str(backup) if backup else None}


def load_file(path: Path, kind: str) -> dict | str:
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            raise PairingError(f"{path.name} is too large")
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise PairingError(f"cannot read {path}: {exc.strerror}") from exc
    return parse(raw, kind)


def parse(raw: str, kind: str) -> dict | str:
    if kind == "sdk_token":
        token = raw.strip()
        problems = validate_sdk_token(token)
        if problems:
            raise PairingError(problems[0])
        return token
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise PairingError(f"{kind} is not valid JSON") from exc
    problems = validate_pairing(data) if kind == "pairing" else validate_identity(data)
    if problems:
        raise PairingError(f"{kind}: " + "; ".join(problems))
    return data


def import_pairing(
    state_dir: Path,
    backups_dir: Path,
    *,
    pairing: dict,
    identity: dict | None = None,
    sdk_token: str | None = None,
    force: bool = False,
    fetch: VmFetcher | None = None,
) -> dict:
    """Validate, verify live (fetch_vms), then install. Nothing is written if any step fails."""
    for label, problems in (
        ("pairing", validate_pairing(pairing)),
        ("identity", validate_identity(identity) if identity is not None else []),
        ("sdk_token", validate_sdk_token(sdk_token) if sdk_token is not None else []),
    ):
        if problems:
            raise PairingError(f"{label}: " + "; ".join(problems))
    if identity is None and not (state_dir / IDENTITY_FILE).exists() and not pairing.get("node_id"):
        raise PairingError("pairing has no node_id and no identity.json was given: import identity.json too")
    checked = verify_pairing(pairing, fetch)
    result = install(state_dir, backups_dir, pairing=pairing, identity=identity, sdk_token=sdk_token, force=force)
    result.update(checked)
    return result


def audit(path: Path, event: str, **fields: object) -> None:
    """Append one JSON line to the audit log (0600). Callers pass outcomes and kinds, never secrets."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    line = json.dumps({"ts": int(time.time()), "event": event, **fields}, ensure_ascii=False)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as f:
        f.write(line + "\n")
