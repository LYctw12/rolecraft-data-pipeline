"""RoleCraft multi-source data pipeline."""

# Source checkout and standalone installations share the same versioned parser.
from pathlib import Path
import sys
_shared = Path(__file__).resolve().parents[3] / "rolecraft-ai" / "server"
if (_shared / "rolecraft_knowledge").is_dir():
    sys.path.append(str(_shared))
