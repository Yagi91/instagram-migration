"""Authenticated encryption at rest (Fernet AES-128-CBC + HMAC-SHA256) for stored secrets."""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
from typing import Any, Optional

from cryptography.fernet import Fernet, InvalidToken

from app.core.config import Settings


class CredentialCipher:
    """Encrypts and decrypts stored tokens, session blobs, and proxy credentials at rest.

    Derives a deterministic 32-byte Fernet key from `CREDENTIALS_ENCRYPTION_KEY` (preferred)
    or falls back to a domain-separated SHA-256 derivation of `DASHBOARD_SESSION_SECRET`
    so encrypted credentials survive container restarts, VPS reboots, and Coolify redeployments.
    """

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        raw_secret = (
            settings.credentials_encryption_key.strip()
            or f"ig-migration-cred-store-v1:{settings.dashboard_session_secret}"
        )
        digest = hashlib.sha256(raw_secret.encode("utf-8")).digest()
        self._fernet = Fernet(base64.urlsafe_b64encode(digest))

    def encrypt_str(self, plaintext: str) -> str:
        """Encrypt a plaintext string and return a URL-safe ciphertext token."""
        if not plaintext:
            return ""
        return self._fernet.encrypt(plaintext.encode("utf-8")).decode("ascii")

    def decrypt_str(self, ciphertext: Optional[str]) -> Optional[str]:
        """Decrypt a ciphertext token; returns None if empty or undecryptable."""
        if not ciphertext:
            return None
        try:
            return self._fernet.decrypt(ciphertext.encode("ascii")).decode("utf-8")
        except (InvalidToken, ValueError):
            return None

    def encrypt_json(self, payload: dict[str, Any]) -> str:
        """Serialize and encrypt a dictionary of credentials."""
        encoded = json.dumps(payload, separators=(",", ":"), sort_keys=True)
        return self.encrypt_str(encoded)

    def decrypt_json(self, ciphertext: Optional[str]) -> dict[str, Any]:
        """Decrypt a stored JSON credential dictionary; returns {} if empty or invalid."""
        raw = self.decrypt_str(ciphertext)
        if not raw:
            return {}
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else {}
        except json.JSONDecodeError:
            return {}

    def save_encrypted_file(self, filename: str, payload: dict[str, Any]) -> Path:
        """Persist an encrypted credential snapshot under /data/credentials with 0600 mode."""
        self.settings.credentials_dir.mkdir(parents=True, exist_ok=True)
        safe_name = Path(filename).name
        target = self.settings.credentials_dir / safe_name
        token = self.encrypt_json(payload)
        target.write_text(token, encoding="utf-8")
        try:
            target.chmod(0o600)
        except OSError:
            pass
        return target

    def load_encrypted_file(self, filename: str) -> dict[str, Any]:
        """Load and decrypt a credential file under /data/credentials."""
        safe_name = Path(filename).name
        target = self.settings.credentials_dir / safe_name
        if not target.is_file():
            return {}
        try:
            return self.decrypt_json(target.read_text(encoding="utf-8").strip())
        except OSError:
            return {}

    def delete_encrypted_file(self, filename: str) -> None:
        safe_name = Path(filename).name
        target = self.settings.credentials_dir / safe_name
        if target.is_file():
            target.unlink()


def mask_secret(value: Optional[str]) -> str:
    """Return a safe indicator without exposing any part of the secret."""
    if not value:
        return ""
    return "•••••••• (configured)"
