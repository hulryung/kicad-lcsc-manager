"""Registering libraries through KiCad 11's library commands (IPC build, #19).

A stand-in KiCad session keeps its library tables in memory, apart from the
files, the way KiCad does, so the tests can tell "written to the file" from
"known to the running session". It follows KiCad's
common/api/api_handler_libraries.cpp: what each command answers, that a table
changed on disk isn't overwritten, and that an editor that isn't open doesn't
handle its library type.

- supported: KiCad adds the rows and rereads the libraries; no notice.
- not supported (KiCad 10; 11.0.0-rc1, which can't add rows) or failing: the
  files are written as before and the notice to reopen the project is shown.

Uses kicad-python's real messages where it's installed, otherwise a minimal
copy of them. Run with: python3 tests/test_ipc_library_commands.py
"""
import sys
import tempfile
import types as pytypes
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "plugins"))

import lcsc_manager.utils.config as cfgmod
from lcsc_manager.library.lib_table import library_rows
from lcsc_manager.library.library_manager import LibraryManager
from lcsc_manager.utils.config import Config
from lcsc_manager.utils.kicad_host import IpcHost, KiCadHost, SwigHost
from lcsc_manager.utils.session import needs_reopen


def _install_minimal_kipy():
    """The parts of kicad-python 0.9 these commands use."""
    def message(name, **fields):
        def init(self):
            for field, default in fields.items():
                setattr(self, field, default() if callable(default) else default)
        return type(name, (), {"__init__": init, "__slots__": tuple(fields)})

    class Repeated(list):
        def __init__(self, item=None):
            super().__init__()
            self._item = item

        def add(self):
            self.append(self._item())
            return self[-1]

    entry = message("LibraryTableEntry", nickname="", uri="", type=0, scope=0,
                    description="", disabled=False)
    item = message("LibraryIdentifier", library_nickname="", entry_name="")
    status = message("LibraryStatusEntry", entry=entry, status=0)
    command_status = message("LibraryCommandStatus", code=0, error_message="")
    for code, name in enumerate(("UNKNOWN", "OK", "NOT_FOUND", "READ_ONLY",
                                 "ALREADY_EXISTS", "ERROR")):
        setattr(command_status, "LCS_" + name, code)

    names = ("kipy", "kipy.errors", "kipy.proto", "kipy.proto.common",
             "kipy.proto.common.types", "kipy.proto.common.commands",
             "kipy.proto.common.types.library_types_pb2",
             "kipy.proto.common.commands.library_commands_pb2")
    for name in names:
        module = pytypes.ModuleType(name)
        sys.modules[name] = module
        parent, _, child = name.rpartition(".")
        if parent:
            setattr(sys.modules[parent], child, module)
    sys.modules["kipy.errors"].ApiError = type("ApiError", (Exception,), {})
    sys.modules["kipy.errors"].ConnectionError = type("ConnectionError", (Exception,), {})
    sys.modules["kipy.proto.common.types"].DocumentType = pytypes.SimpleNamespace(
        DOCTYPE_SCHEMATIC=1, DOCTYPE_PCB=3)
    vars(sys.modules["kipy.proto.common.types.library_types_pb2"]).update(
        LT_SYMBOL=1, LT_FOOTPRINT=2, LTS_GLOBAL=1, LTS_PROJECT=2,
        LibraryTableEntry=entry, LibraryCommandStatus=command_status)
    vars(sys.modules["kipy.proto.common.commands.library_commands_pb2"]).update(
        AddLibraryTableEntry=message("AddLibraryTableEntry", entry=entry, scope=0),
        GetLibraryStatuses=message("GetLibraryStatuses", types=list, scope=0),
        LibraryStatusResponse=message("LibraryStatusResponse",
                                      libraries=lambda: Repeated(status)),
        ReloadLibrary=message("ReloadLibrary", type=0, scope=0, nickname=list),
        GetLibraryItems=message("GetLibraryItems", type=0, nickname=list),
        LibraryItemsResponse=message("LibraryItemsResponse",
                                     items=lambda: Repeated(item)))


try:
    import kipy.proto.common.commands.library_commands_pb2  # noqa: F401
except ImportError:
    _install_minimal_kipy()

from kipy.errors import ApiError, ConnectionError as KipyConnectionError
from kipy.proto.common.commands import library_commands_pb2 as commands
from kipy.proto.common.types import DocumentType, library_types_pb2 as types

