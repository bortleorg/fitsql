"""Which commit this copy of fitsql was built from.

The Docker build has no git, so it runs this file to save the commit next to the code. Without
Docker the commit comes from the checkout. Only the standard library is used here."""
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

REPOSITORY = "https://github.com/bortleorg/fitsql"
SAVED = Path(__file__).with_name("version.json")


def commit(git: Path) -> Optional[str]:
    """The commit checked out in the repository whose .git folder is `git`."""
    try:
        head = (git / "HEAD").read_text().strip()
        if head.startswith("ref: "):
            ref = head[5:]
            if (git / ref).is_file():
                head = (git / ref).read_text().strip()
            else:                                                # git gc moves refs into one file
                packed = (line.split() for line in (git / "packed-refs").read_text().splitlines())
                head = next((p[0] for p in packed if p[1:] == [ref]), "")
    except (OSError, UnicodeDecodeError):
        return None
    return head if re.fullmatch(r"[0-9a-f]{40,64}", head) else None


def load() -> dict:
    try:
        saved = json.loads(SAVED.read_text())
    except (OSError, ValueError):
        saved = {"commit": commit(Path(__file__).resolve().parent.parent / ".git"), "built": None}
    sha = saved["commit"]
    return {**saved, "short": sha and sha[:7], "url": sha and f"{REPOSITORY}/commit/{sha}"}


if __name__ == "__main__":
    SAVED.write_text(json.dumps({"commit": commit(Path(sys.argv[1])),
                                 "built": datetime.now(timezone.utc).isoformat(timespec="seconds")}))
    print("fitsql version:", SAVED.read_text())
