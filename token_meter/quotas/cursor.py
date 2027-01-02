"""Cursor account quota parsing and bounded acquisition."""

import base64
import contextlib
import json
import re
import ssl
import time

from .base import QuotaUnavailable
from .common import (
    quota_coverage_note,
    quota_number,
    quota_provider,
    quota_timestamp,
    quota_window,
)


def _is_encryption_at_rest_enabled(value):
    if isinstance(value, memoryview):
        value = value.tobytes()
    if isinstance(value, bytes):
        try:
            value = value.decode("utf-8", "replace")
        except UnicodeDecodeError:  # pragma: no cover - "replace" never raises
            return False
    if isinstance(value, bool):
        return bool(value)
    if isinstance(value, (int, float)):
        return value != 0
    if not isinstance(value, str):
        return False
    text = value.strip().strip('"').lower()
    if text in ("true", "1", "yes", "on", "enabled"):
        return True
    try:
        decoded = json.loads(value)
    except (ValueError, json.JSONDecodeError):
        return False
    if isinstance(decoded, bool):
        return decoded
    if isinstance(decoded, (int, float)):
        return decoded != 0
    if isinstance(decoded, dict):
        for key in ("enabled", "value"):
            if key in decoded:
                return _is_encryption_at_rest_enabled(decoded[key])
    return False


def auth_session(connection_factory, database_errors, now=None):
    try:
        with contextlib.closing(connection_factory()) as connection:
            rows = connection.execute(
                "SELECT key, value FROM ItemTable WHERE key IN (?, ?)",
                (
                    "cursorAuth/accessToken",
                    "cursor.storage.authTokenEncryptionAtRest",
                ),
            ).fetchall()
    except database_errors:
        raise QuotaUnavailable("Cursor is not signed in locally.") from None
    row_by_key = {str(key): value for key, value in rows or ()}
    access_token = row_by_key.get("cursorAuth/accessToken")
    encryption_flag = row_by_key.get("cursor.storage.authTokenEncryptionAtRest")
    if access_token is None:
        raise QuotaUnavailable("Cursor is not signed in locally.")
    if isinstance(access_token, memoryview):
        access_token = access_token.tobytes()
    if isinstance(access_token, bytes):
        access_token = access_token.decode("utf-8", "replace")
    if not isinstance(access_token, str) or not access_token.strip():
        raise QuotaUnavailable("Cursor is not signed in locally.")
    encrypted_at_rest = _is_encryption_at_rest_enabled(encryption_flag)
    if encrypted_at_rest or "." not in access_token:
        raise QuotaUnavailable(
            "Cursor encrypts local authentication tokens at rest, so local "
            "quota cannot be read from state.vscdb."
        )
    try:
        parts = access_token.split(".")
        encoded = parts[1] + "=" * ((4 - len(parts[1]) % 4) % 4)
        payload = json.loads(base64.urlsafe_b64decode(encoded.encode("ascii")))
        user_id = str(payload.get("sub") or "").split("|")[-1]
        expires_at = quota_timestamp(payload.get("exp"))
    except (IndexError, ValueError, UnicodeError, json.JSONDecodeError):
        raise QuotaUnavailable("Cursor local authentication is invalid.") from None
    if not user_id or not re.fullmatch(r"[A-Za-z0-9._-]+", user_id):
        raise QuotaUnavailable("Cursor local authentication is invalid.")
    current = float(now if now is not None else time.time())
    if expires_at is None or expires_at <= current + 60:
        raise QuotaUnavailable("Cursor authentication needs to be refreshed.")
    return access_token, user_id


def parse_quota(payload, now=None):
    individual = (
        payload.get("individualUsage")
        if isinstance(payload.get("individualUsage"), dict) else {}
    )
    team = payload.get("teamUsage") if isinstance(payload.get("teamUsage"), dict) else {}
    candidates = (
        (individual.get("plan"), "Plan"),
        (individual.get("overall"), "Plan"),
        (team.get("pooled"), "Team plan"),
    )
    selected, label = None, "Plan"
    for value, candidate_label in candidates:
        if not isinstance(value, dict):
            continue
        used, limit = quota_number(value.get("used")), quota_number(value.get("limit"))
        if used is not None and limit is not None and limit > 0:
            selected, label = (used, limit), candidate_label
            break
    plan = str(payload.get("membershipType") or payload.get("limitType") or "")
    coverage_note = quota_coverage_note("Cursor", ["Session", "Weekly"])
    if not selected:
        reason = (
            "Cursor reports an unlimited plan without a usage cap."
            if payload.get("isUnlimited")
            else "This Cursor account does not report a capped plan window."
        )
        return quota_provider(
            "cursor", "Cursor", "unavailable", "Cursor account API", plan=plan,
            error=reason, coverage_note=coverage_note,
        )
    start = quota_timestamp(payload.get("billingCycleStart"))
    end = quota_timestamp(payload.get("billingCycleEnd"))
    duration = end - start if start is not None and end is not None and end > start else None
    used, limit = selected
    window = quota_window(
        "cursor", "cursor-plan", "monthly", label, used / limit * 100.0,
        window_seconds=duration, reset_at=end, now=now,
    )
    return quota_provider(
        "cursor", "Cursor", "ok", "Cursor account API", windows=[window], plan=plan,
        coverage_note=coverage_note,
    )


def load_quota(auth_session_loader, http_json, now=None, opener=None):
    access_token, user_id = auth_session_loader(now=now)
    try:
        payload = http_json(
            "https://cursor.com/api/usage-summary",
            headers={
                "Accept": "application/json",
                "Cookie": "WorkosCursorSessionToken={}%3A%3A{}".format(
                    user_id, access_token
                ),
                "User-Agent": "TokenMeter/0.1",
            },
            opener=opener,
        )
    except (ssl.SSLError, OSError):
        raise QuotaUnavailable(
            "Cursor's usage service could not be reached (network or TLS)."
        ) from None
    return parse_quota(payload, now=now)
