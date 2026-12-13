"""Opt-in integration test for real parts in an isolated project."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

import test_library_manager_uris as projects
from lcsc_manager.api.lcsc_api import LCSCAPIClient
from lcsc_manager.library.library_manager import LibraryManager
from lcsc_manager.library.validation import preview_changes
from lcsc_manager.utils.kicad_host import NullHost


def check(root):
    projects._make_global_config(root)
    manager = LibraryManager(projects._setup_project(root, {}), host=NullHost())
    client = LCSCAPIClient()
    parts = {"C7950": 8, "C7220642": 14, "C25804": 2, "C2939726": 5}
    for part, count in parts.items():
        info = client.search_component(part)
        assert info and info["lcsc_id"] == part, part
        result = manager.import_component(info["easyeda_data"], info)
        assert result["success"] and not result["warnings"], result
        assert result["validation"] == f"Distinct numbers: {count} pins, {count} pads"
        assert not preview_changes(manager, info, True, True)
        assert set(result["model_3d"]) == {"step", "wrl"}
        fp = manager.footprint_lib_path / (result["footprint"] + ".kicad_mod")
        assert f"/{part}.wrl" in fp.read_text(encoding="utf-8")
        assert all(path.stat().st_size > 0 for path in result["model_3d"].values())
        print(f"live import {part}: PASS")

    cli = shutil.which("kicad-cli")
    if not cli:
        print("KiCad export: SKIP")
        return
    for mode, library in (("sym", manager.symbol_lib_path), ("fp", manager.footprint_lib_path)):
        out = root / mode
        out.mkdir()
        run = subprocess.run([cli, mode, "export", "svg", "-o", str(out), str(library)],
                             env=dict(os.environ, KICAD_CONFIG_HOME=str(root / "cfg")),
                             capture_output=True, text=True, timeout=60)
        svgs = list(out.glob("*.svg"))
        assert run.returncode == 0 and len(svgs) >= len(parts), (svgs, run.stdout, run.stderr)
        assert all(svg.stat().st_size > 0 for svg in svgs)
        print(f"KiCad {mode} exported {len(svgs)} SVGs: PASS")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        check(Path(folder))
