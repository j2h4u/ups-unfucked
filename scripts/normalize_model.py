"""Prepare a validated legacy model conversion for the installer."""

import json
import sys
from pathlib import Path

from src.adapters import model_state_persistence as files
from src.adapters import model_state_schema as schema


def main() -> None:
    path = Path(sys.argv[1])
    state = json.loads(files.read_model_file(path))
    changed = schema.normalize_legacy_state(state, source=str(path))
    print(schema.canonical_json(state) if changed else "")


if __name__ == "__main__":
    main()
