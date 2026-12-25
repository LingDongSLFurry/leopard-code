from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4


@dataclass
class Call:
    name: str
    arguments: str
    id: str = field(default_factory=lambda: "call_" + uuid4().hex)
    provider_id: str = ""


@dataclass
class Turn:
    role: str
    text: str = ""
    calls: list[Call] = field(default_factory=list)
    result_for: Call | None = None
    native: Any = None
    origin: str = ""
