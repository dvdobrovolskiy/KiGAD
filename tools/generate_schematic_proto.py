"""Run with a Python environment containing grpcio-tools.

python tools/generate_schematic_proto.py C:/path/to/kicad-source
"""
import argparse
from pathlib import Path
from grpc_tools import protoc
import grpc_tools

parser = argparse.ArgumentParser()
parser.add_argument("kicad_source", type=Path)
args = parser.parse_args()
source = args.kicad_source / "api" / "proto"
output = Path(__file__).resolve().parents[1] / "kigad" / "ipc_proto"
output.mkdir(parents=True, exist_ok=True)
status = protoc.main(["protoc", "-I" + str(source),
    "-I" + str(Path(grpc_tools.__file__).parent / "_proto"),
    "--python_out=" + str(output), str(source / "common" / "envelope.proto"),
    str(source / "schematic" / "schematic_commands.proto")])
if status:
    raise SystemExit(status)
for directory in (output, output / "common", output / "schematic"):
    (directory / "__init__.py").touch(exist_ok=True)
print("Generated schematic IPC bindings in", output)
