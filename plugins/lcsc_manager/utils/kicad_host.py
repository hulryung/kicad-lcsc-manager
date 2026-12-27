"""
The KiCad the plugin is running under, behind one interface.

LCSC Manager can run in three places:

    SwigHost  inside pcbnew as a SWIG action plugin (KiCad 9/10)
    IpcHost   an IPC API plugin: a separate process KiCad launches (#19)
    NullHost  no KiCad session at all (tests, scripts, a plain Python)

Everything that used to call pcbnew directly asks the host instead: where
KiCad keeps its settings, expanding ${VARS}, whether a footprint library is
loaded, registering one in memory. A successful `import pcbnew` doesn't tell
you which of these you're in. An IPC plugin's venv sees KiCad's
site-packages, and KiCad's bundled Python imports pcbnew standalone too —
both without a KiCad session behind it.

Kept free of wx; pcbnew and kipy are imported lazily, only by the host that
needs them.
"""
import json
import os
import re
import sys
from pathlib import Path
from typing import Dict, Mapping, Optional, Set

from .logger import get_logger
from .runtime import in_ipc_plugin_process

logger = get_logger()

_VAR = re.compile(r"\$\{([^}]+)\}")


def default_user_settings_dir(major: int, minor: int,
                              env: Optional[Mapping[str, str]] = None,
                              platform: Optional[str] = None,
                              home: Optional[Path] = None) -> Path:
    """KiCad's user settings folder (it holds the global library tables and
    kicad_common.json), computed as PATHS::CalculateUserSettingsPath does:
    $KICAD_CONFIG_HOME if set, otherwise the platform's user config folder
    plus "kicad"; then "<major>.<minor>"."""
    env = os.environ if env is None else env
    platform = sys.platform if platform is None else platform
    home = Path.home() if home is None else Path(home)

    override = env.get("KICAD_CONFIG_HOME")
    if override:
        base = Path(override)
    else:
        if platform == "darwin":
            config = home / "Library" / "Preferences"
        elif platform.startswith("win"):
            config = Path(env.get("APPDATA") or home / "AppData" / "Roaming")
        else:
            config = Path(env.get("XDG_CONFIG_HOME") or home / ".config")
        base = config / "kicad"
    return base / f"{major}.{minor}"


def substitute_vars(text: str, variables: Mapping[str, str]) -> str:
    """Replace ${NAME} with variables[NAME]. Unknown names are left as
    ${NAME}, so callers can tell the variable is undefined."""
    return _VAR.sub(lambda m: variables.get(m.group(1), m.group(0)), text)


class KiCadHost:
    """No KiCad session: tests, scripts, a plain Python. Also the base with
    safe defaults for the others."""

    name = "none"
    # A KiCad session is running that may not have loaded what we just wrote.
    session_running = False

    def project_file(self) -> Optional[Path]:
        """The open board or project file, if there is one."""
        return None

    def user_settings_dir(self) -> Optional[Path]:
        """KiCad's user settings folder, if known."""
        return None

    def expand_path_vars(self, text: str) -> str:
        """Expand ${VAR} and ~ in a folder path. Undefined variables stay as
        ${NAME}."""
        return os.path.expanduser(os.path.expandvars(text.strip()))

    def footprint_library_loaded(self, nickname: str) -> Optional[bool]:
        """Whether the running session has loaded a footprint library, or
        None when that can't be told."""
        return None

    # The live library tables, through KiCad 11's library commands. `kind` is
    # "sym" or "fp"; the table is KiCad's global one when `shared`, otherwise
    # that of the project in `project_dir`. Hosts without the commands keep
    # these defaults, and libraries are registered on disk as before.

    def add_library(self, kind: str, nickname: str, uri: str, descr: str,
                    project_dir: Path, shared: bool = False) -> bool:
        """Have KiCad add a row to a library table: in the running session
        and in the table's file. False if it didn't, for whatever reason."""
        return False

    def library_registered(self, kind: str, nickname: str, uri: str,
                           project_dir: Path, shared: bool = False) -> Optional[bool]:
        """Whether the running session's table maps nickname to uri, or None
        when that can't be told."""
        return None

    def reload_library(self, kind: str, nickname: str, project_dir: Path,
                       shared: bool = False) -> Optional[Set[str]]:
        """Have KiCad reread a library from disk. Returns the names of the
        items it now offers, or None when that can't be done."""
        return None

    def can_register_footprint_library_in_memory(self) -> bool:
        return False

    def register_footprint_library_in_memory(self, nickname: str, uri: str,
                                             table_path: Path) -> bool:
        """Add a project footprint library to the live session and save the
        table. True if added, False if it was already there."""
        raise NotImplementedError(f"{self.name} host can't register libraries in memory")


