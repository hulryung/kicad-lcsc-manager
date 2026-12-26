"""Offline component import tests with real converters and isolated libraries."""
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

import test_library_manager_uris as projects
import test_symbol_library as symbols
import test_footprint_converter_3d_uri as footprints
from lcsc_manager.library.transaction import publish
from lcsc_manager.library.validation import check_connections, preview_changes
from lcsc_manager.library.inventory import inventory
from lcsc_manager.bom.bom_importer import BomImporter, BomImportOptions
from lcsc_manager.bom.bom_parser import BomEntry


def fixture(tmp):
    projects._make_global_config(tmp)
    project = projects._setup_project(tmp, {})
    manager = symbols.LibraryManager(project)
    converter = manager.model_3d_converter
    converter._download_obj = lambda url: None
    converter._download_step = lambda url: b"ISO-10303-21;\nEND-ISO-10303-21;"
    data = {**symbols._easyeda(), **footprints._minimal_easyeda_data()}
    data["lcsc"]["number"] = "C100"
    return manager, data, symbols._info("C100", package="DP9-TH")


def test_step_and_same_basename(tmp):
    lm, data, info = fixture(tmp)
    table = lm.project_path.parent / "fp-lib-table"
    table.write_text('(fp_lib_table\n (lib (name "OTHER") (uri "${KIPRJMOD}/other/footprints.pretty"))\n)')
    result = lm.import_component(data, info)
    assert result["success"], result
    assert '"Footprint" "lcsc_footprints:C100_DP9-TH"' in lm.symbol_lib_path.read_text()
    fp = next(lm.footprint_lib_path.glob("*.kicad_mod")).read_text()
    assert "C100.step" in fp and "C100.wrl" not in fp
    assert result["model_3d"]["step"].is_file()
    assert "Only STEP" in str(result["warnings"])
    table.write_text('(fp_lib_table\n (lib (name "custom") (uri "${KIPRJMOD}/libs/lcsc/footprints.pretty"))\n)')
    assert lm._get_footprint_lib_nickname() == "custom"


def test_adjacent_and_wrapped_rows(tmp):
    lm, data, info = fixture(tmp)
    table = lm.project_path.parent / "fp-lib-table"
    table.write_text('(fp_lib_table (lib (name "other") (uri "/other/footprints.pretty"))'
                     '(lib (name "exact")\n(uri "${KIPRJMOD}/libs/lcsc/footprints.pretty")))')
    original = table.read_bytes()
    result = lm.import_component(data, info)
    assert result["success"] and table.read_bytes() == original
    assert '"Footprint" "exact:C100_DP9-TH"' in lm.symbol_lib_path.read_text()


def test_foreign_nickname(tmp):
    lm, data, info = fixture(tmp)
    table = lm.project_path.parent / "fp-lib-table"
    table.write_text('(fp_lib_table (lib (name "lcsc_footprints") (uri "/unrelated.pretty")))')
    original = table.read_bytes()
    result = lm.import_component(data, info)
    assert not result["success"] and "already points elsewhere" in str(result["errors"])
    assert not lm.symbol_lib_path.exists() and not lm.model_3d_path.exists()
    assert table.read_bytes() == original


def test_invalid_models(tmp):
    lm, data, info = fixture(tmp)
    lm.model_3d_converter._download_step = lambda url: b"ISO-10303-21; truncated"
    lm.model_3d_converter._download_obj = lambda url: "v 1 1 1\nusemtl missing\nf 1 2 3"
    assert not lm.import_component(data, info)["success"]
    assert not lm.model_3d_path.exists()


def test_failed_download_keeps_existing(tmp):
    lm, data, info = fixture(tmp)
    lm.model_3d_converter._download_step = lambda url: None
    lm.model_3d_path.mkdir(parents=True)
    wrl = lm.model_3d_path / "C100.wrl"
    wrl.write_bytes(b"edited")
    result = lm.import_component(data, info)
    assert not result["success"] and result["errors"]
    assert wrl.read_bytes() == b"edited" and not lm.symbol_lib_path.exists()


