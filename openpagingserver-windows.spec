import runpy
from pathlib import Path


root = Path(SPECPATH)
build_bundle = runpy.run_path(str(root / "scripts" / "pyinstaller_bundle.py"))["build_bundle"]
build_bundle(root, bundle_tzdata=True)
