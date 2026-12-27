"""Copy PREDICTED.json from the bot folder into the output folder."""

import os
import shutil
import sys
from pathlib import Path


def main() -> int:
    bot_dir = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot"))
    out_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    out_dir.mkdir(parents=True, exist_ok=True)
    src = bot_dir / "PREDICTED.json"
    if not src.is_file():
        print(f"missing source file: {src}", file=sys.stderr)
        return 1
    shutil.copyfile(src, out_dir / "PREDICTED.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
