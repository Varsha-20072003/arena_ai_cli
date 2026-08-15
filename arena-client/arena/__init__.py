"""Arena Direct client.

Uses Arena.ai (formerly LMArena) programmatically with an authenticated
browser session. The session is captured from a real, manually-authenticated
Playwright browser; chat happens directly from Python afterwards.
"""

from .client import ArenaClient
from .discovery import DiscoveryReport, discover
from .exceptions import (
    ArenaError,
    AuthError,
    BotBlockedError,
    ChatError,
    ModelNotFoundError,
    RecaptchaRequiredError,
    SessionExpiredError,
    TransportError,
)
from .models import ArenaModel, ModelInfo
from .session import Session
from .streaming import StreamEvent

__version__ = "0.1.0"

__all__ = [
    "ArenaClient",
    "DiscoveryReport",
    "discover",
    "ArenaError",
    "AuthError",
    "BotBlockedError",
    "ModelNotFoundError",
    "RecaptchaRequiredError",
    "SessionExpiredError",
    "TransportError",
    "ArenaModel",
    "ModelInfo",
    "Session",
    "StreamEvent",
    "__version__",
]
