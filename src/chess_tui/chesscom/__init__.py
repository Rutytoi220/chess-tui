"""Chess.com integration: official PubAPI, multi-account manager, CDP bridge, and WebSocket extension bridge."""

from .accounts import AccountManager, ChessComAccount, find_browser_binary, is_gecko_browser
from .bidi_bridge import BidiBridge
from .cdp_bridge import CdpBridge
from .pubapi import ChessComPubApi, DailyPuzzle, PlayerProfile, PlayerStats
from .ws_bridge import ExtensionWsBridge

__all__ = [
    "AccountManager",
    "BidiBridge",
    "CdpBridge",
    "ChessComAccount",
    "ChessComPubApi",
    "DailyPuzzle",
    "ExtensionWsBridge",
    "PlayerProfile",
    "PlayerStats",
    "find_browser_binary",
    "is_gecko_browser",
]
