#!/usr/bin/env python3
"""Update output/users_registry.json using a username (and optional device ID for single-device lock).

Never reads or modifies auth_config.json, user_id, password_hash, or salt.
The reserved admin account ('vikram') cannot be set to pending, revoked, or removed,
though its device lock can be released via 'unlock' if Admin moves to a new phone.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
from typing import Any, Dict

DEFAULT_REGISTRY_PATH = os.path.join("output", "users_registry.json")
DEFAULT_RESERVED_ADMIN = "vikram"
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
VALID_ACTIONS = ("approve", "pending", "revoke", "remove", "bind", "unlock")


def _now_ist() -> str:
    return dt.datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")


def _clean_text(raw: str, field_name: str, max_len: int, required: bool) -> str:
    cleaned = (raw or "").strip()
    if required and not cleaned:
        raise ValueError(f"{field_name} cannot be empty.")
    if len(cleaned) > max_len:
        raise ValueError(f"{field_name} must be {max_len} characters or fewer.")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError(f"{field_name} cannot contain control characters.")
    return cleaned


def _load_registry(path: str) -> Dict[str, Any]:
    if not os.path.exists(path):
        now_ist = _now_ist()
        return {
            "schema_version": 1,
            "reserved_admin_username": DEFAULT_RESERVED_ADMIN,
            "revision": 0,
            "updated_by_username": DEFAULT_RESERVED_ADMIN,
            "updated_at_ist": now_ist,
            "access_rules": {
                "username_only_sync": True,
                "credentials_managed_in_account_credentials": True,
                "single_device_per_username": True,
                "admin_can_release_device_lock": True,
                "admin_can_change_admin_password": True,
                "admin_can_change_viewer_password": True,
                "viewer_can_change_passwords": False,
                "protected_admin_cannot_be_revoked_or_removed": True,
                "allow_plain_text_passwords": False,
            },
            "users": {
                DEFAULT_RESERVED_ADMIN: {
                    "username": DEFAULT_RESERVED_ADMIN,
                    "role": "admin",
                    "status": "approved",
                    "protected": True,
                    "bound_device_id": "",
                    "bound_device_label": "",
                    "bound_at_ist": "",
                    "last_seen_ist": "",
                    "updated_at_ist": now_ist,
                }
            },
        }
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError("Registry root must be a JSON object.")
    return data


def _is_protected(entry: Dict[str, Any], norm: str, reserved_admin: str) -> bool:
    return norm == reserved_admin or bool(entry.get("protected"))


def _clear_device_lock(entry: Dict[str, Any]) -> bool:
    had_lock = any(
        bool(entry.get(k))
        for k in ("bound_device_id", "bound_device_label", "bound_at_ist", "last_seen_ist")
    )
    entry["bound_device_id"] = ""
    entry["bound_device_label"] = ""
    entry["bound_at_ist"] = ""
    entry["last_seen_ist"] = ""
    return had_lock


def _new_viewer_entry(username: str, status: str, now_ist: str) -> Dict[str, Any]:
    return {
        "username": username,
        "role": "viewer",
        "status": status,
        "protected": False,
        "bound_device_id": "",
        "bound_device_label": "",
        "bound_at_ist": "",
        "last_seen_ist": "",
        "updated_at_ist": now_ist,
    }


def _apply_entry_action(
    existing: Dict[str, Any] | None,
    username: str,
    norm: str,
    reserved_admin: str,
    action: str,
    device_id: str,
    device_label: str,
    now_ist: str,
) -> tuple[bool, Dict[str, Any] | None, bool]:
    """Return (changed, new_or_updated_entry, should_delete)."""
    is_protected = (existing is not None and _is_protected(existing, norm, reserved_admin)) or norm == reserved_admin

    if action in ("pending", "revoke", "remove") and is_protected:
        raise ValueError(f"The protected admin account '{reserved_admin}' cannot be {action}d.")

    if action == "remove":
        if existing is None:
            raise ValueError(f"Username '{username}' was not found.")
        return True, None, True

    if action == "revoke":
        if existing is None:
            raise ValueError(f"Username '{username}' was not found.")
        changed = False
        if existing.get("status") != "revoked":
            existing["status"] = "revoked"
            changed = True
        if _clear_device_lock(existing):
            changed = True
        if changed:
            existing["updated_at_ist"] = now_ist
        return changed, existing, False

    if action == "bind":
        if not device_id:
            raise ValueError("device_id is required when locking a username to an app/device.")
        if existing is None:
            raise ValueError(f"Username '{username}' is not registered.")
        if existing.get("status") != "approved":
            raise ValueError(f"Username '{username}' is not approved.")
        current_device = str(existing.get("bound_device_id") or "").strip()
        if current_device and current_device != device_id:
            raise ValueError(
                f"Username '{username}' is already active on another app/device. "
                "Sign out there or ask Admin to release its device lock."
            )
        existing["bound_device_id"] = device_id
        if device_label:
            existing["bound_device_label"] = device_label
        elif "bound_device_label" not in existing:
            existing["bound_device_label"] = ""
        if not current_device:
            existing["bound_at_ist"] = now_ist
        existing["last_seen_ist"] = now_ist
        existing["updated_at_ist"] = now_ist
        return True, existing, False

    if action == "unlock":
        if existing is None:
            raise ValueError(f"Username '{username}' was not found.")
        current_device = str(existing.get("bound_device_id") or "").strip()
        if device_id and current_device and current_device != device_id:
            raise ValueError(
                f"Cannot unlock '{username}': it is currently locked to a different app/device."
            )
        changed = _clear_device_lock(existing)
        if changed:
            existing["updated_at_ist"] = now_ist
        return changed, existing, False

    # approve or pending
    target_status = "approved" if action == "approve" else "pending"
    if existing is None:
        return True, _new_viewer_entry(username, target_status, now_ist), False

    changed = False
    if existing.get("status") != target_status:
        existing["status"] = target_status
        changed = True
    if target_status == "pending" and _clear_device_lock(existing):
        changed = True
    if norm == reserved_admin and not existing.get("protected"):
        existing["role"] = "admin"
        existing["protected"] = True
        changed = True
    if changed:
        existing["updated_at_ist"] = now_ist
    return changed, existing, False


def update_registry(
    path: str,
    raw_username: str,
    action: str,
    updated_by: str,
    raw_device_id: str = "",
    raw_device_label: str = "",
) -> bool:
    """Apply an action to a single username. Returns True if file changed."""
    action = action.strip().lower()
    if action not in VALID_ACTIONS:
        raise ValueError(f"Unsupported action: {action}")

    username = _clean_text(raw_username, "Username", 64, required=True)
    device_id = _clean_text(raw_device_id, "Device ID", 128, required=False)
    device_label = _clean_text(raw_device_label, "Device label", 80, required=False)
    norm = username.lower()

    data = _load_registry(path)
    reserved_admin = str(data.get("reserved_admin_username") or DEFAULT_RESERVED_ADMIN).strip().lower()
    users = data.get("users")
    now_ist = _now_ist()

    if isinstance(users, list):
        idx = next(
            (
                i
                for i, item in enumerate(users)
                if isinstance(item, dict) and str(item.get("username") or "").strip().lower() == norm
            ),
            None,
        )
        existing = users[idx] if idx is not None else None
        changed, updated_entry, should_delete = _apply_entry_action(
            existing, username, norm, reserved_admin, action, device_id, device_label, now_ist
        )
        if should_delete and idx is not None:
            del users[idx]
        elif existing is None and updated_entry is not None:
            users.append(updated_entry)
    else:
        if users is None:
            users = {}
            data["users"] = users
        if not isinstance(users, dict):
            raise ValueError("Registry 'users' must be an object or array.")

        # Match case-insensitively even if an existing key was edited manually with uppercase.
        matched_key = next((k for k in users if k.strip().lower() == norm), None)
        existing = users.get(matched_key) if matched_key is not None else None
        if matched_key is not None and not isinstance(existing, dict):
            raise ValueError(f"Invalid entry for '{matched_key}'.")

        changed, updated_entry, should_delete = _apply_entry_action(
            existing, username, norm, reserved_admin, action, device_id, device_label, now_ist
        )
        if should_delete and matched_key is not None:
            del users[matched_key]
        elif existing is None and updated_entry is not None:
            users[norm] = updated_entry

    if changed:
        data["revision"] = int(data.get("revision") or 0) + 1
        data["updated_by_username"] = (updated_by or DEFAULT_RESERVED_ADMIN).strip() or DEFAULT_RESERVED_ADMIN
        data["updated_at_ist"] = now_ist
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.write("\n")

    return changed


def main() -> int:
    parser = argparse.ArgumentParser(description="Manage approved usernames and single-device locks")
    parser.add_argument("--registry", default=DEFAULT_REGISTRY_PATH)
    parser.add_argument("--username", required=True)
    parser.add_argument("--action", choices=VALID_ACTIONS, default="approve")
    parser.add_argument("--device-id", default="")
    parser.add_argument("--device-label", default="")
    parser.add_argument("--updated-by", default=DEFAULT_RESERVED_ADMIN)
    args = parser.parse_args()

    try:
        changed = update_registry(
            args.registry,
            args.username,
            args.action,
            args.updated_by,
            raw_device_id=args.device_id,
            raw_device_label=args.device_label,
        )
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    state = "updated" if changed else "unchanged"
    print(f"OK: {args.username.strip()} ({args.action}) - registry {state}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
