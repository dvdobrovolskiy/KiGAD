"""Build the standalone IPC plugin for the patched KiCad schematic editor."""
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]
DESTINATION = "com.kigad.schematic"


if __name__ == "__main__":
    version = (ROOT / "version.txt").read_text().strip()
    output = ROOT / "dist" / f"KiGAD-{version}-schematic.zip"
    output.parent.mkdir(exist_ok=True)
    with ZipFile(output, "w", ZIP_DEFLATED) as bundle:
        files = [ROOT / "schematic_plugin" / f for f in ("main.py", "background.py", "plugin.json", "requirements.txt")]
        for file in files + [ROOT / "LICENSE"]:
            bundle.write(file, f"{DESTINATION}/{file.name}")
        for file in sorted((ROOT / "kigad").rglob("*")):
            if file.is_file() and "__pycache__" not in file.parts and file.suffix in {".py", ".pyi", ".png"}:
                bundle.write(file, f"{DESTINATION}/{file.relative_to(ROOT).as_posix()}")
    print(output)
