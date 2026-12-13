"""Project inventory, fill-only imports and STEP links in temporary libraries."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

from test_import_safety import fixture, BomEntry, BomImporter, BomImportOptions
from lcsc_manager.library.project_parts import project_parts
from lcsc_manager.library.inventory import inventory

STEP = b"ISO-10303-21;\nHEADER;\nENDSEC;\nDATA;\nENDSEC;\nEND-ISO-10303-21;"


def test_project(root):
    project = root / "a.kicad_pro"
    project.with_suffix(".kicad_sch").write_text("""(kicad_sch
      (lib_symbols (symbol "ignored" (property "Reference" "U8") (property "LCSC" "C999")))
      (symbol (property "Reference" "U1") (property "LCSC Part #" "C1234"))
      (symbol (property "Reference" "R1"))
      (symbol (property "Reference" "R2") (property "LCSC" "C101"))
      (sheet (property "Sheetfile" "child.kicad_sch")))""")
    (root / "child.kicad_sch").write_text(
        '(kicad_sch (symbol (property "Reference" "U2") (property "LCSC" "c1234"))'
        '(sheet (property "Sheetfile" "a.kicad_sch")))')
    project.with_suffix(".kicad_pcb").write_text(
        '(kicad_pcb (footprint "lcsc_footprints:C100_0603" (property "Reference" "R3"))'
        '(footprint "R" (property "Reference" "R2") (property "LCSC" "C102")))')
    refs, missing, notes = project_parts(project)
    assert refs == {"C1234": ["U1", "U2"], "C100": ["R3"]}, refs
    assert missing == ["R1"] and "conflicting" in notes[0]


def test_step_only(root):
    lm, data, info = fixture(root)
    assert lm.import_component(data, info, True, True, False)["success"]
    fp = next(lm.footprint_lib_path.glob("*.kicad_mod"))
    fp.write_text(fp.read_text().replace("%R", "user-edited"))
    original = lm.symbol_lib_path.read_bytes()
    lm.model_3d_converter._download_obj = Mock(side_effect=AssertionError("OBJ requested"))
    result = lm.import_component(data, info, missing_only=True, formats=("step",))
    assert result["success"] and result["linked"] and not result["symbol"], result
    assert lm.symbol_lib_path.read_bytes() == original
    assert "user-edited" in fp.read_text() and "C100.step" in fp.read_text()
    assert inventory(lm)["C100"].missing() == ["WRL"]
    lm.model_3d_converter._download_step = Mock(side_effect=AssertionError("downloaded twice"))
    assert lm.import_component(data, info, missing_only=True, formats=("step",))["skipped"]
    assert fp.read_text().count("(model ") == 1


def test_standalone_export(root):
    lm, data, info = fixture(root)
    info["easyeda_data"] = data
    target = root / "export.stp"
    target.write_bytes(b"previous")
    assert not lm.export_step(info, target, lambda: True)
    assert target.read_bytes() == b"previous"
    assert lm.export_step(info, target)
    assert target.read_bytes().startswith(b"ISO-10303-21;")
    assert not lm.lib_base_path.exists()


def test_local_and_custom(root):
    lm, data, info = fixture(root)
    assert lm.import_component(data, info, False, True, False)["success"]
    fp = next(lm.footprint_lib_path.glob("*.kicad_mod"))
    source = root / "supplier.stp"
    source.write_bytes(b"<html>not a model</html>")
    def attach():
        return lm.import_component({}, info, False, False, True, missing_only=True, local_step=source)
    assert not attach()["success"] and "(model " not in fp.read_text()
    source.write_bytes(STEP)
    assert attach()["linked"] and "C100.step" in fp.read_text()
    assert not attach()["success"]
    file = lm.model_3d_path / "C100.step"
    assert file.read_bytes() == source.read_bytes()
    file.unlink()
    custom = fp.read_text().replace("C100.step", "my-model.step")
    fp.write_text(custom)
    result = attach()
    assert result["success"] and not result["linked"] and result["warnings"]
    assert fp.read_text() == custom


def test_existing_model_link(root):
    lm, data, info = fixture(root)
    assert lm.import_component(data, info, False, True, False)["success"]
    lm.model_3d_path.mkdir(parents=True)
    for ext in ("wrl", "step"):
        (lm.model_3d_path / ("C100." + ext)).write_bytes(b"edited")
    assert "Model link" in inventory(lm)["C100"].missing()
    result = lm.import_component(data, info, False, False, True, missing_only=True)
    assert result["linked"] and not result["model_3d"]
    assert (lm.model_3d_path / "C100.wrl").read_bytes() == b"edited"
    assert "Model link" not in inventory(lm)["C100"].missing()


def test_preserve_transform(root):
    lm, data, info = fixture(root)
    lm.footprint_lib_path.mkdir(parents=True)
    fp = lm.footprint_lib_path / "C100_DP9-TH.kicad_mod"
    old = f'(footprint "test" (model "{lm.footprint_converter.model_uri_base}/C100.wrl" (offset (xyz 1 2 3))))'
    fp.write_text(old)
    result = lm.import_component(data, info, False, False, True)
    assert result["linked"] and fp.read_text() == old.replace(".wrl", ".step")


def test_mismatch_and_cancel(root):
    lm, data, info = fixture(root)
    api = Mock()
    api.search_component.return_value = dict(info, easyeda_data=data)
    importer = BomImporter(api, lm)
    opts = BomImportOptions(missing_only=True, step_only=True)
    summary = importer.import_entries([BomEntry("C999")], opts)
    assert summary.failed and not lm.lib_base_path.exists()
    result = lm.import_component(data, info, should_cancel=lambda: True)
    assert result["cancelled"] and not lm.lib_base_path.exists()
    assert importer.import_entries([BomEntry("C100")], opts).imported
    api.search_component.reset_mock()
    assert importer.import_entries([BomEntry("C100")], opts).skipped == ["C100"]
    api.search_component.assert_not_called()


def test_partial_missing(root):
    lm, data, info = fixture(root)
    lm.model_3d_converter._download_step = lambda url: None
    result = lm.import_component(data, info, missing_only=True)
    assert result["warnings"] and result["success"] and not result["model_3d"], result
    assert result["symbol"] and result["footprint"]
    retry = lm.import_component(data, info, missing_only=True)
    assert not retry["success"] and retry["errors"]


if __name__ == "__main__":
    for name, test in list(globals().items()):
        if name.startswith("test_"):
            with TemporaryDirectory() as tmp:
                test(Path(tmp))
            print(f"{name}: PASS")
