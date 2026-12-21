"""Opaque token, state, and PKCE helpers."""

import base64
import hashlib
import secrets


def hash_token(token: str) -> str:
    """Hash an opaque bearer or one-time token for storage."""

    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def new_opaque_token(prefix: str = "") -> str:
    """Create a high-entropy opaque token."""

    return f"{prefix}{secrets.token_urlsafe(32)}"


def new_code_verifier() -> str:
    """Create an RFC 7636 code verifier within the allowed length range."""

    return secrets.token_urlsafe(64)


def code_challenge_s256(code_verifier: str) -> str:
    """Return the S256 PKCE challenge for a code verifier."""

    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