def test_missing_source(tmp):
    lm, data, info = fixture(tmp)
    data["packageDetail"]["dataStr"]["shape"] = []
    only = lm.import_component(data, info, False, False, True)
    assert not only["success"] and only["errors"]
    both = lm.import_component(data, info)
    assert both["success"] and not both["model_3d"] and both["warnings"]
    assert "(model " not in next(lm.footprint_lib_path.glob("*.kicad_mod")).read_text()


def test_conversion_failure(tmp):
    lm, data, info = fixture(tmp)
    with patch.object(lm.footprint_converter, "convert", side_effect=ValueError("bad pad")):
        result = lm.import_component(data, info)
    assert not result["success"] and not lm.symbol_lib_path.exists()
    assert not lm.model_3d_path.exists()
    data["dataStr"]["shape"] = []
    result = lm.import_component(data, info)
    assert not result["success"] and not lm.footprint_lib_path.exists()


def test_storage_failure(tmp):
    lm, data, info = fixture(tmp)
    lm.model_3d_path.parent.mkdir(parents=True)
    lm.model_3d_path.write_text("blocked")
    result = lm.import_component(data, info)
    assert not result["success"] and not result["model_3d"]
    assert not lm.symbol_lib_path.exists()


def test_rollback(tmp):
    src, old, new, fail = (tmp / name for name in ("src", "old", "new", "fail"))
    src.write_text("replacement")
    old.write_text("previous")
    replace = os.replace

    def interrupt(source, target):
        if target == fail:
            raise OSError("simulated failure")
        replace(source, target)

    with patch.object(os, "replace", interrupt):
        try:
            publish([(src, old), (src, new), (src, fail)])
        except OSError as exc:
            assert "simulated" in str(exc)
        else:
            raise AssertionError("write should have failed")
    assert old.read_text() == "previous" and not new.exists()
    assert not list(tmp.glob(".lcsc-*"))


def test_multi_unit_and_mechanical(tmp):
    sym = '(symbol "U" (symbol "A" (pin input line (number "A1"))) (symbol "B" (pin passive line (number "2"))))'
    fp = '(footprint "X" (pad A1 smd rect) (pad "2" smd oval) (pad "3" np_thru_hole circle) (pad "" thru_hole circle))'
    assert not check_connections(sym, fp)[1]
    _, notes = check_connections(sym, fp.replace('"2" smd', '"EP" smd') + '(pad A1 smd rect)')
    assert notes == ["Pins without pads: 2", "Pads without pins: EP", "Repeated pads: A1"]


def test_inventory_and_preview(tmp):
    lm, data, info = fixture(tmp)
    assert lm.import_component(data, info)["success"]
    parts = inventory(lm)
    assert parts["C100"].summary() == "Symbol, Footprint, STEP"
    assert parts["C100"].footprints == ["DP9-TH"]
    path = lm.symbol_lib_path
    path.write_text(path.read_text().replace('(number "2"', '(number "3"'))
    snapshot = path.read_bytes()
    notes = preview_changes(lm, dict(info, easyeda_data=data), True, True)
    assert "Pin numbers added: 2" in notes and "Pin numbers removed: 3" in notes, notes
    assert path.read_bytes() == snapshot


def test_preview_of_a_damaged_footprint(tmp):
    """0.12.0 could write such a file, and then refused to replace it."""
    lm, data, info = fixture(tmp)
    assert lm.import_component(data, info)["success"]
    path = next(lm.footprint_lib_path.glob("*.kicad_mod"))
    path.write_text('(module x (layer F.Cu)\n\t(pad 1) smd rect (at 0 0))\n)')
    notes = preview_changes(lm, dict(info, easyeda_data=data), True, True)
    assert any("existing footprint can't be read" in note for note in notes), notes
    assert lm.import_component(data, info)["success"] and "(pad 1)" not in path.read_text()


def test_bom_warnings(tmp):
    lm, data, info = fixture(tmp)

    class Api:
        def search_component(self, part):
            return dict(info, easyeda_data=data)

    summary = BomImporter(Api(), lm).import_entries([BomEntry("C100")], BomImportOptions())
    part = summary.imported[0]
    assert "2 pins" in part.validation and "Pins without pads" in str(part.warnings)


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            with tempfile.TemporaryDirectory() as tmp:
                fn(Path(tmp))
            print(f"{name}: PASS")
