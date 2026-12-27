"""
Library Manager - Manage KiCad project libraries

This module handles adding components to KiCad project libraries
and managing library configuration
"""
from typing import Dict, Any, Optional, List, Tuple
from pathlib import Path
import glob
import tempfile
import shutil
from .model_link import stage_link
from .transaction import library_lock, publish
from .validation import check_connections
from ..utils.logger import get_logger
from ..utils.config import get_config
from ..converters.symbol_converter import SymbolConverter
from ..converters.footprint_converter import FootprintConverter
from ..converters.model_3d_converter import Model3DConverter, valid_step
from .lib_table import (ensure_lib_entry, read_lib_uri, library_rows, LibTableError, ADDED,
                        PRESENT, UPDATED, CONFLICT, OWNER_TAG)
from . import symbol_lib
from ..utils.kicad_host import KiCadHost, get_host

logger = get_logger()


class LibraryManager:
    """Manage KiCad project libraries"""

    def __init__(self, project_path: Path,
                 kicad_config_dir: Optional[Path] = None,
                 host: Optional[KiCadHost] = None):
        """
        Initialize library manager

        Args:
            project_path: Path to KiCad project file
            kicad_config_dir: KiCad's user settings folder (holds the global
                library tables). Looked up from KiCad when omitted; tests
                pass a temporary folder.
            host: the KiCad this runs under (utils/kicad_host.py). Detected
                when omitted; tests pass a stand-in.
        """
        self.project_path = project_path
        self._kicad_config_dir = kicad_config_dir
        self.host = host if host is not None else get_host()
        # Set while updating library tables when KiCad's running session
        # won't see a library until the project is reopened / KiCad restarts.
        self._restart_pending = False
        self.config = get_config()
        self.logger = get_logger("library_manager")

        # Load any project-scope config overrides before computing paths
        self.config.load_project_overrides(project_path)

        # Get library paths
        self.lib_base_path = self.config.get_library_path(project_path)
        self.symbol_lib_path = self.config.get_symbol_lib_path(project_path)
        self.footprint_lib_path = self.config.get_footprint_lib_path(project_path)
        self.model_3d_path = self.config.get_3d_model_path(project_path)

        # Initialize converters. FootprintConverter needs the 3D-model URI
        # base so the generated .kicad_mod references stay in sync with
        # whatever library path the user configured.
        self.symbol_converter = SymbolConverter()
        self.footprint_converter = FootprintConverter(
            model_uri_base=self.config.get_library_uris()["model_3d_dir"]
        )
        self.model_3d_converter = Model3DConverter()

    def export_step(self, info, target, should_cancel=None):
        """Download one STEP to a chosen path without importing library files."""
        part = info["lcsc_id"]
        data = info["easyeda_data"]
        if (not part.startswith("C") or not part[1:].isdigit()
                or (data.get("lcsc") or {}).get("number", part) != part):
            raise ValueError("Unexpected LCSC part number")
        if target.suffix.lower() not in (".step", ".stp"):
            raise ValueError("Choose a .step or .stp file.")
        with tempfile.TemporaryDirectory() as folder:
            models = self.model_3d_converter.process_component_model(
                data, info, Path(folder), formats=("step",))
            if "step" not in models:
                raise ValueError(f"No STEP model available for {part}.")
            if should_cancel and should_cancel():
                return False
            publish([(models["step"], target)])
        return True

    def import_component(
        self,
        easyeda_data: Dict[str, Any],
        component_info: Dict[str, Any],
        import_symbol: bool = True,
        import_footprint: bool = True,
        import_3d: bool = True,
        *,
        missing_only=False,
        formats=("step", "wrl"),
        local_step=None,
        should_cancel=None,
    ) -> Dict[str, Any]:
        """
        Import component to project libraries

        Args:
            easyeda_data: Raw EasyEDA component data
            component_info: Component metadata
            import_symbol: Whether to import symbol
            import_footprint: Whether to import footprint
            import_3d: Whether to import 3D model
            missing_only: Recheck files under the library lock before saving.
            formats: Which model formats to request.
            local_step: Optional user-selected model for a missing STEP file.
            should_cancel: Checked immediately before publishing staged files.

        Returns:
            Dictionary with import results

        Raises:
            Exception: If import fails
        """
        self.logger.info(f"Importing component: {component_info.get('lcsc_id')}")

        if self.lib_base_path is None:
            # Only reachable with a shared location whose folder is unset or
            # uses a ${VAR} KiCad doesn't define (the Settings dialog refuses
            # to save that, but the variable can disappear later).
            raise RuntimeError(
                "The shared library folder isn't set, or uses a path variable "
                "KiCad doesn't define. Fix it under ⚙ Settings.")

        info = dict(component_info)
        part = info.get("lcsc_id", "")
        if not part or "/" in part or "\\" in part or ":" in part:
            raise ValueError("Invalid component identifier")
        source_id = (easyeda_data.get("lcsc") or {}).get("number")
        if source_id and source_id != part:
            raise ValueError(f"Expected {part}, received EasyEDA data for {source_id}")
        result = dict(symbol=None, footprint=None, model_3d=None, success=False,
                      errors=[], warnings=[], notifications=[], restart_required=False,
                      symbol_ready=False)
        phase = "3D model"
        try:
            with tempfile.TemporaryDirectory() as folder:
                stage = Path(folder)
                models = {}

                def available(ext):
                    return (self.model_3d_path / f"{part}.{ext}").is_file()

                requested = tuple(ext for ext in formats if ext in ("step", "wrl")
                                  and not (missing_only and available(ext)))
                if local_step is not None:
                    if not missing_only or import_symbol or import_footprint or not import_3d:
                        raise ValueError("Local STEP import only fills missing models.")
                    if available("step"):
                        raise ValueError("This part already has a STEP file.")
                    content = Path(local_step).read_bytes()
                    if not valid_step(content) or b"DATA;" not in content:
                        raise ValueError("Invalid or incomplete STEP file.")
                    models["step"] = stage / f"{part}.step"
                    models["step"].write_bytes(content)
                elif import_3d and requested:
                    try:
                        models = self.model_3d_converter.process_component_model(
                            easyeda_data, info, stage, formats=requested)
                    except OSError as exc:
                        if not missing_only or not (import_symbol or import_footprint):
                            raise
                        result["warnings"].append(f"3D model unavailable: {exc}")
                    if not models:
                        if not (import_symbol or import_footprint):
                            raise ValueError("This part has no 3D model.")
                        if not result["warnings"]:
                            result["warnings"].append("No 3D model supplied. Existing files kept.")
                    elif len(models) < len(requested):
                        result["warnings"].append(
                            f"Only {next(iter(models)).upper()} was downloaded.")
                # Recheck under the lock in case a second process finished first.
                phase = "Library"
                with symbol_lib.LOCK, library_lock(self.lib_base_path):
                    if missing_only:
                        if import_symbol:
                            import_symbol = not any(
                                sym.lcsc_id == part for sym in symbol_lib.list_symbols(self.symbol_lib_path))
                        if import_footprint:
                            fp_name = self.footprint_converter._get_footprint_name(info)
                            import_footprint = not (self.footprint_lib_path /
                                                    (fp_name + ".kicad_mod")).exists()
                        models = {ext: src for ext, src in models.items() if not available(ext)}
                    if import_symbol or import_footprint:
                        info["footprint_lib_nickname"] = self._get_footprint_lib_nickname()
                        self._check_registration(info["footprint_lib_nickname"], import_symbol)
                    files = [(path, self.model_3d_path / path.name)
                             for path in models.values()]
                    symbol = footprint = None
                    extension = next((ext for ext in ("wrl", "step") if ext in models), None)
                    if not extension:
                        extension = next((ext for ext in ("wrl", "step") if available(ext)), None)
                    linked = False
                    if import_footprint:
                        phase = "Footprint"
                        footprint = self.footprint_converter._get_footprint_name(info)
                        content = self.footprint_converter.convert(easyeda_data, info, extension)
                        fp = stage / f"{footprint}.kicad_mod"
                        fp.write_text(content, encoding="utf-8")
                        files.append((fp, self.footprint_lib_path / fp.name))
                    elif import_3d and extension:
                        phase = "Model link"
                        linked = stage_link(self, info, easyeda_data, extension, stage,
                                            files, result["warnings"], local_step is not None)
                    if import_symbol:
                        phase = "Symbol"
                        sym = stage / "library.kicad_sym"
                        if self.symbol_lib_path.exists():
                            shutil.copyfile(self.symbol_lib_path, sym)
                        symbol, converted = self._stage_symbol(easyeda_data, info, sym)
                        files.append((sym, self.symbol_lib_path))
                        if import_footprint:
                            phase = "Pin/pad comparison"
                            result["validation"], notes = check_connections(converted, content)
                            result["warnings"].extend(notes)
                    phase = ("Footprint" if import_footprint and not import_symbol
                             else "Library")
                    if should_cancel and should_cancel():
                        result["cancelled"] = True
                        return result
                    if missing_only and not files:
                        if import_3d and requested and not any(available(ext) for ext in requested):
                            result["errors"].extend(result["warnings"] or ["No model available."])
                            return result
                        result["skipped"] = True
                        return result
                    publish(files)
                    result["linked"] = linked
                    if linked:
                        result["notifications"].append(
                            "Model linked in the library. Update placed footprints in KiCad to see it.")
                    result.update(symbol=symbol, footprint=footprint, success=True,
                                  model_3d={k: self.model_3d_path / v.name
                                            for k, v in models.items()} or None)
                    if import_symbol or import_footprint or not import_3d:
                        result["notifications"].extend(self._update_library_tables())
                        result["restart_required"] = self._restart_pending
                        result["symbol_ready"] = self._reload_in_kicad(symbol, footprint)
        except Exception as exc:
            self.logger.error(f"{phase} import failed: {exc}", exc_info=True)
            if result["success"]:
                result["warnings"].append(f"Files saved. Check library registration: {exc}")
            else:
                result["errors"].append(f"{phase} import failed: {exc}")
        return result

    def _import_symbol(self, easyeda_data, component_info):
        with symbol_lib.LOCK, library_lock(self.lib_base_path):
            return self._stage_symbol(easyeda_data, component_info, self.symbol_lib_path)[0]

    def _stage_symbol(self, data, info, path):
        try:
            name = symbol_lib.choose_symbol_name(
                path, self.symbol_converter._get_symbol_name(info), info.get("lcsc_id", ""))
        except symbol_lib.SymbolLibraryError as exc:
            raise IOError(symbol_lib.untouched_message(exc).replace(str(path), str(self.symbol_lib_path))) from exc
        text = self.symbol_converter.convert(data, info, symbol_name=name,
                                             allow_placeholder=False)
        self.symbol_converter.save_to_library(text, path, append=True)
        return name, text

    def imported_symbol_ids(self) -> set:
        """LCSC numbers of the parts that have a symbol in the library."""
        if self.lib_base_path is None:
            return set()
        try:
            return {s.lcsc_id for s in symbol_lib.list_symbols(self.symbol_lib_path)
                    if s.lcsc_id}
        except (symbol_lib.SymbolLibraryError, OSError) as e:
            self.logger.warning(f"Could not read the symbol library: {e}")
            return set()

    def find_existing(self, lcsc_id: str,
                      symbol_ids: Optional[set] = None) -> Dict[str, bool]:
        """
        What the libraries already hold for an LCSC part. Importing it again
        replaces these, including any edits made since.

        Args:
            lcsc_id: LCSC part number
            symbol_ids: imported_symbol_ids(), when checking many parts, so
                the symbol library is read once

        Returns:
            {"symbol": bool, "footprint": bool, "model_3d": bool}
        """
        found = {"symbol": False, "footprint": False, "model_3d": False}
        if not lcsc_id or self.lib_base_path is None:
            return found
        try:
            if symbol_ids is None:
                symbol_ids = self.imported_symbol_ids()
            found["symbol"] = lcsc_id in symbol_ids
            # Footprints are files named <LCSC id>_<package>.kicad_mod.
            found["footprint"] = any(self.footprint_lib_path.glob(
                f"{glob.escape(lcsc_id)}_*.kicad_mod"))
            found["model_3d"] = any(
                (self.model_3d_path / f"{lcsc_id}{ext}").exists()
                for ext in (".wrl", ".step"))
        except OSError as e:
            self.logger.warning(f"Could not check for existing files: {e}")
        return found

    def _check_registration(self, footprint_name, with_symbol):
        """Do not save symbols pointing at a different library with the same name."""
        shared = self.config.is_shared_library()
        project = self.project_path.parent
        directory = self.kicad_config_dir() if shared else project
        uris = self.config.get_library_uris()
        rows = [("fp", footprint_name, uris["footprint_lib"])]
        if with_symbol:
            rows.append(("sym", self.config.get_library_nicknames()["symbol"],
                         uris["symbol_lib"]))
        for kind, name, uri in rows:
            filename = f"{kind}-lib-table"
            if shared:
                shadow = read_lib_uri(project / filename, name)
                if shadow and not self._same_project_location(shadow, uri):
                    raise LibTableError(f"Project library {name} hides the shared library. "
                                        "Choose another nickname in Settings.")
            if directory is None:
                continue
            table = directory / filename
            outcome = ensure_lib_entry(table, kind, name, uri, "", dry_run=True)
            if outcome == CONFLICT and not self._same_project_location(
                    read_lib_uri(table, name), uri):
                raise LibTableError(f"{name} already points elsewhere in {table}. "
                                    "Choose another nickname in Settings.")

    def _update_library_tables(self) -> List[str]:
        """
        Update KiCad library tables to include imported libraries

        This ensures KiCad can find the imported components.
        Uses pcbnew API for footprint library (in-memory update),
        and file-based approach for symbol library.

        Returns:
            List of user notification messages (e.g., reload instructions)
        """
        self.logger.info("Updating library tables")
        self._restart_pending = False
        if self.config.is_shared_library():
            return self._register_shared_libraries()

        notifications = []

        try:
            # Update symbol library table (file-based, eeschema manages this)
            sym_notif = self._update_symbol_lib_table()
            if sym_notif:
                notifications.append(sym_notif)

            # Update footprint library table (try pcbnew API first)
            fp_notif = self._update_footprint_lib_table()
            if fp_notif:
                notifications.append(fp_notif)

        except Exception as e:
            self.logger.error(f"Failed to update library tables: {e}")
            notifications.append(
                "Failed to update library tables. "
                "Please add libraries manually via Preferences > Manage Libraries."
            )

        return notifications

    def kicad_config_dir(self) -> Optional[Path]:
        """KiCad's user settings folder, where the global library tables live."""
        if self._kicad_config_dir is not None:
            return self._kicad_config_dir
        return self.host.user_settings_dir()

    def _register_shared_libraries(self) -> List[str]:
        """Register the shared library in KiCad's global library tables, so
        every project can use it (issue #20).

        KiCad reads the global tables at startup, so a newly registered
        library shows up after a restart, unless KiCad could add it to the
        running session itself (KiCad 11). Registration runs on every import
        and is idempotent: if KiCad later rewrites its global table from
        memory without our row, the next import puts it back.
        """
        nicknames = self.config.get_library_nicknames()
        uris = self.config.get_library_uris()
        config_dir = self.kicad_config_dir()
        if config_dir is None:
            return [
                "Couldn't locate KiCad's global library tables. Add the shared "
                "library under Preferences → Manage Symbol/Footprint Libraries "
                f"(Global tab): {nicknames['symbol']} → {uris['symbol_lib']}, "
                f"{nicknames['footprint']} → {uris['footprint_lib']}."
            ]

        notifications = []
        changed = False
        for kind, table, nickname, uri, descr, editor in (
            ("sym", "sym-lib-table", nicknames["symbol"], uris["symbol_lib"],
             "shared symbols", "Symbol"),
            ("fp", "fp-lib-table", nicknames["footprint"], uris["footprint_lib"],
             "shared footprints", "Footprint"),
        ):
            try:
                outcome = self._ensure_row(config_dir / table, kind, nickname,
                                           uri, descr, shared=True)
            except (LibTableError, OSError) as e:
                self.logger.error(f"Could not update global {table}: {e}")
                notifications.append(
                    f"Couldn't update KiCad's global {table} ({e}). Add it under "
                    f"Preferences → Manage {editor} Libraries (Global tab): "
                    f"{nickname} → {uri}.")
                continue
            self.logger.info(f"Global {table}: {nickname} {outcome}")
            if outcome in (ADDED, UPDATED):
                if not self.host.library_registered(
                        kind, nickname, uri, self.project_path.parent, shared=True):
                    changed = True
            elif outcome == CONFLICT:
                notifications.append(
                    f"KiCad's global {editor.lower()} library table already has "
                    f'a library named "{nickname}" that LCSC Manager didn\'t '
                    "create, so it was left alone. Rename that library, or add "
                    f"the shared one yourself: {uri}.")

        if changed:
            self._restart_pending = True
            notifications.append(
                "The shared LCSC library is now registered in KiCad's global "
                "library tables. Restart KiCad for it to appear in every project.")
        return notifications

    def _update_symbol_lib_table(self) -> Optional[str]:
        """
        Register the project's symbol library.

        Except on KiCad 11, the symbol library table of a running session
        can't be updated from here, so the row is written to disk; the dialogs
        tell the user to reopen the schematic editor.

        Returns:
            Notification message if user action is needed, None otherwise
        """
        notice, _ = self._ensure_project_table(
            "sym", "sym-lib-table", self.config.get("symbol_lib_nickname"),
            self.config.get_kiprjmod_uris()["symbol_lib"],
            "imported components", "Symbol")
        return notice

    def _ensure_row(self, table_path: Path, kind: str, nickname: str, uri: str,
                    descr: str, shared: bool) -> str:
        """ensure_lib_entry(), but a missing row is first offered to the
        running KiCad (11 and later), which puts it in its session as well as
        in the file. If KiCad can't, the row is written to the file here."""
        missing = ensure_lib_entry(table_path, kind, nickname, uri, descr,
                                   dry_run=True) == ADDED
        if missing:
            self.host.add_library(kind, nickname, uri, f"{OWNER_TAG} {descr}",
                                  self.project_path.parent, shared=shared)
        # Go by the file rather than KiCad's answer: a request that timed out
        # here may still have been carried out.
        outcome = ensure_lib_entry(table_path, kind, nickname, uri, descr,
                                   backup=shared)
        return ADDED if missing and outcome == PRESENT else outcome

    def _reload_in_kicad(self, symbol: Optional[str], footprint: Optional[str]) -> bool:
        """Have the running KiCad (11 and later) reread the libraries just
        written to.

        Returns:
            Whether KiCad already offers the imported symbol, so the
            schematic editor doesn't have to be reopened for it.
        """
        shared = self.config.is_shared_library()
        project_dir = self.project_path.parent
        if footprint:
            self.host.reload_library("fp", self._get_footprint_lib_nickname(),
                                     project_dir, shared=shared)
        if not symbol:
            return False
        names = self.host.reload_library(
            "sym", self.config.get_library_nicknames()["symbol"], project_dir,
            shared=shared)
        ready = names is not None and symbol in names
        self.logger.info(f"Symbol {symbol}: available in the running KiCad={ready}")
        return ready

    def _ensure_project_table(self, kind: str, table_name: str, nickname: str,
                              uri: str, descr: str,
                              editor: str) -> Tuple[Optional[str], bool]:
        """
        Make sure the project's library table maps `nickname` to `uri`,
        through the same row-aware, atomic editor as the global tables
        (lib_table.py).

        Returns:
            (notification message if user action is needed, else None;
             whether the row was added just now)
        """
        table_path = self.project_path.parent / table_name
        manual = (f"Add it under Preferences → Manage {editor} Libraries "
                  f"(Project Specific Libraries tab): {nickname} → {uri}.")
        try:
            outcome = self._ensure_row(table_path, kind, nickname, uri, descr,
                                       shared=False)
        except (LibTableError, OSError) as e:
            self.logger.error(f"Failed to update {table_name}: {e}")
            return (f"Couldn't update the project's {table_name} ({e}). "
                    + manual), False
        self.logger.info(f"Project {table_name}: {nickname} {outcome}")
        if outcome == CONFLICT:
            # A row with this nickname that LCSC Manager's current versions
            # didn't write: one from an older version, or the user's own.
            other = read_lib_uri(table_path, nickname)
            if self._same_project_location(other, uri):
                return None, False
            return (f"The project's {table_name} already has a library named "
                    f'"{nickname}", pointing to {other}, so it was left alone '
                    f"and KiCad won't find the parts imported to {uri}. "
                    "Rename or remove that library, then import again."), False
        return None, outcome == ADDED

    def _same_project_location(self, uri_a: Optional[str], uri_b: str) -> bool:
        """Whether two library URIs name the same place in this project."""
        if not uri_a:
            return False
        project_dir = self.project_path.parent.resolve()

        def resolved(uri: str):
            try:
                path = Path(uri.replace("${KIPRJMOD}", str(project_dir)))
                return (project_dir / path).resolve()
            except OSError:
                return uri
        return resolved(uri_a) == resolved(uri_b)

    def _update_footprint_lib_table(self) -> Optional[str]:
        """
        Register the project's footprint library: in the live session where
        KiCad allows it, otherwise in fp-lib-table on disk.

        Returns:
            Notification message if user action is needed, None otherwise
        """
        lib_name = self._get_footprint_lib_nickname()
        lib_uri = self.config.get_kiprjmod_uris()["footprint_lib"]
        table_path = self.project_path.parent / "fp-lib-table"

        # KiCad 9's pcbnew can add the row to the live session, so the
        # footprints can be placed straight away.
        if self.host.can_register_footprint_library_in_memory():
            try:
                added = self.host.register_footprint_library_in_memory(
                    lib_name, lib_uri, table_path)
                self.logger.info("Footprint library registered in memory"
                                 if added else
                                 "Footprint library already registered in memory")
                return None
            except Exception as e:
                self.logger.warning(f"In-memory registration failed, falling back to file: {e}")

        # Through KiCad 11's library commands where it has them, otherwise
        # file-based: the only route on KiCad 10.
        notice, added = self._update_footprint_lib_table_file(lib_name, lib_uri)
        # Only worth saying when there are footprints to place: KiCad 10
        # leaves a library whose folder doesn't exist out of its list even
        # after the project is reopened (e.g. a symbol-only import).
        if (notice is None and self.footprint_lib_path.exists()
                and self._reload_needed(lib_name, added)):
            # Written to disk, but the session read the project's tables when
            # the project opened and can't be made to reread them, so the
            # footprints can't be placed yet. Verified on KiCad 10.0.6:
            # invisible until the project is reopened, then listed.
            self._restart_pending = True
            return ("This KiCad session hasn't loaded the LCSC footprint "
                    "library yet. Reopen this project (or restart KiCad) to "
                    "place the imported footprints.")
        return notice

    def _reload_needed(self, nickname: str, just_added: bool) -> bool:
        """Whether the running KiCad session still has to load a footprint
        library registered on disk.

        pcbnew can say what it has loaded, and so can KiCad 11 over IPC. Where
        that can't be asked, a row added just now counts as not loaded: it
        wasn't in the table when the project opened. With no KiCad session
        there's nothing to reload.
        """
        loaded = self.host.footprint_library_loaded(nickname)
        if loaded is None:
            project_dir = self.project_path.parent
            uri = read_lib_uri(project_dir / "fp-lib-table", nickname)
            loaded = self.host.library_registered("fp", nickname, uri, project_dir)
        if loaded is None:
            needed = self.host.session_running and just_added
        else:
            needed = not loaded
        self.logger.info(f"Footprint library {nickname} ({self.host.name} host): "
                         f"loaded={loaded}, just added={just_added}, "
                         f"reload notice={needed}")
        return needed

    def _update_footprint_lib_table_file(self, lib_name: str,
                                         lib_uri: str) -> Tuple[Optional[str], bool]:
        """
        Update fp-lib-table file directly.

        Returns:
            (notification message if user action is needed, else None;
             whether the row was added just now)
        """
        return self._ensure_project_table(
            "fp", "fp-lib-table", lib_name, lib_uri, "imported footprints",
            "Footprint")

    def get_library_info(self) -> Dict[str, Any]:
        """
        Get information about project libraries

        Returns:
            Dictionary with library paths and status
        """
        return {
            "base_path": str(self.lib_base_path),
            "symbol_lib": str(self.symbol_lib_path),
            "footprint_lib": str(self.footprint_lib_path),
            "model_3d_path": str(self.model_3d_path),
            "symbol_lib_exists": self.symbol_lib_path.exists(),
            "footprint_lib_exists": self.footprint_lib_path.exists(),
            "model_3d_path_exists": self.model_3d_path.exists(),
        }

    def _get_footprint_lib_nickname(self) -> str:
        """
        Get footprint library nickname from project's fp-lib-table

        Searches the fp-lib-table for a library entry that points to the
        LCSC footprint library path and returns its nickname.

        Returns:
            Library nickname (e.g., "lcsc_footprints")
            Falls back to config default if not found
        """
        # The shared library is registered under its own nickname in the
        # global table; the project's fp-lib-table has nothing to say.
        if self.config.is_shared_library():
            return self.config.get_library_nicknames()["footprint"]

        default = self.config.get("footprint_lib_nickname")
        wanted = self.config.get_kiprjmod_uris()["footprint_lib"]
        rows = library_rows(self.project_path.parent / "fp-lib-table")
        matches = [name for name, uri in rows if self._same_project_location(uri, wanted)]
        return default if default in matches or not matches else matches[0]
