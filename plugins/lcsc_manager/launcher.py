"""
Opening the main dialog, shared by both entry points: the SWIG action plugin
(plugin.py, KiCad 9/10) and the IPC plugin (ipc_main.py, #19).

The search dialog is used when it loads; otherwise the basic dialog, and as a
last resort a bare part-number prompt.
"""
from pathlib import Path

import wx

from .utils.logger import get_logger

logger = get_logger()

# Shown once per process: once per KiCad session for the SWIG plugin, once
# per launch for the IPC plugin.
_degraded_notice_shown = False


def _bring_to_front(dialog) -> None:
    """An IPC plugin is its own process, and its window can open behind
    KiCad's (KiCad only brings it forward itself on macOS)."""
    def raise_it():
        try:
            dialog.Raise()
            dialog.RequestUserAttention()
        except Exception as e:      # the dialog may already be gone
            logger.debug(f"Could not raise the dialog: {e}")
    wx.CallAfter(raise_it)


def open_main_dialog(project_path: Path, bring_to_front: bool = False) -> None:
    """
    Show the main plugin dialog and return once it is closed

    Args:
        project_path: The open board or project file
        bring_to_front: Raise the dialog once it is shown (IPC plugin)
    """
    try:
        # Try to import advanced search dialog first. Catch any
        # import-time failure, not just ImportError: e.g. a missing
        # wx.html2 raises ImportError, but a bundled dependency that is
        # incompatible with KiCad's Python raises TypeError instead —
        # both should degrade gracefully rather than error out.
        advanced_dialog_cls = None
        try:
            from .dialog_search import LCSCManagerSearchDialog
            advanced_dialog_cls = LCSCManagerSearchDialog
        except Exception as e:
            logger.warning(f"Advanced search dialog not available: {e!r}")
            logger.info("Falling back to simple dialog")
            # Tell the user *in the GUI* why they only get the basic
            # dialog and how to fix it — a console-only warning is
            # invisible when KiCad is launched from a desktop menu
            # (issues #6, #14).
            _notify_degraded_mode(e)

        if advanced_dialog_cls is not None:
            # Create and show advanced search dialog. Runtime errors here
            # are NOT swallowed into the fallback — they propagate to the
            # outer handler like before.
            dialog = advanced_dialog_cls(None, str(project_path))
            try:
                if bring_to_front:
                    _bring_to_front(dialog)
                result = dialog.ShowModal()

                if result == wx.ID_OK:
                    logger.info("Dialog completed successfully")
                else:
                    logger.info("Dialog cancelled")
            finally:
                dialog.Destroy()
            return

        # Fallback to basic dialog. Its import shares modules with the
        # advanced dialog (api client → bundled requests), so it can fail
        # for the same non-ImportError reasons — degrade to the last-
        # resort prompt instead of dead-ending in the generic handler.
        try:
            from .dialog import LCSCManagerDialog
        except Exception as e:
            logger.error(f"Basic dialog not available either: {e!r}")
            _show_simple_dialog(project_path)
            return

        # Create and show dialog
        dialog = LCSCManagerDialog(None, project_path)
        try:
            if bring_to_front:
                _bring_to_front(dialog)
            result = dialog.ShowModal()

            if result == wx.ID_OK:
                logger.info("Dialog completed successfully")
            else:
                logger.info("Dialog cancelled")
        finally:
            dialog.Destroy()

    except ImportError as e:
        logger.error(f"Failed to import dialog: {e}")
        # Last resort: simple input dialog
        _show_simple_dialog(project_path)
    except Exception as e:
        logger.error(f"Dialog error: {e}", exc_info=True)
        show_error(f"Dialog error: {str(e)}")


def show_error(message: str) -> None:
    """
    Show error message dialog

    Args:
        message: Error message to display
    """
    try:
        wx.MessageBox(
            message,
            "LCSC Manager Error",
            wx.OK | wx.ICON_ERROR
        )
    except Exception as e:
        logger.error(f"Failed to show error dialog: {e}")
        print(f"ERROR: {message}")


