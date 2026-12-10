from __future__ import annotations

import sys
from typing import Sequence

_USAGE = "usage: aiml <command> [options]"


def main(argv: Sequence[str]) -> int:
    sys.stderr.write(_USAGE + "\n")
    return 1
