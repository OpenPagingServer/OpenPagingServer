from PyInstaller.building.api import COLLECT, EXE, PYZ
from PyInstaller.building.build_main import Analysis
from PyInstaller.utils.hooks import PY_DYLIB_PATTERNS, collect_data_files, collect_dynamic_libs


def build_bundle(root, *, bundle_tzdata=False):
    worker_modules = ["analyticsd", "belld", "livepaged", "messaged", "multicastgatewayd", "srv.plugins", "webd"]
    dynamic_paths = [root / "sip" / "triggers", root / "srv" / "web" / "pages"]
    dynamic_modules = [
        ".".join(path.relative_to(root).with_suffix("").parts)
        for directory in dynamic_paths
        for path in sorted(directory.rglob("*.py"))
        if path.name != "__init__.py"
    ]

    resource_paths = [
        *dynamic_paths,
        root / "sip" / "audio",
        root / "srv" / "web" / "assets",
        root / "srv" / "web" / "errors",
        root / "srv" / "web" / "markdown",
    ]
    datas = [
        (str(path), str(path.parent.relative_to(root)))
        for directory in resource_paths
        for path in sorted(directory.rglob("*"))
        if path.is_file() and not set(path.relative_to(root).parts) & {"__pycache__", "node_modules"}
    ]
    datas += [
        (str(root / "srv" / "web" / "demomode.html"), "srv/web"),
        (str(root / "ACKNOWLEDGMENTS.md"), "."),
        (str(root / "pyproject.toml"), "."),
        (str(root / "LICENSE"), "."),
    ]
    datas += collect_data_files("ots")
    if bundle_tzdata:
        datas += collect_data_files("tzdata")

    analysis = Analysis(
        [str(root / "index.py")],
        pathex=[str(root)],
        binaries=collect_dynamic_libs("wasmtime", search_patterns=[*PY_DYLIB_PATTERNS, "_libwasmtime.so"]),
        datas=datas,
        hiddenimports=worker_modules + dynamic_modules,
    )
    archive = PYZ(analysis.pure)
    executable = EXE(archive, analysis.scripts, [], exclude_binaries=True, name="OpenPagingServer", console=True, upx=False)
    return COLLECT(executable, analysis.binaries, analysis.datas, name="OpenPagingServer", upx=False)
