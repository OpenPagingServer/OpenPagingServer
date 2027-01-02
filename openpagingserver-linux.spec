import runpy
import sys
from pathlib import Path


if sys.platform != "linux":
    raise SystemExit("Build openpagingserver-linux.spec on Linux.")

root = Path(SPECPATH)
build_bundle = runpy.run_path(str(root / "scripts" / "pyinstaller_bundle.py"))["build_bundle"]
build_bundle(root)
