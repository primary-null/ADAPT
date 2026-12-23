"""Print the CHANGELOG.md section for one version, followed by install and verification notes."""
from __future__ import annotations

import argparse
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
WHEEL_URL = "https://github.com/primary-null/ADAPT/releases/download/v{v}/adapt_adb-{v}-py3-none-any.whl"


def section(changelog: str, version: str) -> str:
    """The text under `## VERSION`, up to the next version heading."""
    parts = re.split(r"^## +(.+?) *$", changelog.replace("\r\n", "\n"), flags=re.MULTILINE)
    bodies = [body.strip() for title, body in zip(parts[1::2], parts[2::2]) if title == version]
    if len(bodies) != 1 or not bodies[0]:
        raise ValueError(f"CHANGELOG.md needs exactly one non-empty section for {version}")
    return bodies[0]


def notes(changelog: str, version: str) -> str:
    url = WHEEL_URL.format(v=version)
    return f"""{section(changelog, version)}

### Install

Python 3.11 or newer and pipx are required. To upgrade, close any AI client that is running
`adapt mcp`, then add `--force`.

```text
pipx install "{url}"
```

With the MCP server:

```text
pipx install "adapt-adb[mcp] @ {url}"
```

The source archive is for developers. `SHA256SUMS.txt` and GitHub build attestations are included.
"""


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version", help="for example 0.2.0")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    text = notes((ROOT / "CHANGELOG.md").read_text(encoding="utf-8"), args.version)
    args.output.write_text(text, encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
