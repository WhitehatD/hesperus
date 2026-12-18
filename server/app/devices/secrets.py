"""
Hesperus — Encryption of camera logins at rest.

Key source, in order:
  1. settings.device_secret_key (DEVICE_SECRET_KEY, a Fernet key) — production,
     provisioned in .env.prod by infra/rotate-secrets.sh, kept out of the data volume
  2. <device_data_dir>/secret.key, created on first use with mode 0600 — dev only;
     a warning is printed because the key then lives next to the database
"""

import os
from functools import lru_cache
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

from app.config import settings


@lru_cache(maxsize=1)
def _fernet() -> Fernet:
    if settings.device_secret_key:
        return Fernet(settings.device_secret_key.encode())
    path = Path(settings.device_data_dir) / "secret.key"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(Fernet.generate_key())
    print("[WARN] DEVICE_SECRET_KEY not set; camera logins are encrypted with "
          f"{path}, which sits next to the database")
    return Fernet(path.read_bytes().strip())


def encrypt(plain: str) -> str:
    return _fernet().encrypt(plain.encode()).decode()


def decrypt(token: str) -> str:
    try:
        return _fernet().decrypt(token.encode()).decode()
    except InvalidToken as e:
        raise ValueError("Stored camera login cannot be decrypted with the current key") from e


def reset_cache() -> None:
    """Tests change the key between cases."""
    _fernet.cache_clear()
