#!/usr/bin/env python3
"""Sandbox entrypoint: copy PREDICTED.json to /output/PREDICTED.json.

The live bot (bot.py) runs on our own infrastructure against
predicted.gg; the grader sandbox only needs the bind file, byte
for byte.  Falls back to the repo-local copy when /bot is absent
(local runs and tests).
"""

import os
import shutil
import sys


def main():
    source = "/bot/PREDICTED.json"
    if not os.path.exists(source):
        source = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              "PREDICTED.json")
    os.makedirs("/output", exist_ok=True)
    shutil.copyfile(source, "/output/PREDICTED.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