def _notify_degraded_mode(exc: BaseException) -> None:
    """Show a GUI notice explaining why the advanced dialog is unavailable."""
    global _degraded_notice_shown
    if _degraded_notice_shown:
        return
    _degraded_notice_shown = True
    try:
        from .utils.deps import describe_dialog_import_error
        wx.MessageBox(
            describe_dialog_import_error(exc),
            "LCSC Manager — Limited Mode",
            wx.OK | wx.ICON_WARNING
        )
    except Exception as e:
        # Never let the notice itself break the fallback path.
        logger.error(f"Failed to show degraded-mode notice: {e}")


def _show_simple_dialog(project_path: Path) -> None:
    """
    Show a simple input dialog as fallback

    Args:
        project_path: The open board or project file
    """
    try:
        # Simple text input dialog
        dlg = wx.TextEntryDialog(
            None,
            "Enter LCSC Part Number (e.g., C2040):",
            "LCSC Manager",
            ""
        )

        if dlg.ShowModal() == wx.ID_OK:
            lcsc_id = dlg.GetValue().strip()
            if lcsc_id:
                logger.info(f"User entered LCSC ID: {lcsc_id}")
                _import_component(lcsc_id, project_path)
            else:
                logger.warning("No LCSC ID entered")

        dlg.Destroy()

    except Exception as e:
        logger.error(f"Simple dialog error: {e}", exc_info=True)
        show_error(f"Error: {str(e)}")


def _import_component(lcsc_id: str, project_path: Path) -> None:
    """
    Import a component from LCSC

    Args:
        lcsc_id: LCSC part number
        project_path: The open board or project file
    """
    progress = None
    try:
        # Show progress dialog
        progress = wx.ProgressDialog(
            "LCSC Manager",
            f"Importing component {lcsc_id}...",
            maximum=100,
            parent=None,
            style=wx.PD_APP_MODAL | wx.PD_AUTO_HIDE
        )

        progress.Update(10, "Fetching component data...")

        # Real import via the same path the dialogs use. Imported lazily:
        # this last-resort prompt is typically reached because imports
        # are broken, so failures here must be reported, not faked.
        from .api.lcsc_api import get_api_client
        from .library.library_manager import LibraryManager

        component = get_api_client().search_component(lcsc_id)
        if not component or not component.get("easyeda_data"):
            progress.Destroy()
            progress = None
            show_error(
                f"{lcsc_id} has no symbol/footprint in EasyEDA's library, "
                f"so it can't be imported (the part may still exist in "
                f"the LCSC catalog)."
            )
            return

        progress.Update(50, "Converting component...")
        manager = LibraryManager(project_path)
        if any(manager.find_existing(component.get("lcsc_id") or lcsc_id).values()):
            if wx.MessageBox(f"Replace existing files for {lcsc_id}, including edits?",
                             "Already imported", wx.YES_NO | wx.NO_DEFAULT |
                             wx.ICON_QUESTION, progress) != wx.YES:
                progress.Destroy()
                return
        results = manager.import_component(
            easyeda_data=component["easyeda_data"],
            component_info=component,
        )

        progress.Update(100, "Done!")
        progress.Destroy()
        progress = None

        if results.get("success"):
            notes = [results.get("validation", ""), *results.get("warnings", []),
                     *results.get("notifications", [])]
            wx.MessageBox(
                f"Component {lcsc_id} imported successfully!\n{manager.lib_base_path}\n"
                + "\n".join(notes),
                "Success",
                wx.OK | wx.ICON_INFORMATION
            )
            logger.info(f"Component {lcsc_id} imported successfully")
        else:
            errors = "\n".join(results.get("errors", ["Unknown error"]))
            show_error(f"Import failed:\n\n{errors}")

    except Exception as e:
        logger.error(f"Import failed: {e}", exc_info=True)
        # The progress dialog is app-modal: left up after an error it would
        # keep every KiCad window disabled.
        if progress is not None:
            progress.Destroy()
            progress = None
        show_error(f"Import failed: {str(e)}")