STATUS = types.LibraryCommandStatus
KICAD_11 = {"AddLibraryTableEntry", "GetLibraryStatuses", "ReloadLibrary", "GetLibraryItems"}
KICAD_11_RC1 = KICAD_11 - {"AddLibraryTableEntry"}
KICAD_10 = set()


class FakeKiCad:
    """A KiCad session with a project open. `failing` maps a command to the
    exception, or the LibraryCommandStatus code, it answers with."""

    def __init__(self, project_dir, config_dir, supported=KICAD_11, failing=None,
                 editors=("sym", "fp")):
        self.project_dir, self.config_dir = Path(project_dir), Path(config_dir)
        self.supported, self.failing = supported, failing or {}
        self.editors = {{"sym": types.LT_SYMBOL, "fp": types.LT_FOOTPRINT}[e] for e in editors}
        self.after = {}                # command -> called once it's carried out
        self.sent = []
        self._client = self            # kipy.KiCad keeps its client there
        self.open_project()

    def open_project(self):
        """Read the tables, as KiCad does when it opens the project."""
        self.tables, self.stamps, self.loaded = {}, {}, {}
        for lib_type in (types.LT_SYMBOL, types.LT_FOOTPRINT):
            for scope in (types.LTS_GLOBAL, types.LTS_PROJECT):
                self._read(lib_type, scope)

    def _path(self, lib_type, scope):
        folder = self.config_dir if scope == types.LTS_GLOBAL else self.project_dir
        return folder / ("sym-lib-table" if lib_type == types.LT_SYMBOL else "fp-lib-table")

    def _read(self, lib_type, scope):
        path = self._path(lib_type, scope)
        self.tables[lib_type, scope] = dict(library_rows(path))
        self.stamps[lib_type, scope] = path.read_bytes() if path.exists() else None
        for key in [k for k in self.loaded if k[:2] == (lib_type, scope)]:
            del self.loaded[key]

    def _names_on_disk(self, lib_type, uri):
        path = Path(uri.replace("${KIPRJMOD}", str(self.project_dir)))
        if lib_type == types.LT_FOOTPRINT:
            return sorted(p.stem for p in path.glob("*.kicad_mod"))
        text = path.read_text() if path.exists() else ""
        return [part.split('"')[0] for part in text.split('(symbol "')[1:]]

    def get_open_documents(self, kind):
        if kind != DocumentType.DOCTYPE_PCB:
            raise ApiError("no handler available")
        project = pytypes.SimpleNamespace(path=str(self.project_dir), name="board")
        return [pytypes.SimpleNamespace(project=project, board_filename="board.kicad_pcb")]

    def send(self, command, reply_type):
        name = type(command).__name__
        self.sent.append(name)
        if name not in self.supported:
            raise ApiError(f"no handler available for request of type {name}")
        failure = self.failing.get(name)
        if isinstance(failure, Exception):
            if name in self.after:
                getattr(self, "_" + name)(command, reply_type())
            raise failure
        reply = reply_type()
        if failure is not None:
            reply.code, reply.error_message = failure, "failed"
            return reply
        getattr(self, "_" + name)(command, reply)
        return reply

    def _AddLibraryTableEntry(self, command, reply):
        entry, key = command.entry, (command.entry.type, command.scope)
        path = self._path(*key)
        if entry.nickname in self.tables[key]:
            reply.code = STATUS.LCS_ALREADY_EXISTS
            return
        if (path.read_bytes() if path.exists() else None) != self.stamps[key]:
            reply.code, reply.error_message = STATUS.LCS_ERROR, "changed on disk"
            return
        header = "sym_lib_table" if entry.type == types.LT_SYMBOL else "fp_lib_table"
        text = path.read_text() if path.exists() else f"({header}\n\t(version 7)\n)\n"
        path.write_text(text.rstrip()[:-1] + (
            f'\t(lib (name "{entry.nickname}") (type "KiCad") (uri "{entry.uri}") '
            f'(options "") (descr "{entry.description}"))\n)\n'))
        self._read(*key)
        reply.code = STATUS.LCS_OK

    def _GetLibraryStatuses(self, command, reply):
        for lib_type in command.types:
            for nickname, uri in self.tables[lib_type, command.scope].items():
                entry = reply.libraries.add().entry
                entry.nickname, entry.uri = nickname, uri

    def _ReloadLibrary(self, command, reply):
        if command.type not in self.editors:
            raise ApiError("no handler available")
        key = (command.type, command.scope)
        reply.code = STATUS.LCS_OK
        for nickname in command.nickname:
            if nickname not in self.tables[key]:
                reply.code = STATUS.LCS_NOT_FOUND
            elif key + (nickname,) in self.loaded:
                self.loaded[key + (nickname,)] = self._names_on_disk(
                    command.type, self.tables[key][nickname])

    def _GetLibraryItems(self, command, reply):
        if command.type not in self.editors:
            raise ApiError("no handler available")
        for nickname in command.nickname:
            for scope in (types.LTS_PROJECT, types.LTS_GLOBAL):
                uri = self.tables[command.type, scope].get(nickname)
                if uri is None:
                    continue
                names = self.loaded.setdefault(
                    (command.type, scope, nickname), self._names_on_disk(command.type, uri))
                for name in names:
                    item = reply.items.add()
                    item.library_nickname, item.entry_name = nickname, name
                break


