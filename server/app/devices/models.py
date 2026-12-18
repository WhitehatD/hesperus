"""
Hesperus — Device registry model.

Lifecycle:  pending  --(agent enrols with the one-time token)-->  enrolled
            any      --(owner removes it)----------------------->  row deleted

pending   a row with an adoption token hash and expiry; no key, no ports
enrolled  bound to one ed25519 key (the camera's own identity, generated on the
          camera) and two gateway ports; the token hash is cleared
"""

from datetime import datetime, timezone

from sqlalchemy import Boolean, Column, DateTime, Integer, String, Text

from app.db.database import Base


def _now():
    return datetime.now(timezone.utc)


class Device(Base):
    __tablename__ = "devices"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(64), nullable=False)
    kind = Column(String(32), nullable=False, default="dlink-dcs5222l")
    status = Column(String(16), nullable=False, default="pending")  # pending | enrolled

    # Adoption: sha256 of the one-time token, never the token itself
    token_hash = Column(String(64), nullable=True, index=True)
    token_expires = Column(DateTime, nullable=True)

    # Identity: OpenSSH public key line and its SHA256 fingerprint
    public_key = Column(Text, nullable=True)
    key_fingerprint = Column(String(64), nullable=True, unique=True)

    # Gateway ports this device may reverse-forward (loopback inside the server)
    https_port = Column(Integer, nullable=True, unique=True)
    rtsp_port = Column(Integer, nullable=True, unique=True)

    # Camera login (Fernet ciphertext) and the camera's TLS certificate pin
    username = Column(String(64), nullable=False, default="admin")
    password_encrypted = Column(Text, nullable=True)
    tls_pin = Column(String(64), nullable=True)
    timezone = Column(String(64), nullable=False, default="Europe/Bucharest")

    # Answers the board command topic (agent capture_now / capture_sequence / ping)
    primary = Column(Boolean, nullable=False, default=False)

    created_at = Column(DateTime, nullable=False, default=_now)
    enrolled_at = Column(DateTime, nullable=True)
    last_seen = Column(DateTime, nullable=True)
    last_error = Column(String(200), nullable=True)
