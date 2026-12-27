"""Bot-Hosting.net / direct-script entrypoint for the AliExpress Affiliate Telegram Bot."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

_SRC_DIR = str(Path(__file__).resolve().parent / "src")
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

from ae_bot.main import run_bot  # noqa: E402


def main() -> None:
    """Start the bot via long polling."""
    asyncio.run(run_bot())


if __name__ == "__main__":
    main()
