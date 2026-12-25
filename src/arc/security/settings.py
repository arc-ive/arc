"""Environment-driven security settings for the simulated development environment.

The JWT secret must always come from the environment and must never be
hardcoded or committed. All settings fail closed: a missing or invalid
secret prevents authentication entirely.
"""

import os
from dataclasses import dataclass, field

JWT_SECRET_MIN_LENGTH = 16


class SecurityConfigurationError(Exception):
    """Raised when the security configuration is missing or invalid."""


@dataclass(frozen=True)
class GoogleOIDCSettings:
    """Google OAuth2/OIDC configuration."""

    client_id: str = ""
    client_secret: str = ""
    redirect_uri: str = ""

    @property
    def is_configured(self) -> bool:
        return bool(self.client_id and self.client_secret and self.redirect_uri)


@dataclass(frozen=True)
class SecuritySettings:
    """Security configuration derived from the environment."""

    jwt_secret: str
    jwt_algorithm: str = "HS256"
    jwt_issuer: str = "arc"
    jwt_audience: str = "arc-api"
    jwt_expiry_seconds: int = 3600
    google_oidc: GoogleOIDCSettings = field(default_factory=GoogleOIDCSettings)
    session_expiry_hours: int = 24

    def __post_init__(self) -> None:
        if not self.jwt_secret or len(self.jwt_secret) < JWT_SECRET_MIN_LENGTH:
            raise SecurityConfigurationError(
                f"JWT_SECRET must be set and at least {JWT_SECRET_MIN_LENGTH} characters long"
            )
        if self.jwt_algorithm != "HS256":
            raise SecurityConfigurationError("Only HS256 is supported")


def _parse_expiry_seconds(raw: str) -> int:
    """Parse JWT expiry seconds and fail closed on invalid values."""
    try:
        return int(raw)
    except (TypeError, ValueError) as exc:
        raise SecurityConfigurationError("JWT_EXPIRY_SECONDS must be a valid integer") from exc


def _parse_session_expiry_hours(raw: str) -> int:
    """Parse session expiry hours and fail closed on invalid values."""
    try:
        return int(raw)
    except (TypeError, ValueError) as exc:
        raise SecurityConfigurationError("SESSION_EXPIRY_HOURS must be a valid integer") from exc


def get_security_settings() -> SecuritySettings:
    """Build security settings from the environment."""
    google_oidc = GoogleOIDCSettings(
        client_id=os.getenv("GOOGLE_CLIENT_ID", ""),
        client_secret=os.getenv("GOOGLE_CLIENT_SECRET", ""),
        redirect_uri=os.getenv("GOOGLE_REDIRECT_URI", ""),
    )

    return SecuritySettings(
        jwt_secret=os.getenv("JWT_SECRET", ""),
        jwt_algorithm=os.getenv("JWT_ALGORITHM", "HS256"),
        jwt_issuer=os.getenv("JWT_ISSUER", "arc"),
        jwt_audience=os.getenv("JWT_AUDIENCE", "arc-api"),
        jwt_expiry_seconds=_parse_expiry_seconds(os.getenv("JWT_EXPIRY_SECONDS", "3600")),
        google_oidc=google_oidc,
        session_expiry_hours=_parse_session_expiry_hours(os.getenv("SESSION_EXPIRY_HOURS", "24")),
    )
