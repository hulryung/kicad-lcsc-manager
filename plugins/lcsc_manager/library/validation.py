"""Compare electrical identifiers in converted KiCad files, across all units."""
from collections import Counter
import re

# Match complete strings first so property text cannot introduce fake pads.
_TOKEN = re.compile(r'"(?:[^"\\]|\\.)*"|[()]|[^\s()"]+')


def numbers(text, kind):
    stack = []
    values = []
    for token in _TOKEN.findall(text):
        if token == "(":
            stack.append([])
        elif token == ")":
            if not stack:
                raise ValueError("Unexpected closing parenthesis")
            fields = stack.pop()
            if len(fields) < 2 or fields[0] != kind:
                continue
            if kind == "number" and (not stack or stack[-1][:1] != ["pin"]):
                continue
            if kind == "pad" and fields[2:3] == ["np_thru_hole"]:
                continue
            value = fields[1].strip('"')
            if value:
                values.append(value)
        elif stack and len(stack[-1]) < 3:
            stack[-1].append(token)
    if stack:
        raise ValueError("Unclosed KiCad expression")
    return Counter(values)


def describe(values):
    items = sorted(values)
    return ", ".join(items[:10]) + (f" (+{len(items)-10})" if len(items) > 10 else "")


def check_connections(symbol, footprint):
    pins = numbers(symbol, "number")
    pads = numbers(footprint, "pad")
    notes = []
    for label, values in (
        ("Pins without pads", pins.keys() - pads.keys()),
        ("Pads without pins", pads.keys() - pins.keys()),
        ("Repeated pins", [n for n in pins if pins[n] > 1]),
        ("Repeated pads", [n for n in pads if pads[n] > 1]),
    ):
        if values:
            notes.append(f"{label}: {describe(values)}")
    if not pins or not pads:
        notes.append("No numbered pins or pads to compare.")
    return f"Distinct numbers: {len(pins)} pins, {len(pads)} pads", notes


def number_changes(before, after, kind):
    """Include changes in multiplicity, such as split exposed pads."""
    old, new = numbers(before, kind), numbers(after, kind)
    label = "Pin" if kind == "number" else "Pad"
    notes = []
    for change, diff in (("added", new - old), ("removed", old - new)):
        if diff:
            notes.append(f"{label} numbers {change}: {describe(diff.elements())}")
    return notes


def preview_changes(manager, info, use_symbol, use_footprint):
    """Read-only check for the search dialog, performed on its fetch worker."""
    from . import symbol_lib

    data = info["easyeda_data"]
    part = info["lcsc_id"]
    notes = []
    if use_symbol:
        symbol = manager.symbol_converter.convert(data, info, allow_placeholder=False)
        path = manager.symbol_lib_path
        if path and path.is_file():
            text = path.read_text(encoding="utf-8-sig")
            for old in symbol_lib.scan_symbols(text, path):
                if old.lcsc_id == part:
                    notes.extend(number_changes(text[old.start:old.end], symbol, "number"))
                    break
    if use_footprint:
        converter = manager.footprint_converter
        footprint = converter.convert(data, info)
        if manager.footprint_lib_path:
            path = manager.footprint_lib_path / (converter._get_footprint_name(info) + ".kicad_mod")
            if path.is_file():
                old = path.read_text(encoding="utf-8")
                try:
                    notes.extend(number_changes(old, footprint, "pad"))
                except ValueError as exc:
                    # Importing again is how a damaged file gets repaired.
                    notes.append(f"The existing footprint can't be read ({exc}).")
    if use_symbol and use_footprint:
        notes.extend(check_connections(symbol, footprint)[1])
    return notes
