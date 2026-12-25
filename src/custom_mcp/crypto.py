"""Credential encryption at rest (AES-256-GCM).

The master key is supplied exclusively through ``CREDENTIALS_MASTER_KEY``.
There is deliberately no default, fallback or auto-generation: a missing or
malformed key is a startup error. Each ciphertext uses a fresh 96-bit nonce and
binds the plugin slug, account id and key name as associated data, so a value
cannot be moved between plugins, accounts or key names.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
from dataclasses import dataclass

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_MASTER_KEY_BYTES = 32
_NONCE_BYTES = 12
_ENVELOPE_VERSION = b"\x01"
_AAD_PREFIX = b"custom-mcp:credential:v1:"


class CredentialKeyError(ValueError):
    """The configured master key is missing or malformed."""


class CredentialDecryptionError(RuntimeError):
    """Stored credential ciphertext could not be decrypted with the key."""


def parse_master_key(raw: str) -> bytes:
    """Parse a 32-byte master key from URL-safe/standard base64 or 64 hex chars."""
    if not isinstance(raw, str) or not raw.strip():
        raise CredentialKeyError("CREDENTIALS_MASTER_KEY is required")
    text = raw.strip()
    if len(text) == 64:
        try:
            key = bytes.fromhex(text)
        except ValueError:
            key = b""
        if len(key) == _MASTER_KEY_BYTES:
            return key
    padded = text + "=" * (-len(text) % 4)
    for decoder in (base64.urlsafe_b64decode, base64.b64decode):
        try:
            key = decoder(padded)
        except (binascii.Error, ValueError):
            continue
        if len(key) == _MASTER_KEY_BYTES:
            return key
    raise CredentialKeyError(
        "CREDENTIALS_MASTER_KEY must encode 32 bytes (base64 or 64 hex characters)"
    )


def _associated_data(slug: str, account_id: str, key: str) -> bytes:
    binding = json.dumps(
        [slug, account_id, key], ensure_ascii=True, separators=(",", ":")
    ).encode("utf-8")
    return _AAD_PREFIX + binding


@dataclass(frozen=True, slots=True)
class CredentialCipher:
    """AES-GCM encryption bound to plugin/account/key names."""

    _key: bytes

    @classmethod
    def from_secret(cls, raw: str) -> CredentialCipher:
        return cls(parse_master_key(raw))

    def __post_init__(self) -> None:
        if len(self._key) != _MASTER_KEY_BYTES:
            raise CredentialKeyError("master key must be 32 bytes")

    def encrypt(self, plaintext: bytes, *, slug: str, account_id: str, key: str) -> bytes:
        nonce = os.urandom(_NONCE_BYTES)
        aad = _associated_data(slug, account_id, key)
        sealed = AESGCM(self._key).encrypt(nonce, plaintext, aad)
        return _ENVELOPE_VERSION + nonce + sealed

    def decrypt(
        self, envelope: bytes, *, slug: str, account_id: str, key: str
    ) -> bytes:
        if not envelope or envelope[:1] != _ENVELOPE_VERSION:
            raise CredentialDecryptionError("credential ciphertext is malformed")
        body = envelope[1:]
        if len(body) <= _NONCE_BYTES:
            raise CredentialDecryptionError("credential ciphertext is malformed")
        nonce = body[:_NONCE_BYTES]
        sealed = body[_NONCE_BYTES:]
        aad = _associated_data(slug, account_id, key)
        try:
            return AESGCM(self._key).decrypt(nonce, sealed, aad)
        except (InvalidTag, ValueError) as exc:
            raise CredentialDecryptionError(
                "credential ciphertext could not be decrypted"
            ) from exc


__all__ = [
    "CredentialCipher",
    "CredentialDecryptionError",
    "CredentialKeyError",
    "parse_master_key",
]
