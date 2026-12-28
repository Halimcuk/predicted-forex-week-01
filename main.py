#!/usr/bin/env python3
"""Offline harness (program/v1) for predicted-forex-week-01.

Copies PREDICTED.json from the directory containing this file into the
output directory, byte-identical, so the submission dossier can be built
without any network access. Running it twice produces identical bytes.

Output directory resolution:
  1. $OUTPUT_DIR when set
  2. /output when it exists and is writable
  3. ./output next to this file
The output directory is never deleted.
"""

import os
import sys


def resolve_output_dir(base_dir):
    env_dir = os.environ.get("OUTPUT_DIR")
    if env_dir:
        return env_dir
    if os.path.isdir("/output") and os.access("/output", os.W_OK):
        return "/output"
    return os.path.join(base_dir, "output")


def main():
    base_dir = os.path.dirname(os.path.abspath(__file__))
    source = os.path.join(base_dir, "PREDICTED.json")
    if not os.path.isfile(source):
        print(f"PREDICTED.json not found next to main.py: {source}", file=sys.stderr)
        return 1

    output_dir = resolve_output_dir(base_dir)
    os.makedirs(output_dir, exist_ok=True)
    destination = os.path.join(output_dir, "PREDICTED.json")

    # Copy raw bytes so the result is byte-identical to the bound file.
    with open(source, "rb") as src:
        payload = src.read()
    with open(destination, "wb") as dst:
        dst.write(payload)

    print(f"copied {len(payload)} bytes to {destination}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
