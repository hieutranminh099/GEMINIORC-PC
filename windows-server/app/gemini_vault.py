"""DPAPI-encrypted local Gemini API key store (1-3 slots) with multi-key rotation/failover.

Mirrors the APK's GeminiKeySettings (PRIMARY_ONLY / FAILOVER / BALANCED, up to 3 keys)
and supports optional sync to Google Drive's private appDataFolder.
Secrets are never written to plain-text JSON or logs.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from contextlib import suppress
from pathlib import Path

from .security import protect_secret, unprotect_secret

KEY_MODES = ('PRIMARY_ONLY', 'FAILOVER', 'BALANCED')
KEY_PATTERN = re.compile(r'(?:AQ\.)?[A-Za-z0-9_-]{10,150}')
MODEL_PATTERN = re.compile(r'gemini-[a-z0-9.-]{1,90}')


def validate_gemini_key(raw: str) -> str:
    key = raw.strip() if isinstance(raw, str) else ''
    if not KEY_PATTERN.fullmatch(key):
        raise ValueError('Định dạng khóa Gemini không hợp lệ. Dán nguyên khóa từ Google AI Studio.')
    return key


def mask_key(key: str) -> str:
    if not key:
        return ''
    if len(key) <= 8:
        return '••••'
    return f'{key[:4]}…{key[-4:]}'


def key_identity(key: str) -> str:
    return hashlib.sha256(key.encode('utf-8')).hexdigest()


class GeminiKeyVault:
    """Persistent DPAPI-backed store for 1-3 Gemini API keys and mode."""

    def __init__(self, directory: Path):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.file = self.directory / 'gemini-vault.dpapi'
        self.slots: dict[int, str] = {}
        self.verified: dict[int, bool] = {}
        self.mode: str = 'PRIMARY_ONLY'
        self.model: str = 'gemini-3.5-flash-lite'
        self.sync_drive: bool = True
        self.updated_at: int = 0
        self.account_email: str = ''
        self._cursor: int = 0
        self._cooldowns: dict[str, float] = {}
        self._load()

    def _load(self) -> None:
        if not self.file.is_file():
            return
        with suppress(OSError, ValueError, RuntimeError, KeyError, TypeError):
            raw = unprotect_secret(self.file.read_text(encoding='utf-8'))
            data = json.loads(raw)
            if not isinstance(data, dict):
                return
            self._apply_dict(data, mark_verified=False)

    def _save(self) -> None:
        payload = self.export_vault_payload()
        tmp = self.file.with_suffix('.tmp')
        try:
            tmp.write_text(protect_secret(json.dumps(payload, ensure_ascii=False)), encoding='utf-8')
            tmp.replace(self.file)
        finally:
            tmp.unlink(missing_ok=True)

    def _apply_dict(self, data: dict, *, mark_verified: bool = False) -> None:
        mode = data.get('mode', 'PRIMARY_ONLY')
        if mode in KEY_MODES:
            self.mode = mode
        model = data.get('model', '')
        if isinstance(model, str) and MODEL_PATTERN.fullmatch(model.strip()):
            self.model = model.strip()
        if isinstance(data.get('sync_drive'), bool):
            self.sync_drive = data['sync_drive']
        if isinstance(data.get('account_email'), str):
            self.account_email = data['account_email'].strip()
        if isinstance(data.get('updated_at'), (int, float)):
            self.updated_at = int(data['updated_at'])
        new_slots: dict[int, str] = {}
        for item in data.get('slots', []):
            if not isinstance(item, dict):
                continue
            slot = item.get('slot')
            raw_key = item.get('key', '')
            if slot in (1, 2, 3) and isinstance(raw_key, str) and KEY_PATTERN.fullmatch(raw_key.strip()):
                new_slots[int(slot)] = raw_key.strip()
        if new_slots or 'slots' in data:
            old_slots = self.slots
            self.slots = new_slots
            if not mark_verified:
                self.verified = {s: self.verified.get(s, False) and old_slots.get(s) == k for s, k in new_slots.items()}

    def export_vault_payload(self) -> dict:
        return {
            'schema': 1,
            'mode': self.mode,
            'model': self.model,
            'sync_drive': self.sync_drive,
            'account_email': self.account_email,
            'updated_at': self.updated_at or int(time.time() * 1000),
            'slots': [{'slot': s, 'key': self.slots[s]} for s in sorted(self.slots)],
        }

    def merge_remote_vault(self, remote: dict) -> bool:
        """Apply remote Drive vault if newer or if local has no keys."""
        if not isinstance(remote, dict) or remote.get('schema') != 1:
            return False
        remote_ts = int(remote.get('updated_at') or 0)
        remote_slots = [item for item in remote.get('slots', []) if isinstance(item, dict) and item.get('key')]
        if not remote_slots:
            return False
        if not self.slots or remote_ts > self.updated_at:
            previous_model = self.model
            self._apply_dict(remote, mark_verified=False)
            # Never downgrade a working newer model back to deprecated gemini-2.5-flash from an older APK.
            if self.model == 'gemini-2.5-flash' and previous_model and previous_model != 'gemini-2.5-flash':
                self.model = previous_model
            self._save()
            return True
        return False

    def set_single_key(self, raw_key: str, *, slot: int = 1, model: str | None = None,
                       mode: str | None = None, sync_drive: bool | None = None,
                       account_email: str | None = None) -> str:
        if slot not in (1, 2, 3):
            raise ValueError('Chỉ hỗ trợ khóa ở vị trí 1, 2 hoặc 3.')
        key = validate_gemini_key(raw_key)
        self.slots[slot] = key
        self.verified[slot] = False
        if model is not None and isinstance(model, str) and MODEL_PATTERN.fullmatch(model.strip()):
            self.model = model.strip()
        if mode is not None and mode in KEY_MODES:
            self.mode = mode
        if sync_drive is not None:
            self.sync_drive = bool(sync_drive)
        if account_email is not None:
            self.account_email = account_email.strip()
        self.updated_at = int(time.time() * 1000)
        self._save()
        return key

    def configure(self, *, slots_updates: dict[int, str | None] | None = None,
                  mode: str | None = None, model: str | None = None,
                  sync_drive: bool | None = None, account_email: str | None = None) -> None:
        if mode is not None:
            if mode not in KEY_MODES:
                raise ValueError('Chế độ khóa phải là PRIMARY_ONLY, FAILOVER hoặc BALANCED.')
            self.mode = mode
        if model is not None and isinstance(model, str) and model.strip():
            if not MODEL_PATTERN.fullmatch(model.strip()):
                raise ValueError('Mã model Gemini cần bắt đầu bằng "gemini-".')
            self.model = model.strip()
        if sync_drive is not None:
            self.sync_drive = bool(sync_drive)
        if account_email is not None:
            self.account_email = account_email.strip()
        if slots_updates:
            for slot, raw in slots_updates.items():
                if slot not in (1, 2, 3):
                    continue
                if raw is None or (isinstance(raw, str) and not raw.strip()):
                    self.slots.pop(slot, None)
                    self.verified.pop(slot, None)
                else:
                    key = validate_gemini_key(raw)
                    if self.slots.get(slot) != key:
                        self.slots[slot] = key
                        self.verified[slot] = False
        self.updated_at = int(time.time() * 1000)
        self._save()

    def clear_all(self) -> None:
        self.slots.clear()
        self.verified.clear()
        self._cooldowns.clear()
        self.updated_at = int(time.time() * 1000)
        with suppress(OSError):
            self.file.unlink(missing_ok=True)

    def set_verified(self, slot: int, verified: bool) -> None:
        if slot in self.slots:
            self.verified[slot] = bool(verified)

    def active_keys(self) -> list[tuple[int, str]]:
        if self.mode == 'PRIMARY_ONLY':
            if 1 in self.slots:
                return [(1, self.slots[1])]
            # Fall back to first present slot if slot 1 was removed
            for s in (2, 3):
                if s in self.slots:
                    return [(s, self.slots[s])]
            return []
        seen = set()
        result = []
        for s in (1, 2, 3):
            k = self.slots.get(s)
            if k and k not in seen:
                seen.add(k)
                result.append((s, k))
        return result

    def primary_key(self) -> str:
        keys = self.active_keys()
        return keys[0][1] if keys else ''

    def next_key(self) -> tuple[int, str]:
        """Select the next non-cooled-down key according to mode."""
        keys = self.active_keys()
        if not keys:
            return 0, ''
        now = time.monotonic()
        ordered = keys
        if self.mode == 'BALANCED' and len(keys) > 1:
            start = self._cursor % len(keys)
            ordered = keys[start:] + keys[:start]
        for slot, key in ordered:
            if self._cooldowns.get(key_identity(key), 0.) <= now:
                if self.mode == 'BALANCED':
                    self._cursor = (keys.index((slot, key)) + 1) % len(keys)
                return slot, key
        # All keys are cooling down; pick the one with earliest deadline
        best_slot, best_key = min(keys, key=lambda pair: self._cooldowns.get(key_identity(pair[1]), 0.))
        return best_slot, best_key

    def record_cooldown(self, key: str, retry_after_s: float) -> None:
        if key and retry_after_s > 0:
            self._cooldowns[key_identity(key)] = max(
                self._cooldowns.get(key_identity(key), 0.),
                time.monotonic() + retry_after_s,
            )

    def clear_cooldown(self, key: str) -> None:
        if key:
            self._cooldowns.pop(key_identity(key), None)

    def min_cooldown_remaining(self) -> float:
        keys = self.active_keys()
        if not keys:
            return 0.
        now = time.monotonic()
        rem = [max(0., self._cooldowns.get(key_identity(k), 0.) - now) for _, k in keys]
        return min(rem) if rem else 0.

    @property
    def configured(self) -> bool:
        return bool(self.active_keys())

    @property
    def any_verified(self) -> bool:
        return any(self.verified.get(s, False) for s, _ in self.active_keys())

    def public_state(self) -> dict:
        """Safe UI summary: never exposes full keys."""
        now = time.monotonic()
        slot_rows = []
        for s in (1, 2, 3):
            k = self.slots.get(s, '')
            cd = max(0, int(self._cooldowns.get(key_identity(k), 0.) - now)) if k else 0
            slot_rows.append({
                'slot': s,
                'configured': bool(k),
                'masked': mask_key(k),
                'verified': bool(self.verified.get(s, False)) if k else False,
                'cooldown_seconds': cd,
            })
        return {
            'configured': self.configured,
            'verified': self.any_verified,
            'mode': self.mode,
            'model': self.model,
            'sync_drive': self.sync_drive,
            'account_email': self.account_email,
            'slots': slot_rows,
        }