class _Converters:
    """Writes a symbol and a footprint without EasyEDA data."""
    def _get_symbol_name(self, info):
        return "SYM_" + info["lcsc_id"]

    def _get_footprint_name(self, info):
        return info["lcsc_id"] + "_PKG"


def _setup(shared=False, before=None, host=None, **kicad):
    root = Path(tempfile.mkdtemp())
    project, config_dir = root / "board", root / "config"
    project.mkdir()
    config_dir.mkdir()
    (project / "board.kicad_pcb").write_text("")
    (config_dir / "sym-lib-table").write_text("(sym_lib_table\n\t(version 7)\n)\n")
    (config_dir / "fp-lib-table").write_text("(fp_lib_table\n\t(version 7)\n)\n")
    cfg = Config(config_path=root / "global.json")
    if shared:
        cfg.save_global_settings({"library_location": "shared",
                                  "shared_library_path": str(root / "shared")})
    cfgmod._config_instance = cfg                  # never the real user config
    if before:
        before(project)
    session = FakeKiCad(project, config_dir, **kicad)
    lm = LibraryManager(project / "board.kicad_pcb", kicad_config_dir=config_dir,
                        host=host or IpcHost(session, env={}))
    names = _Converters()

    def stage_symbol(data, info, path):
        name = names._get_symbol_name(info)
        text = path.read_text() if path.exists() else "(kicad_symbol_lib\n)\n"
        path.write_text(text.rstrip()[:-1] + f'(symbol "{name}")\n)\n')
        return name, text

    lm._stage_symbol = stage_symbol
    lm.footprint_converter = pytypes.SimpleNamespace(
        _get_footprint_name=names._get_footprint_name,
        convert=lambda data, info, extension: '(footprint "x")\n')
    return lm, session, project, config_dir


def _import(lm, part="C1", footprint=True):
    import lcsc_manager.library.library_manager as module
    saved = module.check_connections
    module.check_connections = lambda *a: ("", [])
    try:
        result = lm.import_component({}, {"lcsc_id": part}, True, footprint, False)
    finally:
        module.check_connections = saved
    assert result["success"] and not result["errors"], result
    assert not any("Check library registration" in w for w in result["warnings"]), result
    return result


def _assert_reopen_notice(result):
    assert result["restart_required"] is True, result
    assert any("Reopen this project" in n for n in result["notifications"]), result


def _assert_quiet(result):
    assert result["restart_required"] is False and result["notifications"] == [], result
    assert result["symbol_ready"] is True and not needs_reopen(result), result


def _rows(folder, kind):
    return dict(library_rows(folder / f"{kind}-lib-table"))


# ─── supported ────────────────────────────────────────────────────────

def test_supported_registers_without_a_notice():
    lm, kicad, project, _ = _setup()
    _assert_quiet(_import(lm))
    assert _rows(project, "sym") == {
        "lcsc_imported": "${KIPRJMOD}/libs/lcsc/symbols/lcsc_imported.kicad_sym"}
    assert _rows(project, "fp") == {
        "lcsc_footprints": "${KIPRJMOD}/libs/lcsc/footprints.pretty"}
    assert "LCSC Manager" in (project / "sym-lib-table").read_text()   # still ours
    assert kicad.tables[types.LT_FOOTPRINT, types.LTS_PROJECT] == _rows(project, "fp")
    print("test_supported_registers_without_a_notice: PASS")