class NullHost(KiCadHost):
    """No KiCad session."""


class SwigHost(KiCadHost):
    """Inside pcbnew, as a SWIG action plugin (KiCad 9/10)."""

    name = "swig"
    session_running = True

    def __init__(self, pcbnew_module):
        self._pcbnew = pcbnew_module

    def project_file(self) -> Optional[Path]:
        board = self._pcbnew.GetBoard()
        filename = board.GetFileName() if board else ""
        return Path(filename) if filename else None

    def user_settings_dir(self) -> Optional[Path]:
        try:
            return Path(self._pcbnew.SETTINGS_MANAGER.GetUserSettingsPath())
        except Exception as e:
            logger.warning(f"Could not get KiCad settings path: {e}")
            return None

    def expand_path_vars(self, text: str) -> str:
        # Knows the variables from Preferences → Configure Paths as well as
        # the OS environment; neither this nor expandvars expands "~".
        try:
            text = self._pcbnew.ExpandEnvVarSubstitutions(text.strip(), None)
        except Exception:
            text = os.path.expandvars(text.strip())
        return os.path.expanduser(text)

    def footprint_library_loaded(self, nickname: str) -> Optional[bool]:
        if not hasattr(self._pcbnew, "GetFootprintLibraries"):
            return None
        try:
            names = [str(name) for name in self._pcbnew.GetFootprintLibraries()]
        except Exception as e:
            logger.debug(f"GetFootprintLibraries failed: {e}")
            return None
        return nickname in names

    def can_register_footprint_library_in_memory(self) -> bool:
        # KiCad 9 and earlier. KiCad 10 no longer wraps FP_LIB_TABLE or
        # PROJECT for Python, so there the table can only be written to disk.
        return hasattr(self._pcbnew, "FP_LIB_TABLE_ROW")

    def register_footprint_library_in_memory(self, nickname: str, uri: str,
                                             table_path: Path) -> bool:
        board = self._pcbnew.GetBoard()
        if not board:
            raise RuntimeError("No board loaded")
        table = board.GetProject().PcbFootprintLibs()
        if table.HasLibrary(nickname):
            return False
        row = self._pcbnew.FP_LIB_TABLE_ROW(nickname, uri, "KiCad", "")
        row.SetDescr("LCSC imported footprints")
        table.InsertRow(row)
        table.Save(str(table_path))    # persist across sessions
        return True


