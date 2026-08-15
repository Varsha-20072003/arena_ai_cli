"""Exception hierarchy for the Arena client."""


class ArenaError(Exception):
    """Base class for all Arena client errors."""


class ConfigError(ArenaError):
    """Invalid configuration or usage."""


class TransportError(ArenaError):
    """A network/HTTP-level failure talking to Arena."""


class AuthError(ArenaError):
    """Authentication failed or is incomplete."""


class SessionExpiredError(AuthError):
    """The captured Arena session is no longer valid (401 on /api/me)."""


class BotBlockedError(ArenaError):
    """Arena rejected the request as bot-like (Cloudflare/anti-bot)."""


class RecaptchaRequiredError(BotBlockedError):
    """Arena demanded a reCAPTCHA token that is not available."""


class ModelNotFoundError(ArenaError):
    """The requested model id could not be mapped to an Arena model."""


class ChatError(ArenaError):
    """The chat request was rejected by Arena."""


class SessionStoreError(ArenaError):
    """Failed to read/write the persisted session."""


class DiscoveryError(ArenaError):
    """Protocol/network discovery failed."""


class TimeoutError_(TransportError):
    """Request timed out."""


class RetriesExhausted(TransportError):
    """A request kept failing transiently and retries were exhausted."""
