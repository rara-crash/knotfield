"""KF-CORE (KNOTFIELD hub) — S1: スキーマ＋ストア層 / S2: MCP口。"""

from .contact import (
    AWAKE_WITHIN_SECONDS,
    CONTACT_ACTIONS,
    STALE_AFTER_SECONDS,
    classify_contact,
)
from .db import MIGRATIONS, connect, migrate, schema_version
from .server import (
    DEFAULT_PORT,
    TOOL_NAMES,
    Hub,
    make_claude_code_snippet,
    make_server,
    tools_list,
)
from .store import (
    AWAY_WITHIN,
    BOUNDARY_NOTICE,
    INSTRUCTION_STATES,
    ONLINE_WITHIN,
    RESERVED_STATES,
    TRANSITIONS,
    InvalidTransitionError,
    ReservedStateError,
    Store,
)

__all__ = [
    "AWAKE_WITHIN_SECONDS",
    "CONTACT_ACTIONS",
    "STALE_AFTER_SECONDS",
    "classify_contact",
    "MIGRATIONS",
    "connect",
    "migrate",
    "schema_version",
    "AWAY_WITHIN",
    "BOUNDARY_NOTICE",
    "INSTRUCTION_STATES",
    "ONLINE_WITHIN",
    "RESERVED_STATES",
    "TRANSITIONS",
    "InvalidTransitionError",
    "ReservedStateError",
    "Store",
    "DEFAULT_PORT",
    "TOOL_NAMES",
    "Hub",
    "make_claude_code_snippet",
    "make_server",
    "tools_list",
]
