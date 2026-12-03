"""Desktop interface port contract (100% Python stdlib)."""
from dataclasses import dataclass
from typing import Optional, Protocol


@dataclass(frozen=True)
class DesktopWindowConfig:
    title: str = "Agent Dashboard"
    width: int = 1280
    height: int = 840
    host: str = "127.0.0.1"
    port: int = 0  # 0 binds to an ephemeral port
    db_path: Optional[str] = None
    brain_dir: Optional[str] = None
    poll_interval: float = 0.5
    no_browser: bool = False
    browser_path: Optional[str] = None


class DesktopShellPort(Protocol):
    """Contract for standalone desktop window shell implementations."""

    def launch(self, config: DesktopWindowConfig) -> int:
        ...