def test_supported_next_import_reloads_the_loaded_library():
    lm, kicad, _, _ = _setup()
    _import(lm, "C1")
    _assert_quiet(_import(lm, "C2"))
    assert kicad.sent.count("AddLibraryTableEntry") == 2      # sym + fp, once each
    assert kicad.loaded[types.LT_SYMBOL, types.LTS_PROJECT, "lcsc_imported"] == \
        ["SYM_C1", "SYM_C2"]
    print("test_supported_next_import_reloads_the_loaded_library: PASS")


def test_supported_loads_the_projects_other_symbol_libraries_again():
    def before(project):
        (project / "own.kicad_sym").write_text('(kicad_symbol_lib (symbol "MINE"))')
        (project / "sym-lib-table").write_text(
            '(sym_lib_table\n\t(lib (name "own") (type "KiCad") '
            '(uri "${KIPRJMOD}/own.kicad_sym") (options "") (descr ""))\n)\n')
    lm, kicad, project, _ = _setup(before=before)
    _assert_quiet(_import(lm))
    assert set(_rows(project, "sym")) == {"own", "lcsc_imported"}
    assert kicad.loaded[types.LT_SYMBOL, types.LTS_PROJECT, "own"] == ["MINE"]
    print("test_supported_loads_the_projects_other_symbol_libraries_again: PASS")


def test_supported_shared_library_needs_no_restart():
    lm, kicad, project, config_dir = _setup(shared=True)
    _assert_quiet(_import(lm))
    assert set(_rows(config_dir, "sym")) == {"lcsc_shared"}
    assert set(_rows(config_dir, "fp")) == {"lcsc_shared_footprints"}
    assert not (project / "sym-lib-table").exists()
    assert set(kicad.tables[types.LT_SYMBOL, types.LTS_GLOBAL]) == {"lcsc_shared"}
    print("test_supported_shared_library_needs_no_restart: PASS")


def test_supported_from_the_pcb_editor_only():
    """With the Schematic Editor closed nothing answers for symbols. They're
    registered all the same; only the hint about that editor stays."""
    lm, kicad, project, _ = _setup(editors=("fp",))
    result = _import(lm)
    assert result["restart_required"] is False and result["notifications"] == [], result
    assert result["symbol_ready"] is False and needs_reopen(result)
    assert "lcsc_imported" in kicad.tables[types.LT_SYMBOL, types.LTS_PROJECT]
    print("test_supported_from_the_pcb_editor_only: PASS")


# ─── not supported ────────────────────────────────────────────────────

def test_kicad10_keeps_the_file_route_and_the_notice():
    lm, _, project, _ = _setup(supported=KICAD_10)
    first = _import(lm, "C1")
    _assert_reopen_notice(first)
    assert needs_reopen(first)
    assert set(_rows(project, "sym")) == {"lcsc_imported"}
    assert set(_rows(project, "fp")) == {"lcsc_footprints"}
    second = _import(lm, "C2")
    assert second["restart_required"] is False and second["notifications"] == [], second
    assert needs_reopen(second)
    print("test_kicad10_keeps_the_file_route_and_the_notice: PASS")


def test_kicad10_shared_library_still_asks_for_a_restart():
    lm, _, _, config_dir = _setup(shared=True, supported=KICAD_10)
    first = _import(lm, "C1")
    assert first["restart_required"] is True
    assert any("Restart KiCad" in n for n in first["notifications"]), first
    assert set(_rows(config_dir, "sym")) == {"lcsc_shared"}
    assert _import(lm, "C2")["restart_required"] is False
    print("test_kicad10_shared_library_still_asks_for_a_restart: PASS")


def test_rc1_cannot_add_but_reloads_after_the_project_is_reopened():
    lm, kicad, _, _ = _setup(supported=KICAD_11_RC1)
    _assert_reopen_notice(_import(lm, "C1"))
    # Still not reopened: rc1 can say so, so the notice still applies.
    _assert_reopen_notice(_import(lm, "C2"))
    kicad.open_project()
    _assert_quiet(_import(lm, "C3"))
    _assert_quiet(_import(lm, "C4"))
    print("test_rc1_cannot_add_but_reloads_after_the_project_is_reopened: PASS")


