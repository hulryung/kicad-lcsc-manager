"""Read placed parts from the saved board and local schematic hierarchy."""
from collections import defaultdict
import re

from .lib_table import LibTableError, _rows, _unescape

_PROPERTY = re.compile(r'\(property\s+"((?:[^"\\]|\\.)*)"\s+"((?:[^"\\]|\\.)*)"')
_LCSC = re.compile(r'C[0-9]+', re.I)
_KEYS = {"lcsc", "lcscpart", "lcscpartnumber", "lcscnumber", "lcscid",
         "lcscpartno", "lcsccode", "jlcpcbpart", "jlcpcbpartnumber"}


def project_parts(project):
    """Return part -> references, unassigned references and scan notices."""
    root = project.parent.resolve()
    pending = [project.with_suffix(ext) for ext in (".kicad_pcb", ".kicad_sch")
               if project.with_suffix(ext).is_file()]
    seen = set()
    by_ref = defaultdict(set)
    notices = []
    while pending:
        path = pending.pop().resolve()
        if path in seen:
            continue
        seen.add(path)
        if root not in path.parents or path.suffix not in (".kicad_pcb", ".kicad_sch"):
            notices.append(f"Skipped external sheet {path.name}")
            continue
        try:
            text = path.read_text(encoding="utf-8-sig")
            for _, row in _rows(text):
                kind = row[1:].split(None, 1)[0]
                if kind not in ("symbol", "footprint", "sheet"):
                    continue
                fields = {}
                for _, field in _rows(row):
                    match = _PROPERTY.match(field)
                    if match:
                        key = re.sub("[^a-z0-9]", "", _unescape(match[1]).lower())
                        fields[key] = _unescape(match[2]).strip()
                if kind == "sheet":
                    sheet = fields.get("sheetfile")
                    if sheet:
                        pending.append(path.parent / sheet.replace("${KIPRJMOD}", str(root)))
                    continue
                ref = fields.get("reference", "")
                if not ref or ref.startswith("#") or ref.endswith("?"):
                    continue
                ids = by_ref[ref]
                explicit = {value.upper() for key, value in fields.items()
                            if key in _KEYS and _LCSC.fullmatch(value)}
                ids.update(explicit)
                if not explicit:
                    # Only infer IDs from this plugin's footprint naming scheme.
                    name = fields.get("footprint", "")
                    if kind == "footprint":
                        head = re.match(r'\(footprint\s+"([^"]+)"', row)
                        name = head[1] if head else ""
                    match = re.match(r"^(C[0-9]+)_", name.split(":")[-1])
                    if match:
                        ids.add(match[1])
        except (OSError, ValueError, LibTableError) as exc:
            notices.append(f"{path.name}: {exc}")
    parts = defaultdict(list)
    missing = []
    for ref, ids in sorted(by_ref.items()):
        if len(ids) == 1:
            parts[next(iter(ids))].append(ref)
        elif ids:
            notices.append(f"{ref} has conflicting IDs: {', '.join(sorted(ids))}")
        else:
            missing.append(ref)
    return dict(parts), missing, notices
