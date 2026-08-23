"""Plugin registration: the ``register(ctx)`` entry point Hermes calls, plus
the small config-validation/env-seeding hooks it wires in. Kept separate
from ``platform.py``'s ``MinecraftAdapter`` so each file stays under the
brief's ~200-line guidance and so "how Hermes finds/validates this platform"
is one clearly-bounded concern.
"""
from __future__ import annotations

import os
from typing import Optional

from .platform import MinecraftAdapter, resolve_socket_path

DEFAULT_CHAT_ID = "minecraft"

# mc-bot's own SayQueue (src/chat/say.ts) already flattens markdown, splits
# at 250 chars, and paces to 1 line/sec -- this is the PRIMARY control
# keeping replies chat-sized; the splitter is only the safety net for when
# the model overshoots.
DEFAULT_PLATFORM_HINT = (
    "You are chatting inside Minecraft through the in-game chat. Chat renders "
    "plain unformatted text and each line is limited to 256 characters. Reply "
    "in ONE short plain-text sentence, aiming for under 200 characters. Never "
    "use markdown, code fences, bullet lists, headings, tables, or emoji -- "
    "plain sentences only. Longer replies get split across several chat lines "
    "and read poorly, so keep it brief and conversational."
)


def check_requirements() -> bool:
    """Connecting to the chat socket needs only the stdlib."""
    return True


def validate_config(config) -> bool:
    extra = getattr(config, "extra", {}) or {}
    return bool(resolve_socket_path(extra))


def is_connected(config) -> bool:
    return validate_config(config)


def _env_enablement() -> Optional[dict]:
    """Seed ``PlatformConfig.extra`` from env vars during gateway config
    load, so MC_CHAT_SOCKET alone enables the platform without a
    config.yaml block."""
    sock = (os.getenv("MINECRAFT_SOCKET_PATH") or os.getenv("MC_CHAT_SOCKET") or "").strip()
    if not sock:
        return None
    seed: dict = {"socket_path": sock}
    if os.getenv("MINECRAFT_TRIGGER_PREFIXES") is not None:
        seed["trigger_prefixes"] = os.getenv("MINECRAFT_TRIGGER_PREFIXES")
    home = os.getenv("MINECRAFT_HOME_CHANNEL") or DEFAULT_CHAT_ID
    seed["home_channel"] = {"chat_id": home, "name": "Minecraft chat"}
    return seed


def register(ctx):
    """Plugin entry point: called by the Hermes plugin system."""
    ctx.register_platform(
        name="minecraft",
        label="Minecraft",
        adapter_factory=lambda cfg: MinecraftAdapter(cfg),
        check_fn=check_requirements,
        validate_config=validate_config,
        is_connected=is_connected,
        # The socket path has a default (matching mc-bot's own runtime.ts
        # default), so nothing is hard-required.
        required_env=[],
        install_hint=(
            "Requires mc-bot's chat socket to already be running -- set "
            "MC_CHAT_SOCKET / extra.socket_path to its path (default: "
            "/tmp/mc-bot-chat.sock). This plugin never starts mc-bot itself."
        ),
        env_enablement_fn=_env_enablement,
        cron_deliver_env_var="MINECRAFT_HOME_CHANNEL",
        # NOTE: usernames on online-mode=false servers are unauthenticated --
        # these lists are spam control, not authentication.
        allowed_users_env="MINECRAFT_ALLOWED_USERS",
        allow_all_env="MINECRAFT_ALLOW_ALL_USERS",
        # Wire limit is 256; mc-bot's SayQueue splits at 250. Informational --
        # splits_long_messages means the gateway never pre-truncates.
        max_message_length=250,
        emoji="⛏️",
        pii_safe=False,
        # In-game usernames are spoofable on offline-mode servers; do not
        # let chat trigger the /update command.
        allow_update_command=False,
        platform_hint=(os.getenv("MINECRAFT_PLATFORM_HINT") or DEFAULT_PLATFORM_HINT),
    )
