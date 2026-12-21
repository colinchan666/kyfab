"""A local RSA-signed OIDC provider used by unit and integration tests."""

import time
from typing import Any
from urllib.parse import parse_qs

import httpx
from joserfc import jwt
from joserfc.jwk import RSAKey

from kyfab.modules.iam.tokens import code_challenge_s256

ISSUER = "https://idp.example.test"
CLIENT_ID = "kyfab-desktop"
REDIRECT_URI = "http://localhost:8000/api/v1/auth/oidc/callback"


class FakeProvider:
    """Minimal OIDC provider with discovery, JWKS, and a PKCE token endpoint."""

    def __init__(self) -> None:
        self.key = RSAKey.generate_key(
            2048,
            parameters={"kid": "test-key", "use": "sig", "alg": "RS256"},
        )
        self.nonce: str | None = None
        self.code_verifier_challenge: str | None = None
        self.authorization_code = "auth-code-1"
        self.claims: dict[str, Any] = {
            "iss": ISSUER,
            "sub": "subject-1",
            "aud": CLIENT_ID,
            "email": "ada@acme.example",
            "email_verified": True,
            "name": "Ada Lovelace",
        }
        self.metadata_supported_methods = ["S256"]
        self.metadata_issuer = ISSUER
        self.token_status = 200
        self.request_counts: dict[str, int] = {}

    def metadata(self) -> dict[str, Any]:
        return {
            "issuer": self.metadata_issuer,
            "authorization_endpoint": f"{ISSUER}/authorize",
            "token_endpoint": f"{ISSUER}/token",
            "jwks_uri": f"{ISSUER}/jwks",
            "response_types_supported": ["code"],
            "code_challenge_methods_supported": self.metadata_supported_methods,
        }

    def public_jwks(self) -> dict[str, Any]:
        return {"keys": [self.key.as_dict(private=False)]}

    def signed_id_token(self, claims: dict[str, Any]) -> str:
        return jwt.encode(
            {"alg": "RS256", "kid": self.key.as_dict(private=False)["kid"], "typ": "JWT"},
            claims,
            self.key,
        )

    def rotate_signing_key(self, kid: str = "test-key-2") -> None:
        """Replace the signing key to exercise JWKS cache refresh."""

        self.key = RSAKey.generate_key(
            2048,
            parameters={"kid": kid, "use": "sig", "alg": "RS256"},
        )

    def claims_for_nonce(self, nonce: str | None) -> dict[str, Any]:
        now = int(time.time())
        claims = dict(self.claims)
        claims["nonce"] = nonce
        claims["iat"] = now
        claims["exp"] = now + 300
        return claims

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.request_counts[request.url.path] = self.request_counts.get(request.url.path, 0) + 1
        if request.url == httpx.URL(f"{ISSUER}/.well-known/openid-configuration"):
            return httpx.Response(200, json=self.metadata())
        if request.url == httpx.URL(f"{ISSUER}/jwks"):
            return httpx.Response(200, json=self.public_jwks())
        if request.url == httpx.URL(f"{ISSUER}/token") and request.method == "POST":
            form = parse_qs(request.content.decode())
            if self.token_status != 200:
                return httpx.Response(self.token_status, json={"error": "invalid_grant"})
            challenge = code_challenge_s256(form["code_verifier"][0])
            if (
                form.get("grant_type") != ["authorization_code"]
                or form.get("code") != [self.authorization_code]
                or form.get("redirect_uri") != [REDIRECT_URI]
                or challenge != self.code_verifier_challenge
                or not request.headers.get("authorization", "").startswith("Basic ")
            ):
                return httpx.Response(400, json={"error": "invalid_grant"})
            token = self.signed_id_token(self.claims_for_nonce(self.nonce))
            return httpx.Response(
                200,
                json={
                    "access_token": "provider-access-token",
                    "token_type": "Bearer",
                    "expires_in": 300,
                    "id_token": token,
                },
            )
        return httpx.Response(404)
