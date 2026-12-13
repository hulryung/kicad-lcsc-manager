"""A read-only snapshot of the selected library, indexed by LCSC number."""
from collections import defaultdict
from dataclasses import dataclass, field
import re

from . import symbol_lib
from .model_link import model_rows
from .lib_table import LibTableError


@dataclass
class PartFiles:
    symbols: list = field(default_factory=list)
    footprints: list = field(default_factory=list)
    models: list = field(default_factory=list)
    unlinked: bool = False

    def missing(self):
        result = []
        if not self.symbols:
            result.append("Symbol")
        if not self.footprints:
            result.append("Footprint")
        if self.unlinked and self.models:
            result.append("Model link")
        return result + [name for name in ("STEP", "WRL") if name not in self.models]

    def summary(self):
        fields = []
        if self.symbols:
            fields.append("Symbol")
        if self.footprints:
            fields.append("Footprint")
        return ", ".join(fields + sorted(self.models)) or "—"


def inventory(manager, check_links=True):
    if manager.lib_base_path is None:
        raise ValueError("Choose a library folder under Settings.")
    parts = defaultdict(PartFiles)
    for symbol in symbol_lib.list_symbols(manager.symbol_lib_path):
        if re.fullmatch(r"C[0-9]+", symbol.lcsc_id):
            parts[symbol.lcsc_id].symbols.append(symbol.name)
    for path in manager.footprint_lib_path.glob("C*_*.kicad_mod"):
        part, _, package = path.stem.partition("_")
        if re.fullmatch(r"C[0-9]+", part) and path.is_file():
            parts[part].footprints.append(package)
            if not check_links:
                continue
            try:
                if not model_rows(path.read_text(encoding="utf-8-sig")):
                    parts[part].unlinked = True
            except (ValueError, OSError, LibTableError):
                pass
    for path in manager.model_3d_path.glob("C*.*"):
        if (path.suffix.lower() in (".step", ".wrl") and
                re.fullmatch(r"C[0-9]+", path.stem) and path.is_file()):
            parts[path.stem].models.append(path.suffix[1:].upper())
    return dict(parts)
