"""Add a 3D reference without regenerating pads, graphics or user fields."""
import re
from pathlib import Path

from .lib_table import _rows
from ..utils.files import sexpr_escape


def model_rows(text):
    if not re.match(r'^\s*\((?:module|footprint)\s', text):
        raise ValueError("Not a KiCad footprint")
    return [(pos, row) for pos, row in _rows(text) if re.match(r'\(model\s', row)]


def stage_link(manager, info, data, extension, stage, files, warnings, local=False):
    """Only touch the exact package. Never replace an unrelated model."""
    converter = manager.footprint_converter
    part = info["lcsc_id"]
    name = converter._get_footprint_name(info)
    path = manager.footprint_lib_path / (name + ".kicad_mod")
    if not path.is_file():
        warnings.append("Model saved separately. No matching library footprint to link.")
        return False
    text = path.read_bytes().decode("utf-8")
    rows = model_rows(text)
    uri = sexpr_escape(f"{converter.model_uri_base}/{part}.{extension}")
    if rows:
        if len(rows) != 1:
            warnings.append("Multiple model references kept. Check placement in KiCad.")
            return False
        pos, row = rows[0]
        match = re.match(r'\(model\s+"((?:[^"\\]|\\.)*)"', row)
        current = match[1] if match else ""
        if current == uri:
            return False
        other = "step" if extension == "wrl" else "wrl"
        if current != sexpr_escape(f"{converter.model_uri_base}/{part}.{other}"):
            warnings.append("Custom model reference kept. Check it in KiCad.")
            return False
        if (manager.model_3d_path / f"{part}.{other}").is_file():
            return False
        # Repair a broken LCSC reference while preserving its transform.
        text = text[:pos+match.start(1)] + uri + text[pos+match.end(1):]
    else:
        block = None
        if not local:
            converted = converter.convert(data, info, extension)
            generated = model_rows(converted)
            if len(generated) == 1:
                block = generated[0][1]
        if not block:
            block = (f'(model "{uri}" (offset (xyz 0 0 0)) '
                     '(scale (xyz 1 1 1)) (rotate (xyz 0 0 0)))')
            warnings.append("Model placed at the footprint origin. Verify orientation and height.")
        close = text.rstrip().rfind(")")
        newline = "\r\n" if "\r\n" in text else "\n"
        text = text[:close] + newline + "\t" + block + newline + text[close:]
    staged = Path(stage) / path.name
    staged.write_bytes(text.encode("utf-8"))
    files.append((staged, path))
    return True
