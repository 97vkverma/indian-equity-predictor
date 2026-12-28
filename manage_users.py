#!/usr/bin/env python3
"""Update output/users_registry.json using a username only.

Never reads or modifies auth_config.json, user_id, password_hash, or salt.
The reserved admin account ('vikram') cannot be set to pending, revoked, or removed.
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


def _now_ist() -> str:
    return dt.datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")


def _clean_username(raw: str) -> str:
    cleaned = (raw or "").strip()
    if not cleaned:
        raise ValueError("Username cannot be empty.")
    if len(cleaned) > 64:
        raise ValueError("Username must be 64 characters or fewer.")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError("Username cannot contain control characters.")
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
            "users": {
                DEFAULT_RESERVED_ADMIN: {
                    "username": DEFAULT_RESERVED_ADMIN,
                    "role": "admin",
                    "status": "approved",
                    "protected": True,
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


def update_registry(path: str, raw_username: str, action: str, updated_by: str) -> bool:
    """Apply an action to a single username. Returns True if file changed."""
    action = action.strip().lower()
    if action not in ("approve", "pending", "revoke", "remove"):
        raise ValueError(f"Unsupported action: {action}")

    username = _clean_username(raw_username)
    norm = username.lower()
    data = _load_registry(path)
    reserved_admin = str(data.get("reserved_admin_username") or DEFAULT_RESERVED_ADMIN).strip().lower()
    users = data.get("users")
    now_ist = _now_ist()
    changed = False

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
        is_protected = (existing is not None and _is_protected(existing, norm, reserved_admin)) or norm == reserved_admin

        if is_protected and action != "approve":
            raise ValueError(f"The protected admin account '{reserved_admin}' cannot be {action}d.")

        if action == "remove":
            if idx is None:
                raise ValueError(f"Username '{username}' was not found.")
            del users[idx]
            changed = True
        elif action == "revoke":
            if existing is None:
                raise ValueError(f"Username '{username}' was not found.")
            if existing.get("status") != "revoked":
                existing["status"] = "revoked"
                existing["updated_at_ist"] = now_ist
                changed = True
        else:
            target_status = "approved" if action == "approve" else "pending"
            if existing is None:
                users.append(
                    {
                        "username": username,
                        "role": "viewer",
                        "status": target_status,
                        "protected": False,
                        "updated_at_ist": now_ist,
                    }
                )
                changed = True
            elif existing.get("status") != target_status or (norm == reserved_admin and not existing.get("protected")):
                existing["status"] = target_status
                if norm == reserved_admin:
                    existing["role"] = "admin"
                    existing["protected"] = True
                existing["updated_at_ist"] = now_ist
                changed = True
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

        is_protected = (existing is not None and _is_protected(existing, norm, reserved_admin)) or norm == reserved_admin
        if is_protected and action != "approve":
            raise ValueError(f"The protected admin account '{reserved_admin}' cannot be {action}d.")

        if action == "remove":
            if matched_key is None:
                raise ValueError(f"Username '{username}' was not found.")
            del users[matched_key]
            changed = True
        elif action == "revoke":
            if existing is None:
                raise ValueError(f"Username '{username}' was not found.")
            if existing.get("status") != "revoked":
                existing["status"] = "revoked"
                existing["updated_at_ist"] = now_ist
                changed = True
        else:
            target_status = "approved" if action == "approve" else "pending"
            if existing is None:
                users[norm] = {
                    "username": username,
                    "role": "viewer",
                    "status": target_status,
                    "protected": False,
                    "updated_at_ist": now_ist,
                }
                changed = True
            elif existing.get("status") != target_status or (norm == reserved_admin and not existing.get("protected")):
                existing["status"] = target_status
                if norm == reserved_admin:
                    existing["role"] = "admin"
                    existing["protected"] = True
                existing["updated_at_ist"] = now_ist
                changed = True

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
    parser = argparse.ArgumentParser(description="Manage approved viewer usernames in users_registry.json")
    parser.add_argument("--registry", default=DEFAULT_REGISTRY_PATH)
    parser.add_argument("--username", required=True)
    parser.add_argument("--action", choices=("approve", "pending", "revoke", "remove"), default="approve")
    parser.add_argument("--updated-by", default=DEFAULT_RESERVED_ADMIN)
    args = parser.parse_args()

    try:
        changed = update_registry(args.registry, args.username, args.action, args.updated_by)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    state = "updated" if changed else "unchanged"
    print(f"OK: {args.username.strip()} ({args.action}) - registry {state}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