class IpcHost(KiCadHost):
    """An IPC API plugin process; KiCad is reached over its API socket.

    KiCad 10's IPC API has no command to list, add or reload library-table
    rows; KiCad 11's does (library_commands.proto). Not every KiCad 11 has all
    of them: 11.0.0-rc1 lists and reloads libraries, but can't add a row. So
    each command is simply tried, and one that isn't there or fails leaves the
    library to be registered on disk, with the notice to reopen the project.
    """

    name = "ipc"
    session_running = True

    def __init__(self, kicad=None, env: Optional[Mapping[str, str]] = None):
        self._kicad = kicad             # kipy.KiCad; created on first use
        self._env = os.environ if env is None else env
        self._version = None
        self._path_vars: Optional[Dict[str, str]] = None

    def _client(self):
        if self._kicad is None:
            from kipy import KiCad       # installed in the plugin's venv only
            self._kicad = KiCad()
        return self._kicad

    def _open_document(self):
        from kipy.errors import ApiError
        from kipy.proto.common.types import DocumentType
        kicad = self._client()
        for kind in (DocumentType.DOCTYPE_PCB, DocumentType.DOCTYPE_SCHEMATIC):
            try:
                documents = kicad.get_open_documents(kind)
            except ApiError as e:
                # KiCad answers "unhandled" when that editor isn't open.
                # Connection errors are left to the caller.
                logger.debug(f"get_open_documents({kind}) failed: {e}")
                continue
            if documents:
                return documents[0]
        return None

    def project_file(self) -> Optional[Path]:
        """The open board, or the project file when only the Schematic Editor
        is open. Raises if KiCad can't be reached."""
        document = self._open_document()
        if document is None or not document.project.path:
            return None                 # nothing open, or never saved
        project_dir = Path(document.project.path)
        if document.board_filename:
            return project_dir / document.board_filename
        return project_dir / f"{document.project.name}.kicad_pro"

    def kicad_version(self):
        """(major, minor) of the KiCad we're connected to, or None."""
        if self._version is None:
            try:
                version = self._client().get_version()
                self._version = (int(version.major), int(version.minor))
            except Exception as e:
                logger.warning(f"Could not get the KiCad version over IPC: {e}")
        return self._version

    def _send_library_command(self, name: str, reply: str, project_dir: Path,
                              shared: bool, fill):
        """Send one of KiCad 11's library commands. `fill(command, types)`
        sets its fields. Returns the reply, or None if it couldn't be done.

        Project-scope commands act on whichever project KiCad has open now.
        This process outlives a switch to another project, so they're only
        sent while ours is still the open one.
        """
        try:
            # kicad-python 0.9 has the messages but no methods for them yet,
            # hence its client's send(). requirements.txt caps the version.
            from kipy.proto.common.commands import library_commands_pb2 as commands
            from kipy.proto.common.types import library_types_pb2 as types

            if not shared:
                current = self.project_file()
                if current is None or current.parent != Path(project_dir):
                    logger.info(f"{name} skipped: {project_dir} isn't the open project")
                    return None
            command = getattr(commands, name)()
            fill(command, types)
            response = self._client()._client.send(
                command, getattr(commands, reply, None) or getattr(types, reply))
        except Exception as e:
            # Unhandled (KiCad 10, 11.0.0-rc1), busy, timed out, connection
            # lost: the caller falls back whatever the reason.
            logger.info(f"KiCad's {name} isn't available: {e}")
            return None
        if reply == "LibraryCommandStatus" and response.code != types.LibraryCommandStatus.LCS_OK:
            logger.warning(f"KiCad's {name} failed (code {response.code}): "
                           f"{response.error_message}")
            return None
        return response

    @staticmethod
    def _library_type(types, kind: str):
        return {"sym": types.LT_SYMBOL, "fp": types.LT_FOOTPRINT}[kind]

    @staticmethod
    def _table_scope(types, shared: bool):
        return types.LTS_GLOBAL if shared else types.LTS_PROJECT

    def _library_rows(self, kind: str, project_dir: Path, shared: bool):
        """The enabled rows of the session's table (LibraryTableEntry), or
        None. GetLibraryTable would do too, but 11.0.0-rc1 lacks it."""
        def fill(command, types):
            command.types.append(self._library_type(types, kind))
            command.scope = self._table_scope(types, shared)

        response = self._send_library_command(
            "GetLibraryStatuses", "LibraryStatusResponse", project_dir, shared, fill)
        return None if response is None else [lib.entry for lib in response.libraries]

    def _library_items(self, kind: str, nicknames, project_dir: Path, shared: bool):
        """Load these libraries and list what's in them, or None."""
        def fill(command, types):
            command.type = self._library_type(types, kind)
            command.nickname.extend(nicknames)

        response = self._send_library_command(
            "GetLibraryItems", "LibraryItemsResponse", project_dir, shared, fill)
        return None if response is None else response.items

    def add_library(self, kind: str, nickname: str, uri: str, descr: str,
                    project_dir: Path, shared: bool = False) -> bool:
        def fill(command, types):
            command.scope = self._table_scope(types, shared)
            command.entry.nickname = nickname
            command.entry.uri = uri
            command.entry.type = self._library_type(types, kind)
            command.entry.description = descr

        if self._send_library_command("AddLibraryTableEntry", "LibraryCommandStatus",
                                      project_dir, shared, fill) is None:
            return False
        if kind == "sym" and not shared:
            # Adding a row makes KiCad unload the project's other symbol
            # libraries too, and its symbol chooser only waits for unloaded
            # ones. Listing their items loads them again.
            rows = self._library_rows(kind, project_dir, shared)
            if rows:
                self._library_items(kind, [row.nickname for row in rows],
                                    project_dir, shared)
        return True

    def library_registered(self, kind: str, nickname: str, uri: str,
                           project_dir: Path, shared: bool = False) -> Optional[bool]:
        rows = self._library_rows(kind, project_dir, shared)
        if rows is None:
            return None
        return any(row.nickname == nickname and row.uri == uri for row in rows)

    def reload_library(self, kind: str, nickname: str, project_dir: Path,
                       shared: bool = False) -> Optional[Set[str]]:
        def fill(command, types):
            command.type = self._library_type(types, kind)
            command.scope = self._table_scope(types, shared)
            command.nickname.append(nickname)

        if self._send_library_command("ReloadLibrary", "LibraryCommandStatus",
                                      project_dir, shared, fill) is None:
            return None
        # The reload only covers a library that was loaded before. Listing
        # its items loads it either way, and shows what KiCad really has.
        items = self._library_items(kind, [nickname], project_dir, shared)
        return None if items is None else {item.entry_name for item in items}

    def user_settings_dir(self) -> Optional[Path]:
        # KiCad 11 adds an IPC GetPaths command (PATH_USER_SETTINGS), but
        # kicad-python doesn't expose it yet. Computing it the way KiCad does
        # works on every version, and KiCad passes its own environment
        # (including any KICAD_CONFIG_HOME) to the plugin process.
        version = self.kicad_version()
        return default_user_settings_dir(*version, env=self._env) if version else None

    def _kicad_path_variables(self) -> Dict[str, str]:
        """User path variables from Preferences → Configure Paths, which
        KiCad stores in kicad_common.json. Read once."""
        if self._path_vars is None:
            self._path_vars = {}
            settings = self.user_settings_dir()
            if settings is not None:
                try:
                    data = json.loads((settings / "kicad_common.json").read_text(encoding="utf-8"))
                    self._path_vars = dict((data.get("environment") or {}).get("vars") or {})
                except (OSError, ValueError) as e:
                    logger.debug(f"No KiCad path variables read: {e}")
        return self._path_vars

    def expand_path_vars(self, text: str) -> str:
        # ExpandTextVariables(expand_env_vars=True) only exists from 10.0.7,
        # needs an open document the API accepts, and kicad-python doesn't
        # expose the flag; KiCad's own variables plus the environment cover
        # what a shared folder path uses.
        variables = dict(self._env)
        variables.update(self._kicad_path_variables())
        return os.path.expanduser(substitute_vars(text.strip(), variables))


_host: Optional[KiCadHost] = None


def detect_host() -> KiCadHost:
    """Work out which KiCad this code is running under."""
    if in_ipc_plugin_process():
        return IpcHost()
    try:
        import pcbnew  # noqa: WPS433 — only available with KiCad's Python
    except ImportError:
        return NullHost()
    try:
        board = pcbnew.GetBoard()      # None outside a running pcbnew
    except Exception:
        board = None
    return SwigHost(pcbnew) if board is not None else NullHost()


def get_host() -> KiCadHost:
    """The host for this process. A "no session" answer isn't remembered,
    since pcbnew may not have a board yet the first time this is asked."""
    global _host
    if _host is not None:
        return _host
    host = detect_host()
    if host.session_running:
        _host = host
    return host


def set_host(host: Optional[KiCadHost]) -> None:
    """Use this host from now on (None re-enables detection). For an entry
    point that knows where it runs — the IPC entry point — and for tests."""
    global _host
    _host = host