def test_other_hosts_never_register_through_kicad():
    """The SWIG build inherits the defaults, so nothing changes for it."""
    for name in ("add_library", "library_registered", "reload_library"):
        assert getattr(SwigHost, name) is getattr(KiCadHost, name), name
    pcbnew = pytypes.SimpleNamespace(GetFootprintLibraries=lambda: [])
    lm, kicad, project, _ = _setup(host=SwigHost(pcbnew))
    result = _import(lm)
    _assert_reopen_notice(result)
    assert needs_reopen(result) and kicad.sent == []
    assert set(_rows(project, "fp")) == {"lcsc_footprints"}
    print("test_other_hosts_never_register_through_kicad: PASS")


# ─── failing ──────────────────────────────────────────────────────────

def test_failed_add_falls_back():
    for failure in (STATUS.LCS_ERROR, STATUS.LCS_READ_ONLY, ApiError("busy"),
                    KipyConnectionError("timed out")):
        lm, _, project, _ = _setup(failing={"AddLibraryTableEntry": failure})
        result = _import(lm)
        _assert_reopen_notice(result)
        assert needs_reopen(result)
        assert set(_rows(project, "sym")) == {"lcsc_imported"}, failure
        assert set(_rows(project, "fp")) == {"lcsc_footprints"}, failure
    print("test_failed_add_falls_back: PASS")


def test_timed_out_add_that_went_through_adds_no_second_row():
    lm, kicad, project, _ = _setup(
        failing={"AddLibraryTableEntry": KipyConnectionError("timed out")})
    kicad.after["AddLibraryTableEntry"] = True
    _assert_quiet(_import(lm))
    assert (project / "fp-lib-table").read_text().count("(lib ") == 1
    print("test_timed_out_add_that_went_through_adds_no_second_row: PASS")


def test_table_changed_behind_kicads_back_is_kept():
    """Someone edited fp-lib-table while the project was open. KiCad refuses
    to overwrite it; the row is added to the edited file instead."""
    lm, _, project, _ = _setup()
    (project / "fp-lib-table").write_text(
        '(fp_lib_table\n\t(lib (name "mine") (type "KiCad") (uri "/m.pretty") '
        '(options "") (descr ""))\n)\n')
    _assert_reopen_notice(_import(lm))
    assert set(_rows(project, "fp")) == {"mine", "lcsc_footprints"}
    print("test_table_changed_behind_kicads_back_is_kept: PASS")


def test_failed_reload_keeps_the_symbol_hint():
    lm, _, _, _ = _setup(failing={"ReloadLibrary": STATUS.LCS_ERROR})
    result = _import(lm)
    assert result["restart_required"] is False, result       # registered fine
    assert needs_reopen(result)
    print("test_failed_reload_keeps_the_symbol_hint: PASS")


def test_another_project_open_in_kicad_is_left_alone():
    """The dialog is its own process, so KiCad can switch projects under it.
    Project commands would then change the wrong project's tables."""
    lm, kicad, project, _ = _setup()
    other = project.parent / "other"
    other.mkdir()
    kicad.project_dir = other
    kicad.open_project()
    _assert_reopen_notice(_import(lm))
    assert kicad.sent == []
    assert list(other.iterdir()) == []
    assert set(_rows(project, "fp")) == {"lcsc_footprints"}
    print("test_another_project_open_in_kicad_is_left_alone: PASS")


def test_bom_part_carries_symbol_ready():
    from lcsc_manager.bom.bom_importer import BomImporter, BomImportOptions
    from lcsc_manager.bom.bom_parser import BomEntry

    class Api:
        def search_component(self, lcsc_id):
            return {"lcsc_id": lcsc_id, "easyeda_data": {"stub": True}}

    class Library:
        def import_component(self, component_info, **k):
            return {"symbol": "S", "footprint": None, "model_3d": None, "success": True,
                    "errors": [], "symbol_ready": component_info["lcsc_id"] == "C1"}

    summary = BomImporter(Api(), Library()).import_entries(
        [BomEntry("C1"), BomEntry("C2")], BomImportOptions())
    assert [p.symbol_needs_reopen for p in summary.results] == [False, True]
    print("test_bom_part_carries_symbol_ready: PASS")


if __name__ == "__main__":
    try:
        for name, fn in list(globals().items()):
            if name.startswith("test_") and callable(fn):
                fn()
    finally:
        cfgmod.reset_config_for_tests()
    print("\nAll IPC library-command tests passed.")
