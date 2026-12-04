import os
import sys
from pathlib import Path

os.environ["KIGAD_NO_REGISTER"] = "1"
os.environ.setdefault("KIGAD_KICAD_VERSION", "10.0")
# Works both from the source checkout and from the installed plugin directory.
root = Path(__file__).resolve().parent
sys.path.insert(0, str(root if (root / "kigad").is_dir() else root.parent))
from kigad.schematic_service import main

if __name__ == "__main__":
    main(background="--background" in sys.argv)
