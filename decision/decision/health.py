"""Docker HEALTHCHECK: healthy if the main loop touched its heartbeat recently.

The loop touches the heartbeat file at least every 30 s while it waits for the next cycle, and
after every device during a cycle (each API call times out after 30 s). If the loop is stuck,
the file gets old.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

MAX_AGE_S = 180


def main() -> int:
    path = Path(os.environ.get("HEALTH_FILE", "/tmp/decision-heartbeat"))
    try:
        age = time.time() - path.stat().st_mtime
    except FileNotFoundError:
        print("no heartbeat yet")
        return 1
    if age > MAX_AGE_S:
        print(f"last heartbeat {age:.0f}s ago")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
