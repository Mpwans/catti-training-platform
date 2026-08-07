from __future__ import annotations

import base64
import os
import sqlite3
import uuid

from cryptography.hazmat.primitives.ciphers.aead import AESGCM


def _decode_master_key(value: str) -> bytes:
    try:
        encoded = value.encode("ascii")
        encoded += b"=" * (-len(encoded) % 4)
        key = base64.urlsafe_b64decode(encoded)
    except Exception as error:
        raise ValueError("CATTI_SECRET_MASTER_KEY must be URL-safe base64") from error
    if len(key) != 32:
        raise ValueError("CATTI_SECRET_MASTER_KEY must decode to exactly 32 bytes")
    return key


class SQLiteEncryptedSecretStore:
    """AES-GCM envelope store; ciphertext is safe to persist in cloud databases."""

    def __init__(self, connection: sqlite3.Connection, master_key: str):
        self.connection = connection
        self.master_cipher = AESGCM(_decode_master_key(master_key))

    def initialize(self) -> None:
        self.connection.execute(
            """CREATE TABLE IF NOT EXISTS encrypted_secrets (
              id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, secret_key TEXT NOT NULL,
              ciphertext TEXT NOT NULL, created_at TEXT NOT NULL, wrapped_key TEXT,
              UNIQUE(owner_id, secret_key)
            )"""
        )
        columns = {
            item["name"]
            for item in self.connection.execute(
                "PRAGMA table_info(encrypted_secrets)"
            ).fetchall()
        }
        if "wrapped_key" not in columns:
            self.connection.execute(
                "ALTER TABLE encrypted_secrets ADD COLUMN wrapped_key TEXT"
            )
        self.connection.commit()

    def put(self, owner_id: str, key: str, value: str) -> str:
        from datetime import datetime, timezone

        reference = f"secret_{uuid.uuid4().hex}"
        data_key = os.urandom(32)
        value_nonce = os.urandom(12)
        key_nonce = os.urandom(12)
        associated_data = f"{owner_id}:{key}".encode()
        encrypted = value_nonce + AESGCM(data_key).encrypt(
            value_nonce, value.encode(), associated_data
        )
        wrapped = key_nonce + self.master_cipher.encrypt(
            key_nonce, data_key, b"envelope:" + associated_data
        )
        encoded = base64.urlsafe_b64encode(encrypted).decode()
        encoded_key = base64.urlsafe_b64encode(wrapped).decode()
        existing = self.connection.execute(
            "SELECT id FROM encrypted_secrets WHERE owner_id = ? AND secret_key = ?",
            (owner_id, key),
        ).fetchone()
        if existing:
            reference = existing[0]
            self.connection.execute(
                """UPDATE encrypted_secrets SET ciphertext = ?, wrapped_key = ?,
                created_at = ? WHERE id = ?""",
                (encoded, encoded_key, datetime.now(timezone.utc).isoformat(), reference),
            )
        else:
            self.connection.execute(
                """INSERT INTO encrypted_secrets
                (id, owner_id, secret_key, ciphertext, created_at, wrapped_key)
                VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    reference,
                    owner_id,
                    key,
                    encoded,
                    datetime.now(timezone.utc).isoformat(),
                    encoded_key,
                ),
            )
        self.connection.commit()
        return reference

    def get(self, owner_id: str, reference: str) -> str | None:
        item = self.connection.execute(
            """SELECT owner_id, secret_key, ciphertext, wrapped_key
            FROM encrypted_secrets WHERE id = ? AND owner_id = ?""",
            (reference, owner_id),
        ).fetchone()
        if not item:
            return None
        raw = base64.urlsafe_b64decode(item["ciphertext"].encode())
        associated_data = f"{item['owner_id']}:{item['secret_key']}".encode()
        if item["wrapped_key"]:
            wrapped = base64.urlsafe_b64decode(item["wrapped_key"].encode())
            data_key = self.master_cipher.decrypt(
                wrapped[:12], wrapped[12:], b"envelope:" + associated_data
            )
            return AESGCM(data_key).decrypt(
                raw[:12], raw[12:], associated_data
            ).decode()
        # Compatibility with secrets written before envelope encryption.
        return self.master_cipher.decrypt(raw[:12], raw[12:], associated_data).decode()

    def delete(self, owner_id: str, reference: str) -> None:
        self.connection.execute(
            "DELETE FROM encrypted_secrets WHERE id = ? AND owner_id = ?",
            (reference, owner_id),
        )
        self.connection.commit()
