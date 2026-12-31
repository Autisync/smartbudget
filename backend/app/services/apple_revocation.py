"""Sign in with Apple token revocation (App Store guideline 5.1.1(v)).

Apps offering Sign in with Apple must revoke the user's Apple tokens when the
account is deleted. We don't store Apple refresh tokens; instead the app has
the user re-confirm with Apple at deletion time and sends the resulting
one-time authorization code. Here we:

  1. exchange that code at Apple's /auth/token endpoint (authenticated with a
     short-lived ES256 client secret signed by our .p8 key),
  2. verify the returned id_token belongs to the account being deleted, and
  3. revoke the refresh token at Apple's /auth/revoke endpoint.

Apple docs: "Generate and validate tokens" and "Revoke tokens" in the Sign in
with Apple REST API.
"""

import logging
import time
from typing import Any

import jwt
import requests  # type: ignore[import-untyped]

from app.core.config import settings

logger = logging.getLogger(__name__)

APPLE_ISSUER = "https://appleid.apple.com"
TOKEN_URL = "https://appleid.apple.com/auth/token"
REVOKE_URL = "https://appleid.apple.com/auth/revoke"
_TIMEOUT_SECONDS = 10


class AppleRevocationError(Exception):
    """Apple rejected the request or was unreachable."""


class AppleAccountMismatchError(Exception):
    """The re-confirmed Apple ID is not the one linked to this account."""


class AppleTokenRevoker:
    _jwk_client = jwt.PyJWKClient("https://appleid.apple.com/auth/keys")

    def __init__(self, http: Any = requests):
        self._http = http

    @staticmethod
    def is_configured() -> bool:
        return settings.apple_revocation_configured()

    def client_secret(self, *, now: int | None = None) -> str:
        issued_at = int(now if now is not None else time.time())
        return jwt.encode(
            {
                "iss": settings.apple_team_id,
                "iat": issued_at,
                # Apple allows up to 6 months; we mint one per request.
                "exp": issued_at + 300,
                "aud": APPLE_ISSUER,
                "sub": settings.apple_client_id,
            },
            settings.apple_private_key_pem(),
            algorithm="ES256",
            headers={"kid": settings.apple_key_id},
        )

    def _post(self, url: str, data: dict[str, str]) -> Any:
        try:
            resp = self._http.post(url, data=data, timeout=_TIMEOUT_SECONDS)
        except requests.RequestException as exc:
            raise AppleRevocationError(f"Apple unreachable: {exc.__class__.__name__}") from exc
        if resp.status_code != 200:
            # Apple returns {"error": "invalid_grant" | "invalid_client" | ...}
            try:
                reason = resp.json().get("error", "unknown")
            except ValueError:
                reason = "unknown"
            raise AppleRevocationError(f"Apple returned {resp.status_code}: {reason}")
        return resp

    def _verify_id_token_sub(self, id_token: str) -> str:
        try:
            signing_key = self._jwk_client.get_signing_key_from_jwt(id_token)
            payload = jwt.decode(
                id_token,
                signing_key.key,
                algorithms=["RS256"],
                audience=settings.apple_client_id,
                issuer=APPLE_ISSUER,
            )
        except Exception as exc:
            raise AppleRevocationError("Apple id_token failed verification") from exc
        sub = payload.get("sub")
        if not isinstance(sub, str) or not sub:
            raise AppleRevocationError("Apple id_token has no subject")
        return sub

    def revoke_with_authorization_code(self, *, authorization_code: str, expected_sub: str) -> None:
        """Exchanges the code, checks it belongs to `expected_sub`, and revokes
        the resulting refresh token. Raises AppleAccountMismatchError if the
        user confirmed with a different Apple ID, AppleRevocationError for
        anything Apple-side."""
        secret = self.client_secret()
        token_resp = self._post(
            TOKEN_URL,
            {
                "client_id": settings.apple_client_id,
                "client_secret": secret,
                "code": authorization_code,
                "grant_type": "authorization_code",
            },
        ).json()

        id_token = token_resp.get("id_token")
        if not id_token:
            raise AppleRevocationError("Apple token response had no id_token")
        if self._verify_id_token_sub(id_token) != expected_sub:
            raise AppleAccountMismatchError()

        token = token_resp.get("refresh_token") or token_resp.get("access_token")
        hint = "refresh_token" if token_resp.get("refresh_token") else "access_token"
        if not token:
            raise AppleRevocationError("Apple token response had no token to revoke")
        self._post(
            REVOKE_URL,
            {
                "client_id": settings.apple_client_id,
                "client_secret": secret,
                "token": token,
                "token_type_hint": hint,
            },
        )
