"""
Advanced Search Dialog for LCSC Manager

Provides component search with multiple parameters and preview functionality.
"""
import wx
import threading
import requests
from typing import Dict, Any, Optional, List
from pathlib import Path

# wx.html2 (WebView) is optional: on several Linux distros it ships as a
# separate system package (Debian/Ubuntu: python3-wxgtk-webview4.0, Fedora:
# python3-wxpython4-webview) and is missing on stock installs. Without it we
# still offer the full search/import dialog — only the SVG previews are
# replaced with an explanatory placeholder. See issues #6 and #14.
try:
    import wx.html2
    HAS_WEBVIEW = True
except ImportError:
    HAS_WEBVIEW = False

from .api.lcsc_api import ca_bundle, get_api_client, LCSCAPIError, LCSCRateLimitError
from .library.library_manager import LibraryManager
from .library.validation import preview_changes
from .utils.ui import fit_to_screen, status_colour
from .dialog_footprint_detail import FootprintDetailDialog
from .utils.webview import new_webview
from .utils.logger import get_logger
from .utils.config import get_config
from .utils.session import ImportSession, REOPEN_HINT, needs_reopen

logger = get_logger()


class LCSCManagerSearchDialog(wx.Dialog):
    """Advanced search dialog with component preview"""

    def __init__(self, parent, project_path: str):
        """
        Initialize advanced search dialog

        Args:
            parent: Parent window
            project_path: Path to KiCad project
        """
        super().__init__(
            parent,
            title="LCSC Manager - Component Search",
            style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER
        )

        self.project_path = Path(project_path)
        self.config = get_config()
        self.config.load_project_overrides(self.project_path)
        self.api_client = get_api_client()
        self.library_manager = LibraryManager(self.project_path)

        # EasyEDA SVG API
        self.EASYEDA_SVG_URL = "https://easyeda.com/api/products/{lcsc_id}/svgs"
        self._svg_cache: Dict[str, Optional[List]] = {}

        # Data storage
        self.visible_results = []
        self.search_results = []  # List of search result dicts
        self.selected_component = None  # Currently selected component
        self.current_page = 1  # Pagination
        self._search_query = None  # (text, package) that produced the results
        self._search_id = 0  # Counter to drop results of superseded searches
        self._more_results = False  # Whether "Load More" has anything to load
        self._restoring_selection = False
        # Set when the dialog closes: worker threads may still report back.
        self._closing = False
        self.preview_cache = {}  # Cache previews by uuid
        # Footprint detail window: what the footprint tab currently shows
        # (so the window can open it), and parsed 3D meshes by model uuid.
        self._detail_source = None
        self._mesh_cache: Dict[str, Dict[str, Any]] = {}

        # Async preview loading
        self.preview_thread = None  # Current preview loading thread
        self.preview_thread_id = 0  # Counter to track preview requests
        self._preview_timer = None  # Pending start of a preview load

        # An import no longer ends the dialog (issue #16): the user keeps
        # searching and adding parts until they close it. This tracks what
        # landed so far, for the status line and the one-shot reopen hint.
        self.session = ImportSession()
        self._import_progress = None
        self._cancel_import = threading.Event()
        self._cancel_timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, self._watch_cancel, self._cancel_timer)

        # Create UI
        self._create_ui()

        # Set size and center
        fit_to_screen(self, (1400, 900), (860, 620))
        self.CenterOnParent()

        # Focus search input and allow ESC to close
        self.name_input.SetFocus()
        self.Bind(wx.EVT_CHAR_HOOK, self._on_char_hook)
        self.Bind(wx.EVT_CLOSE, self._on_close_request)

    def _create_ui(self):
        """Create the user interface"""
        # Main vertical sizer
        main_sizer = wx.BoxSizer(wx.VERTICAL)

        # Title
        title = wx.StaticText(self, label="Search and Import LCSC Components")
        font = title.GetFont()
        font.PointSize += 2
        font = font.Bold()
        title.SetFont(font)
        main_sizer.Add(title, 0, wx.ALL | wx.CENTER, 10)

        # Separator
        main_sizer.Add(wx.StaticLine(self), 0, wx.EXPAND | wx.LEFT | wx.RIGHT, 10)

        # Search form
        search_panel = self._create_search_panel()
        main_sizer.Add(search_panel, 0, wx.EXPAND | wx.ALL, 10)

        # Splitter window for results and preview
        splitter = wx.SplitterWindow(self, style=wx.SP_3D | wx.SP_LIVE_UPDATE)
        splitter.SetMinimumPaneSize(300)

        # Left panel: Results list
        left_panel = self._create_results_panel(splitter)

        # Right panel: Preview
        right_panel = self._create_preview_panel(splitter)

        # Split horizontally (left/right) - balanced split for good visibility
        splitter.SplitVertically(left_panel, right_panel, 700)
        # Keep the split in proportion when the window is narrower than the
        # 1400 px the fixed sash position assumes, or is resized.
        splitter.SetSashGravity(0.5)

        main_sizer.Add(splitter, 1, wx.EXPAND | wx.LEFT | wx.RIGHT, 10)

        # Import options
        options_panel = self._create_import_options_panel()
        main_sizer.Add(options_panel, 0, wx.EXPAND | wx.ALL, 10)

        # Destination summary: where this import will land + which scope's
        # settings are active. Kept as instance attrs so Settings can
        # trigger a refresh after save.
        dest_box = wx.StaticBox(self, label="Import destination")
        dest_sizer = wx.StaticBoxSizer(dest_box, wx.VERTICAL)

        path_row = wx.BoxSizer(wx.HORIZONTAL)
        path_row.Add(wx.StaticText(dest_box, label="Saving to: "), 0,
                     wx.ALIGN_CENTER_VERTICAL)
        self.dest_path_label = wx.StaticText(dest_box, label="")
        path_row.Add(self.dest_path_label, 1,
                     wx.ALIGN_CENTER_VERTICAL | wx.LEFT, 4)
        dest_sizer.Add(path_row, 0, wx.EXPAND | wx.ALL, 4)

        scope_row = wx.BoxSizer(wx.HORIZONTAL)
        scope_row.Add(wx.StaticText(dest_box, label="Settings source: "), 0,
                      wx.ALIGN_CENTER_VERTICAL)
        self.dest_scope_label = wx.StaticText(dest_box, label="")
        scope_row.Add(self.dest_scope_label, 0,
                      wx.ALIGN_CENTER_VERTICAL | wx.LEFT, 4)
        dest_sizer.Add(scope_row, 0, wx.EXPAND | wx.ALL, 4)

        main_sizer.Add(dest_sizer, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 10)
        self._refresh_destination()

        # Running tally of this visit's imports. Since the dialog no longer
        # closes after an import (issue #16), this is what tells the user the
        # part actually landed once the result box is dismissed.
        self.session_label = wx.StaticText(self, label="")
        self.session_label.SetForegroundColour(status_colour("ok"))
        main_sizer.Add(self.session_label, 0,
                       wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 10)

        # Bottom row: ⚙ Settings on the left, Import/Close on the right.
        button_row = wx.BoxSizer(wx.HORIZONTAL)
        settings_btn = wx.Button(self, label="⚙ Settings…")
        settings_btn.Bind(wx.EVT_BUTTON, self._on_settings)
        button_row.Add(settings_btn, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, 10)

        bom_btn = wx.Button(self, label="Import BOM…")
        bom_btn.SetToolTip(
            "Batch-import every LCSC part in a JLCPCB/EasyEDA BOM file")
        bom_btn.Bind(wx.EVT_BUTTON, self._on_import_bom)
        button_row.Add(bom_btn, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, 8)

        library_btn = wx.Button(self, label="Library…")
        library_btn.Bind(wx.EVT_BUTTON, self._on_library)
        button_row.Add(library_btn, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, 8)

        button_row.AddStretchSpacer()

        button_sizer = self.CreateStdDialogButtonSizer(wx.OK | wx.CANCEL)
        import_btn = wx.FindWindowById(wx.ID_OK, self)
        import_btn.SetLabel("Import Selected")
        import_btn.SetToolTip(
            "Import the selected part. The dialog stays open so you can "
            "search for and add more parts.")
        import_btn.Bind(wx.EVT_BUTTON, self._on_import)
        # "Cancel" would be a lie once imports leave the dialog open — by then
        # this button is just how you leave.
        close_btn = wx.FindWindowById(wx.ID_CANCEL, self)
        close_btn.SetLabel("Close")
        close_btn.Bind(wx.EVT_BUTTON, self._on_close_request)
        button_row.Add(button_sizer, 0, wx.RIGHT, 10)

        main_sizer.Add(button_row, 0, wx.EXPAND | wx.TOP | wx.BOTTOM, 10)

        self.SetSizer(main_sizer)

    def _create_search_panel(self):
        """Create search form panel"""
        panel = wx.Panel(self)
        sizer = wx.StaticBoxSizer(wx.VERTICAL, panel, "Search Filters")
        box = sizer.GetStaticBox()        # wx 3.3 wants the children here

        # Create horizontal sizer for inputs
        input_sizer = wx.FlexGridSizer(rows=1, cols=4, vgap=5, hgap=10)
        input_sizer.AddGrowableCol(1)

        # Search (supports name, value, LCSC ID)
        input_sizer.Add(wx.StaticText(box, label="Search:"),
                       0, wx.ALIGN_CENTER_VERTICAL)
        self.name_input = wx.TextCtrl(box, size=(200, -1), style=wx.TE_PROCESS_ENTER)
        self.name_input.SetHint("Name, value, or LCSC ID (e.g., RP2040, 10uF, C2040)")
        self.name_input.Bind(wx.EVT_TEXT_ENTER, self._on_search)
        input_sizer.Add(self.name_input, 1, wx.EXPAND)

        # Package (optional)
        input_sizer.Add(wx.StaticText(box, label="Package:"),
                       0, wx.ALIGN_CENTER_VERTICAL)
        self.package_input = wx.TextCtrl(box, size=(120, -1), style=wx.TE_PROCESS_ENTER)
        self.package_input.SetHint("e.g., 0603, SOT23, LQFN (optional)")
        self.package_input.Bind(wx.EVT_TEXT_ENTER, self._on_search)
        input_sizer.Add(self.package_input, 0, wx.EXPAND)

        sizer.Add(input_sizer, 0, wx.EXPAND | wx.ALL, 5)

        # Search button
        btn_sizer = wx.BoxSizer(wx.HORIZONTAL)
        search_btn = self.search_btn = wx.Button(box, label="Search")
        search_btn.Bind(wx.EVT_BUTTON, self._on_search)
        # No alignment flag here: a horizontal sizer only honours vertical
        # ones, and wx asserts on wxALIGN_RIGHT. Inside pcbnew KiCad swallows
        # that; in a standalone wxPython app (an IPC plugin process) it's an
        # exception that stops the dialog opening (#19). The vertical sizer
        # below is what right-aligns the button.
        btn_sizer.Add(search_btn, 0)
        sizer.Add(btn_sizer, 0, wx.ALIGN_RIGHT | wx.ALL, 5)

        panel.SetSizer(sizer)
        return panel

    def _create_results_panel(self, parent):
        """Create results list panel"""
        panel = wx.Panel(parent)
        sizer = wx.BoxSizer(wx.VERTICAL)

        # Label
        label = self.results_label = wx.StaticText(panel, label="Search Results")
        header = wx.BoxSizer(wx.HORIZONTAL)
        header.Add(label, 1, wx.ALIGN_CENTER_VERTICAL)
        self.basic_only = wx.CheckBox(panel, label="Basic only")
        self.in_stock = wx.CheckBox(panel, label="In stock")
        for control in (self.basic_only, self.in_stock):
            control.SetToolTip("Filter loaded results. Load More adds another page.")
            control.Bind(wx.EVT_CHECKBOX, lambda event: self._refresh_results_list())
            header.Add(control, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, 6)
        sizer.Add(header, 0, wx.EXPAND | wx.ALL, 5)

        # Results list
        self.results_list = wx.ListCtrl(
            panel,
            style=wx.LC_REPORT | wx.LC_SINGLE_SEL | wx.LC_HRULES | wx.LC_VRULES
        )

        # Columns - adjusted widths to fit all info without scrolling
        self.results_list.InsertColumn(0, "LCSC ID", width=70)
        self.results_list.InsertColumn(1, "Name", width=200)
        self.results_list.InsertColumn(2, "Package", width=80)
        self.results_list.InsertColumn(3, "Price", width=70)
        self.results_list.InsertColumn(4, "Stock", width=70)
        self.results_list.InsertColumn(5, "Type", width=70)

        # Bind selection and sort events
        self.results_list.Bind(wx.EVT_LIST_ITEM_SELECTED, self._on_result_selected)
        self.results_list.Bind(wx.EVT_LIST_ITEM_ACTIVATED, self._on_result_activated)
        self.results_list.Bind(wx.EVT_LIST_COL_CLICK, self._on_column_click)

        # Track sort column and direction
        self.sort_column = -1
        self.sort_reverse = False

        sizer.Add(self.results_list, 1, wx.EXPAND | wx.ALL, 5)

        # Load more button
        self.load_more_btn = wx.Button(panel, label="Load More Results")
        self.load_more_btn.Bind(wx.EVT_BUTTON, self._on_load_more)
        self.load_more_btn.Enable(False)
        sizer.Add(self.load_more_btn, 0, wx.ALIGN_CENTER | wx.ALL, 5)

        panel.SetSizer(sizer)
        return panel

    def _create_preview_panel(self, parent):
        """Create preview panel with tabs using WebView for SVG display"""
        panel = wx.Panel(parent)
        sizer = wx.BoxSizer(wx.VERTICAL)

        # Label
        label = wx.StaticText(panel, label="Component Preview")
        sizer.Add(label, 0, wx.ALL, 5)

        # Notebook for tabs
        self.preview_notebook = wx.Notebook(panel)

        # Symbol preview tab - WebView (or placeholder when unavailable)
        symbol_panel = wx.Panel(self.preview_notebook)
        symbol_sizer = wx.BoxSizer(wx.VERTICAL)
        self.symbol_webview = self._new_preview_webview(symbol_panel, symbol_sizer)
        symbol_panel.SetSizer(symbol_sizer)
        self.preview_notebook.AddPage(symbol_panel, "Symbol")

        # Footprint preview tab - WebView (or placeholder when unavailable)
        footprint_panel = wx.Panel(self.preview_notebook)
        footprint_sizer = wx.BoxSizer(wx.VERTICAL)
        self.footprint_webview = self._new_preview_webview(footprint_panel, footprint_sizer)
        if self.footprint_webview is not None:
            detail_row = wx.BoxSizer(wx.HORIZONTAL)
            detail_row.AddStretchSpacer()
            self.footprint_detail_btn = wx.Button(footprint_panel, label="Details…")
            self.footprint_detail_btn.SetToolTip(
                "Open the footprint in a larger window: zoom in, measure "
                "distances between pads, and see the 3D model on it.")
            self.footprint_detail_btn.Bind(wx.EVT_BUTTON, self._on_footprint_detail)
            self.footprint_detail_btn.Enable(False)
            detail_row.Add(self.footprint_detail_btn, 0, wx.RIGHT | wx.BOTTOM, 5)
            footprint_sizer.Add(detail_row, 0, wx.EXPAND)
        else:
            self.footprint_detail_btn = None
        footprint_panel.SetSizer(footprint_sizer)
        self.preview_notebook.AddPage(footprint_panel, "Footprint")

        # SVG previews only make sense if at least one webview exists;
        # _fetch_easyeda_svgs uses this to skip network fetches entirely.
        self._previews_enabled = (self.symbol_webview is not None
                                  or self.footprint_webview is not None)

        # Specifications tab
        specs_panel = wx.Panel(self.preview_notebook)
        specs_sizer = wx.BoxSizer(wx.VERTICAL)
        self.specs_text = wx.TextCtrl(
            specs_panel,
            style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_RICH2 | wx.TE_WORDWRAP
        )
        font = wx.Font(10, wx.FONTFAMILY_TELETYPE, wx.FONTSTYLE_NORMAL, wx.FONTWEIGHT_NORMAL)
        self.specs_text.SetFont(font)
        specs_sizer.Add(self.specs_text, 1, wx.EXPAND | wx.ALL, 10)
        specs_panel.SetSizer(specs_sizer)
        self.preview_notebook.AddPage(specs_panel, "Specifications")

        sizer.Add(self.preview_notebook, 1, wx.EXPAND | wx.ALL, 5)

        # Initialize with empty content
        self._set_webview_svg(self.symbol_webview, None, "Select a component")
        self._set_webview_svg(self.footprint_webview, None, "Select a component")

        panel.SetSizer(sizer)
        return panel

    def _new_preview_webview(self, parent, sizer):
        """Create a preview WebView, or an explanatory placeholder when the
        WebView backend is unavailable (missing wx.html2, or present but
        without a usable browser backend at runtime — seen on some Linux/
        Flatpak builds). Returns the WebView, or None when unavailable."""
        webview = None
        runtime_error = None
        if HAS_WEBVIEW:
            try:
                webview = new_webview(parent)        # wx's default engine
                if webview is None:
                    runtime_error = RuntimeError("no WebView backend could be created")
            except Exception as e:
                logger.warning(f"WebView backend unavailable at runtime: {e}")
                runtime_error = e
                webview = None

        if webview is not None:
            webview.SetMinSize((300, 240))
            sizer.Add(webview, 1, wx.EXPAND | wx.ALL, 5)
            return webview

        from .utils.deps import webview_install_hint
        if runtime_error is not None:
            # wx.html2 imported fine but the browser backend failed to start
            # (e.g. missing/broken webkit2gtk on some Linux/Flatpak builds) —
            # "not installed" advice would be wrong here.
            cause = (
                f"Component previews are unavailable: the WebView backend "
                f"failed to start ({runtime_error}).\n\n"
                "Search and import still work normally.\n\n"
                "This usually means the system browser engine (e.g. "
                "webkit2gtk) is missing or broken. Install/repair it and "
                "restart KiCad."
            )
        else:
            cause = (
                "Component previews are unavailable because the wxPython "
                "WebView backend is not installed.\n\n"
                "Search and import still work normally.\n\n"
                "To enable previews, install it and restart KiCad:\n"
                + webview_install_hint()
            )
        placeholder = wx.StaticText(
            parent,
            label=cause,
            style=wx.ALIGN_CENTER_HORIZONTAL,
        )
        placeholder.SetMinSize((300, 240))
        placeholder.Wrap(380)
        sizer.Add(placeholder, 1, wx.EXPAND | wx.ALL, 5)
        return None

    def _fit_svg_viewbox(self, svg_content: str, bbox: Optional[Dict] = None) -> str:
        """Adjust SVG viewBox to fit content tightly using bbox data"""
        import re

        if bbox:
            x = bbox.get("x", 0)
            y = bbox.get("y", 0)
            w = bbox.get("width", 100)
            h = bbox.get("height", 100)
            # Add 10% padding
            pad_x = w * 0.1
            pad_y = h * 0.1
            new_viewbox = f"{x - pad_x} {y - pad_y} {w + pad_x * 2} {h + pad_y * 2}"
            # Replace or add viewBox
            if re.search(r'viewBox="[^"]*"', svg_content):
                svg_content = re.sub(r'viewBox="[^"]*"', f'viewBox="{new_viewbox}"', svg_content)
            else:
                svg_content = svg_content.replace('<svg ', f'<svg viewBox="{new_viewbox}" ', 1)

        return svg_content

    def _strip_svg_size(self, svg_content: str) -> str:
        """Remove width/height attributes from SVG so viewBox controls aspect ratio and CSS controls size"""
        import re
        # Remove width="..." and height="..." from the opening <svg> tag
        svg_content = re.sub(r'(<svg\b[^>]*?)\s+width="[^"]*"', r'\1', svg_content)
        svg_content = re.sub(r'(<svg\b[^>]*?)\s+height="[^"]*"', r'\1', svg_content)
        return svg_content

    def _svg_to_html(self, svg_content: Optional[str], placeholder_msg: str = "") -> str:
        """Wrap SVG content in HTML for WebView display"""
        if svg_content:
            body = self._strip_svg_size(svg_content)
        else:
            body = f'<p style="color:#666;font-size:14px;">{placeholder_msg}</p>'

        return f'''<!DOCTYPE html>
<html><head><style>
  html, body {{
    margin: 0; padding: 0; width: 100%; height: 100%;
    display: flex; align-items: center; justify-content: center;
    background: #fff; overflow: hidden;
    font-family: -apple-system, sans-serif;
  }}
  svg {{
    max-width: 95%; max-height: 95%;
    width: 95%; height: auto;
  }}
</style></head>
<body>{body}</body></html>'''

    def _set_webview_svg(self, webview, svg_content: Optional[str],
                         placeholder_msg: str = "", bbox: Optional[Dict] = None):
        """Set SVG content on a WebView widget, fitting viewBox to bbox if provided"""
        if webview is None:
            # WebView backend unavailable — the preview tab shows a static
            # placeholder instead; every display path funnels through here,
            # so this single guard keeps all of them safe.
            return
        if svg_content and bbox:
            svg_content = self._fit_svg_viewbox(svg_content, bbox)
        html = self._svg_to_html(svg_content, placeholder_msg)
        webview.SetPage(html, "")

    def _on_char_hook(self, event):
        """Handle key events before child widgets - ESC closes dialog"""
        if event.GetKeyCode() == wx.WXK_ESCAPE:
            self._close_dialog()
        else:
            event.Skip()

    def _on_close_request(self, event):
        """Handle the Close button and the window manager's close (X)."""
        self._close_dialog()

    def _close_dialog(self):
        """End the dialog, reporting whether anything was imported.

        Imports keep the dialog open (issue #16), so Close/ESC is the normal
        way out of a *successful* session too — return ID_OK when parts landed
        so callers can still tell a productive visit from a cancelled one.
        """
        # Preview and search threads may still report back after this.
        self._closing = True
        self.EndModal(wx.ID_OK if self.session.count else wx.ID_CANCEL)

    def _refresh_session_label(self):
        """Redraw the 'Imported this session' line after a tally change."""
        self.session_label.SetLabel(self.session.status_text())
        self.Layout()

    def _create_import_options_panel(self):
        """Create import options panel"""
        panel = wx.Panel(self)
        sizer = wx.StaticBoxSizer(wx.HORIZONTAL, panel, "Import Options")
        box = sizer.GetStaticBox()        # wx 3.3 wants the children here

        self.import_symbol_cb = wx.CheckBox(box, label="Import Symbol")
        self.import_symbol_cb.SetValue(True)
        sizer.Add(self.import_symbol_cb, 0, wx.ALL, 5)

        self.import_footprint_cb = wx.CheckBox(box, label="Import Footprint")
        self.import_footprint_cb.SetValue(True)
        sizer.Add(self.import_footprint_cb, 0, wx.ALL, 5)

        self.import_3d_cb = wx.CheckBox(box, label="Import 3D Model")
        self.import_3d_cb.SetValue(True)
        sizer.Add(self.import_3d_cb, 0, wx.ALL, 5)
        self.step_only = wx.CheckBox(box, label="STEP only")
        self.step_only.SetToolTip("Download STEP without WRL. An existing footprint without a model can be linked.")
        self.import_3d_cb.Bind(wx.EVT_CHECKBOX,
                               lambda e: self.step_only.Enable(self.import_3d_cb.GetValue()))
        sizer.Add(self.step_only, 0, wx.ALL, 5)
        sizer.AddStretchSpacer()
        save = wx.Button(box, label="Save STEP as…")
        save.SetToolTip("Download just the selected STEP file without changing the library.")
        save.Bind(wx.EVT_BUTTON, self._save_step)
        sizer.Add(save, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 5)

        panel.SetSizer(sizer)
        return panel

    def _on_search(self, event):
        """Handle search button click"""
        # Get search parameters
        search_text = self.name_input.GetValue().strip()
        package = self.package_input.GetValue().strip()

        # Check if at least search text is provided
        if not search_text:
            wx.MessageBox(
                "Please enter a search term.",
                "No Search Term",
                wx.OK | wx.ICON_WARNING
            )
            return

        # Perform search. The list, the results and the selection are only
        # replaced once the new results are in (see _search_done), so a
        # failed search leaves what's on screen consistent with them.
        self._start_search(search_text, package, page=1)

    def _start_search(self, search_text, package, page):
        """Run a search in a background thread, so the request (and any
        wait the API client inserts) doesn't freeze the window: inside
        pcbnew that used to be all of KiCad."""
        self._search_id += 1
        search_id = self._search_id
        self.search_btn.Disable()
        self.load_more_btn.Disable()
        self.results_label.SetLabel(
            "Search Results — searching…" if page == 1
            else "Search Results — loading more…")

        def work():
            results, error = None, None
            try:
                # Pass search_text as component_name, package as filter
                results = self.api_client.advanced_search(
                    component_name=search_text,
                    value="",  # Empty
                    package=package,
                    manufacturer="",  # Empty
                    page=page
                )
            except LCSCAPIError as e:
                error = f"Search failed: {str(e)}"
            except Exception as e:
                logger.error(f"Search error: {e}", exc_info=True)
                error = f"An error occurred: {str(e)}"
            wx.CallAfter(self._search_done, search_id, search_text, package,
                         page, results, error)

        threading.Thread(target=work, daemon=True).start()

    def _search_done(self, search_id, search_text, package, page, results, error):
        """Show a finished search (called on main thread)"""
        if self._closing or search_id != self._search_id:
            return          # the dialog closed, or a newer search took over
        self.search_btn.Enable()

        if error:
            # Nothing on screen changed; a failed "load more" can be retried.
            self._update_results_label()
            self.load_more_btn.Enable(self._more_results)
            wx.MessageBox(error, "Search Error", wx.OK | wx.ICON_ERROR)
            return

        results = results or []
        if page == 1:
            # A new search replaces everything, also when it finds nothing.
            # Otherwise "Import Selected" would import a part from the
            # previous search that is no longer shown (issue #16 made
            # search → import → search → import the normal flow).
            self.search_results = list(results)
            self._clear_selection()
            self._search_query = (search_text, package)
        else:
            self.search_results.extend(results)
        self.current_page = page
        # A full page means there may be another one.
        self._more_results = len(results) >= 20
        if self.sort_column >= 0:
            self._sort_results(self.sort_column, self.sort_reverse)
        self._refresh_results_list()
        self.load_more_btn.Enable(self._more_results)

        if page == 1 and not results:
            wx.MessageBox(
                "No components found. Try different search terms.",
                "No Results",
                wx.OK | wx.ICON_INFORMATION
            )

    def _clear_selection(self):
        self.selected_component = None
        self.preview_thread_id += 1
        self._display_previews(None, None, "", placeholder_msg="Select a component")

    def _update_results_label(self):
        count = len(self.search_results)
        shown = len(self.visible_results)
        suffix = f" ({shown}/{count})" if shown != count else (f" ({count})" if count else "")
        self.results_label.SetLabel("Search Results" + suffix)

    def _refresh_results_list(self):
        """Rebuild the list from search_results, keeping the selection on
        the same part (rows move when sorting or loading more)."""
        self.visible_results = [
            row for row in self.search_results
            if (not self.basic_only.GetValue() or row.get("libraryType") == "Basic")
            and (not self.in_stock.GetValue() or (row.get("stockCount") or 0) > 0)
        ]
        if self.selected_component and not any(
                row is self.selected_component for row in self.visible_results):
            self._clear_selection()
        self.results_list.DeleteAllItems()
        self._populate_results_list()
        self._update_results_label()
        for index, result in enumerate(self.visible_results):
            if result is self.selected_component:
                # The part is already selected and previewed; don't reload.
                self._restoring_selection = True
                try:
                    self.results_list.Select(index)
                    self.results_list.EnsureVisible(index)
                finally:
                    self._restoring_selection = False
                break

    def _populate_results_list(self):
        """Populate results list with search results"""
        for result in self.visible_results:
            index = self.results_list.GetItemCount()

            # Get data from result. "lcsc" can be present but null.
            lcsc_id = (result.get("lcsc") or {}).get("number") or result.get("uuid", "")
            title = result.get("title") or "Unknown"
            package = result.get("package") or ""
            price = result.get("price") or 0
            stock_count = result.get("stockCount") or 0
            library_type = result.get("libraryType") or ""

            # Format price
            price_str = f"${price:.4f}" if price > 0 else "-"

            # Format stock count
            if stock_count > 10000:
                stock_str = f"{stock_count//1000}k+"
            elif stock_count > 0:
                stock_str = str(stock_count)
            else:
                stock_str = "0"

            # Insert row
            self.results_list.InsertItem(index, lcsc_id)
            self.results_list.SetItem(index, 1, title)
            self.results_list.SetItem(index, 2, package)
            self.results_list.SetItem(index, 3, price_str)
            self.results_list.SetItem(index, 4, stock_str)
            self.results_list.SetItem(index, 5, library_type)

            # Store full result data
            self.results_list.SetItemData(index, index)

    def _on_column_click(self, event):
        """Handle column header click for sorting"""
        col = event.GetColumn()

        # Toggle sort direction if clicking same column
        if self.sort_column == col:
            self.sort_reverse = not self.sort_reverse
        else:
            self.sort_column = col
            self.sort_reverse = False

        # Sort results
        self._sort_results(col, self.sort_reverse)

        # Refresh display
        self._refresh_results_list()

    def _sort_results(self, col, reverse=False):
        """Sort search results by column"""
        # Define sort keys for each column
        def get_sort_key(result):
            if col == 0:  # LCSC ID
                return (result.get("lcsc") or {}).get("number") or ""
            elif col == 1:  # Name
                return (result.get("title") or "").lower()
            elif col == 2:  # Package
                return (result.get("package") or "").lower()
            elif col == 3:  # Price
                return result.get("price") or 0
            elif col == 4:  # Stock
                return result.get("stockCount") or 0
            elif col == 5:  # Type
                # Sort Basic before Extended
                lib_type = result.get("libraryType") or ""
                return 0 if lib_type == "Basic" else 1 if lib_type == "Extended" else 2
            return ""

        self.search_results.sort(key=get_sort_key, reverse=reverse)

    def _on_load_more(self, event):
        """Load more search results"""
        if not self._search_query:
            return
        # The next page of the search that produced what's listed, not of
        # whatever the search box says now. The page number only advances
        # once the page has arrived.
        search_text, package = self._search_query
        self._start_search(search_text, package, self.current_page + 1)

    def _on_result_selected(self, event):
        """Handle result selection - load previews asynchronously"""
        if self._restoring_selection:
            return
        index = event.GetIndex()
        if index < 0 or index >= len(self.visible_results):
            return

        # Get selected result
        result = self.visible_results[index]
        self.selected_component = result

        # Increment thread ID to invalidate previous requests
        self.preview_thread_id += 1
        current_thread_id = self.preview_thread_id

        # Show loading placeholder immediately
        self._display_previews(None, None, "Loading component information...",
                               placeholder_msg="Loading...")

        # Wait a moment before fetching: arrowing through the list would
        # otherwise queue a request chain for every row passed, and the row
        # the user stops on would wait behind all of them.
        if self._preview_timer is not None:
            self._preview_timer.Stop()
        self._preview_timer = wx.CallLater(
            250, self._start_preview_thread, result, current_thread_id)

    def _start_preview_thread(self, result, thread_id):
        """Load previews in background thread (unless the selection moved on)"""
        self._preview_timer = None
        if self._closing or thread_id != self.preview_thread_id:
            return
        thread = threading.Thread(
            target=self._load_previews_async,
            args=(result, thread_id),
            daemon=True
        )
        thread.start()
        self.preview_thread = thread

    def _on_result_activated(self, event):
        """Handle double-click - import directly"""
        self._on_import(event)

    def _fetch_easyeda_svgs(self, lcsc_id: str) -> Optional[List]:
        """Fetch pre-rendered SVGs from EasyEDA API (cached)"""
        if not self._previews_enabled:
            # No webview to render into — skip the network fetch. The rest of
            # the preview thread still runs (it also warms component_data for
            # the specs tab and the import path).
            return None
        if lcsc_id in self._svg_cache:
            return self._svg_cache[lcsc_id]

        try:
            url = self.EASYEDA_SVG_URL.format(lcsc_id=lcsc_id)
            response = requests.get(url, timeout=10, headers={
                'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) '
                              'AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36',
                'Accept': 'application/json',
            }, verify=ca_bundle())
            response.raise_for_status()
            data = response.json()

            if not data.get("success"):
                self._svg_cache[lcsc_id] = None
                return None

            result = data.get("result", [])
            self._svg_cache[lcsc_id] = result
            return result

        except Exception as e:
            # Not cached: a timeout shouldn't hide this part's preview for
            # the rest of the session.
            logger.warning(f"Failed to fetch EasyEDA SVGs: {e}")
            return None

    def _load_previews_async(self, result, thread_id):
        """Load SVG previews and component data independently (runs in background thread)"""
        lcsc_id = None  # bound before the try so except handlers can reference it
        try:
            lcsc_id = result.get("uuid") or (result.get("lcsc") or {}).get("number")
            if not lcsc_id:
                # Nothing to fetch with. Say so instead of returning silently —
                # the caller has already painted "Loading...", which would
                # otherwise sit there forever (issue #17).
                logger.warning("No LCSC ID in result")
                if thread_id == self.preview_thread_id:
                    wx.CallAfter(
                        self._display_previews, None, None,
                        "This search result carries no LCSC part number, so it "
                        "can't be previewed or imported.",
                        placeholder_msg="No LCSC part number"
                    )
                return

            if thread_id != self.preview_thread_id:
                return

            # Check cache - show immediately if available
            cached = self.preview_cache.get(lcsc_id)
            if cached and cached['svgs_loaded']:
                if thread_id == self.preview_thread_id:
                    wx.CallAfter(
                        self._display_previews,
                        cached.get('symbol_svg'),
                        cached.get('footprint_svg'),
                        cached.get('specs', ''),
                        symbol_bbox=cached.get('symbol_bbox'),
                        footprint_bbox=cached.get('footprint_bbox')
                    )
                return

            # Step 1: Fetch SVGs (fast) and display immediately
            svgs = self._fetch_easyeda_svgs(lcsc_id)
            # _fetch_easyeda_svgs remembers every answer from EasyEDA, also
            # "no drawings". Without one the request itself failed.
            svgs_loaded = lcsc_id in self._svg_cache or not self._previews_enabled

            if thread_id != self.preview_thread_id:
                return

            symbol_svg = None
            footprint_svg = None
            symbol_bbox = None
            footprint_bbox = None
            if svgs:
                for entry in svgs:
                    if entry.get("docType") == 2:
                        symbol_svg = entry.get("svg")
                        symbol_bbox = entry.get("bbox")
                    elif entry.get("docType") == 4:
                        footprint_svg = entry.get("svg")
                        footprint_bbox = entry.get("bbox")

            # Show SVG previews right away (before waiting for component data)
            missing = ("Not available in EasyEDA" if svgs_loaded else
                       "Couldn't load the preview. Select another part, then this one again.")
            symbol_msg = "" if symbol_svg else (missing if not svgs else "No symbol preview")
            footprint_msg = "" if footprint_svg else (missing if not svgs else "No footprint preview")

            if thread_id == self.preview_thread_id:
                wx.CallAfter(
                    self._display_previews,
                    symbol_svg, footprint_svg, "Loading specifications...",
                    placeholder_msg=symbol_msg,
                    footprint_placeholder=footprint_msg,
                    symbol_bbox=symbol_bbox,
                    footprint_bbox=footprint_bbox
                )

            # Step 2: Fetch component data (slow - involves rate-limited API calls)
            component_data = ((cached or {}).get('component_data')
                              or self.api_client.search_component(lcsc_id))

            if thread_id != self.preview_thread_id:
                return

            specs_text = self._format_specifications(component_data) if component_data else ""
            if not svgs and not component_data:
                if self._previews_enabled:
                    advice = ("pick a result that shows symbol and footprint "
                              "previews instead.")
                else:
                    # No previews to point at in degraded (no-WebView) mode —
                    # the specs tab is the only tell.
                    advice = ("importable parts show their specifications in "
                              "this tab when selected.")
                specs_text = (
                    f"{lcsc_id} has no symbol/footprint in EasyEDA's library, "
                    f"so it can't be imported.\n\n"
                    f"Many JLCPCB catalog parts lack EasyEDA CAD models — {advice}"
                )

            # Cache everything. After a failed SVG request the component data
            # is still good for the import, but the drawings are asked for
            # again the next time the part is selected.
            self.preview_cache[lcsc_id] = {
                'svgs_loaded': svgs_loaded,
                'symbol_svg': symbol_svg,
                'footprint_svg': footprint_svg,
                'symbol_bbox': symbol_bbox,
                'footprint_bbox': footprint_bbox,
                'specs': specs_text,
                'component_data': component_data
            }

            # Update specs (SVGs already displayed)
            if thread_id == self.preview_thread_id:
                wx.CallAfter(self._update_specs, specs_text)

        except LCSCRateLimitError as e:
            # Transient throttling, not a missing part — tell the user to retry.
            logger.warning(f"Rate limited loading previews for {lcsc_id}: {e}")
            if thread_id == self.preview_thread_id:
                wx.CallAfter(
                    self._display_previews, None, None,
                    "EasyEDA is rate-limiting requests right now.\n\n"
                    "Wait a few seconds, then click the component again.",
                    placeholder_msg="Rate limited — retry shortly"
                )
        except Exception as e:
            logger.error(f"Failed to load previews: {e}", exc_info=True)
            error_text = f"Failed to load component information:\n\n{str(e)}"
            if thread_id == self.preview_thread_id:
                wx.CallAfter(
                    self._display_previews, None, None, error_text,
                    placeholder_msg="Load failed"
                )

    def _format_specifications(self, component_data: Dict[str, Any]) -> str:
        """Format component data as detailed specifications text"""
        specs = []

        # Header
        specs.append("=" * 60)
        specs.append("COMPONENT SPECIFICATIONS")
        specs.append("=" * 60)
        specs.append("")

        # Basic Information
        specs.append("BASIC INFORMATION")
        specs.append("-" * 60)
        specs.append(f"LCSC ID:              {component_data.get('lcsc_id', 'N/A')}")
        specs.append(f"Name:                 {component_data.get('name', 'N/A')}")
        specs.append(f"Manufacturer:         {component_data.get('manufacturer', 'N/A')}")
        specs.append(f"Manufacturer Part:    {component_data.get('manufacturer_part', 'N/A')}")
        specs.append(f"Package:              {component_data.get('package', 'N/A')}")
        specs.append(f"Description:          {component_data.get('description', 'N/A')}")
        specs.append(f"Category:             {component_data.get('category', 'N/A')}")
        specs.append("")

        # JLCPCB Information
        specs.append("JLCPCB INFORMATION")
        specs.append("-" * 60)
        specs.append(f"Part Class:           {component_data.get('jlcpcb_class', 'N/A')}")
        smt_status = "SMT" if component_data.get('smt', False) else "Through-hole"
        specs.append(f"Mounting Type:        {smt_status}")
        specs.append(f"Stock:                {component_data.get('stock', 0):,}")
        specs.append("")

        # Pricing Information
        specs.append("PRICING")
        specs.append("-" * 60)
        prices = component_data.get('price', [])
        if prices:
            for price_tier in prices:
                qty = price_tier.get('qty', 0)
                qty_max = price_tier.get('qty_max')
                price = price_tier.get('price', 0)

                if qty_max:
                    qty_range = f"{qty}-{qty_max}"
                else:
                    qty_range = f"{qty}+"

                specs.append(f"  {qty_range:>15}:  ${price:.4f}")
        else:
            specs.append("  No pricing information available")
        specs.append("")

        # Additional Parameters (from c_para in easyeda_data)
        easyeda_data = component_data.get('easyeda_data', {})
        if easyeda_data and 'dataStr' in easyeda_data and 'head' in easyeda_data['dataStr']:
            c_para = easyeda_data['dataStr']['head'].get('c_para', {})

            # Filter out already displayed parameters
            excluded_keys = {
                'name', 'Manufacturer', 'Manufacturer Part', 'package',
                'pre', 'JLCPCB Part Class', 'Supplier', 'Supplier Part'
            }

            additional_params = {k: v for k, v in c_para.items() if k not in excluded_keys and v}

            if additional_params:
                specs.append("ADDITIONAL SPECIFICATIONS")
                specs.append("-" * 60)
                for key, value in sorted(additional_params.items()):
                    # Format key to be more readable
                    formatted_key = key.replace('_', ' ').title()
                    specs.append(f"{formatted_key:>25}: {value}")
                specs.append("")

        # Links
        specs.append("LINKS")
        specs.append("-" * 60)
        datasheet = component_data.get('datasheet', '')
        if datasheet:
            specs.append(f"Datasheet:            {datasheet}")

        url = component_data.get('url', '')
        if url:
            specs.append(f"LCSC Product Page:    {url}")
        else:
            lcsc_id = component_data.get('lcsc_id', '')
            if lcsc_id:
                specs.append(f"LCSC Product Page:    https://www.lcsc.com/product-detail/{lcsc_id}.html")

        specs.append("")
        specs.append("=" * 60)

        return "\n".join(specs)

    def _display_previews(self, symbol_svg, footprint_svg, specs_text=None,
                          placeholder_msg="", footprint_placeholder="",
                          symbol_bbox=None, footprint_bbox=None):
        """Display SVG previews and specifications"""
        if self._closing:
            return
        fp_msg = footprint_placeholder or placeholder_msg
        self._set_webview_svg(self.symbol_webview, symbol_svg, placeholder_msg, bbox=symbol_bbox)
        self._set_webview_svg(self.footprint_webview, footprint_svg, fp_msg, bbox=footprint_bbox)
        self._set_detail_source(footprint_svg, footprint_bbox)

        if specs_text is not None:
            self.specs_text.SetValue(specs_text)

        self.preview_notebook.Layout()
        self.Layout()
        self.Refresh()

    def _set_detail_source(self, footprint_svg, footprint_bbox):
        """Remember what the footprint tab shows, for the Details window."""
        result = self.selected_component or {}
        lcsc_id = result.get("uuid") or (result.get("lcsc") or {}).get("number")
        if footprint_svg and lcsc_id:
            self._detail_source = {
                "lcsc_id": lcsc_id,
                "title": result.get("title") or result.get("package") or "",
                "svg": footprint_svg,
                "bbox": footprint_bbox,
            }
        else:
            self._detail_source = None
        if self.footprint_detail_btn is not None:
            self.footprint_detail_btn.Enable(self._detail_source is not None)

    def _on_footprint_detail(self, event):
        """Open the footprint detail window for the previewed part."""
        source = self._detail_source
        if not source:
            return
        lcsc_id = source["lcsc_id"]

        def component_data():
            cached = self.preview_cache.get(lcsc_id) or {}
            data = cached.get("component_data")
            return data if data is not None else self.api_client.search_component(lcsc_id)

        cached = (self.preview_cache.get(lcsc_id) or {}).get("component_data")
        dialog = FootprintDetailDialog(
            self, lcsc_id, source["title"], source["svg"], source["bbox"],
            component_data=cached, get_component_data=component_data,
            mesh_cache=self._mesh_cache)
        try:
            dialog.ShowModal()
        finally:
            dialog.Destroy()

    def _update_specs(self, specs_text: str):
        """Update only the specifications text (called when component data finishes loading)"""
        if self._closing:
            return
        self.specs_text.SetValue(specs_text)

    def _on_settings(self, event):
        """Open the LCSC Manager settings dialog."""
        from .dialog_settings import SettingsDialog
        dlg = SettingsDialog(self, self.config, self.project_path)
        try:
            dlg.ShowModal()
        finally:
            dlg.Destroy()
        # Re-read overrides and rebuild the library manager so its cached
        # paths and the footprint converter's 3D URI reflect the new config.
        self.config.load_project_overrides(self.project_path)
        self.library_manager = LibraryManager(self.project_path)
        self._refresh_destination()

    def _refresh_destination(self):
        """Update the 'Import destination' panel labels."""
        self.dest_path_label.SetLabel(
            self.config.describe_destination(self.project_path))

        summary = self.config.get_active_scope_summary()
        scope_text, scope_color = {
            "project": ("This project only (.lcsc_manager.json)",
                        status_colour("ok")),
            "mixed":   ("Project override + Global/Default for the rest",
                        status_colour("ok")),
            "global":  ("Global (~/.kicad/lcsc_manager/config.json)",
                        status_colour("info")),
            "default": ("Default (no customization)",
                        status_colour("muted")),
        }[summary]
        self.dest_scope_label.SetLabel(scope_text)
        self.dest_scope_label.SetForegroundColour(scope_color)
        self.Layout()

    def _on_library(self, event):
        from .dialog_library import LibraryDialog
        from .library.inventory import inventory

        try:
            parts = inventory(self.library_manager)
        except Exception as exc:
            wx.MessageBox(str(exc), "Cannot read library", wx.OK | wx.ICON_ERROR)
            return
        with LibraryDialog(self, parts, self.library_manager.lib_base_path,
                           self.library_manager, self.api_client) as dialog:
            code = dialog.ShowModal()
            for item in dialog.imported_parts:
                self.session.record(item.lcsc_id, item.symbol_needs_reopen)
            self._refresh_session_label()
            if code != wx.ID_OK:
                return
            part = dialog.selected
        self.name_input.SetValue(part)
        self.package_input.SetValue("")
        self.basic_only.SetValue(False)
        self.in_stock.SetValue(False)
        self._on_search(None)

    def _on_import_bom(self, event):
        """Handle 'Import BOM…' - pick a BOM file and batch-import its parts."""
        wildcard = (
            "BOM files (*.csv;*.xlsx)|*.csv;*.xlsx|"
            "CSV files (*.csv)|*.csv|"
            "Excel files (*.xlsx)|*.xlsx|"
            "All files (*.*)|*.*"
        )
        with wx.FileDialog(
            self, "Select a BOM file (JLCPCB / EasyEDA / KiCad)",
            wildcard=wildcard,
            style=wx.FD_OPEN | wx.FD_FILE_MUST_EXIST,
        ) as file_dialog:
            if file_dialog.ShowModal() != wx.ID_OK:
                return
            bom_path = file_dialog.GetPath()

        # Parse (import lazily so a parser bug can't break the whole dialog).
        try:
            from .bom.bom_parser import parse_bom
            result = parse_bom(bom_path)
        except Exception as e:
            logger.error(f"BOM parse failed: {e}", exc_info=True)
            wx.MessageBox(
                f"Could not parse the BOM file:\n\n{e}",
                "BOM Import Error", wx.OK | wx.ICON_ERROR)
            return

        if not result.entries:
            wx.MessageBox(
                "No LCSC part numbers were found in this BOM.",
                "BOM Import", wx.OK | wx.ICON_WARNING)
            return

        from .dialog_bom import BomImportDialog
        default_options = (
            self.import_symbol_cb.GetValue(),
            self.import_footprint_cb.GetValue(),
            self.import_3d_cb.GetValue(),
        )
        dialog = BomImportDialog(
            self, result, self.api_client, self.library_manager,
            default_options=default_options,
            source_name=Path(bom_path).name,
        )
        try:
            dialog.ShowModal()
            imported = list(dialog.imported_parts)
        finally:
            dialog.Destroy()

        # Fold the batch into this visit's tally so the status line covers
        # everything imported, not just single-part imports. The BOM dialog
        # has already shown its own reopen hint, so record() consuming the
        # one-shot flag here is what we want.
        for part in imported:
            self.session.record(part.lcsc_id, part.symbol_needs_reopen)
        self._refresh_session_label()

    def _save_step(self, event):
        selected = self.selected_component or {}
        part = (selected.get("lcsc") or {}).get("number") or selected.get("uuid", "")
        if not part.startswith("C") or not part[1:].isdigit():
            wx.MessageBox("Select a part with an LCSC number.", "Save STEP", wx.OK, self)
            return
        with wx.FileDialog(self, "Download a STEP model", defaultFile=part + ".step",
                           wildcard="STEP files|*.step;*.stp",
                           style=wx.FD_SAVE | wx.FD_OVERWRITE_PROMPT) as picker:
            if picker.ShowModal() != wx.ID_OK:
                return
            target = Path(picker.GetPath())
        self._import_progress = wx.GenericProgressDialog(
            "Save STEP", f"Downloading {part}…", parent=self,
            style=wx.PD_APP_MODAL | wx.PD_CAN_ABORT)
        self._cancel_import.clear()
        self._cancel_timer.Start(100)
        cached = (self.preview_cache.get(part) or {}).get("component_data")

        def download():
            try:
                info = cached or self.api_client.search_component(part)
                if not info or info.get("lcsc_id") != part:
                    raise ValueError(f"No matching component data for {part}.")
                if self.library_manager.export_step(info, target, self._cancel_import.is_set):
                    wx.CallAfter(self._step_finished, f"Saved {target}", False)
                else:
                    wx.CallAfter(self._stop_import)
            except Exception as exc:
                wx.CallAfter(self._step_finished, str(exc), True)

        threading.Thread(target=download, daemon=True).start()

    def _step_finished(self, message, failed):
        self._stop_import()
        wx.MessageBox(message, "Save STEP", wx.OK | (wx.ICON_ERROR if failed
                                                  else wx.ICON_INFORMATION), self)

    def _on_import(self, event):
        """Handle import button click - runs fetch+import in background thread"""
        if not self.selected_component:
            wx.MessageBox(
                "Please select a component from the search results.",
                "No Selection",
                wx.OK | wx.ICON_WARNING
            )
            return

        import_symbol = self.import_symbol_cb.GetValue()
        import_footprint = self.import_footprint_cb.GetValue()
        import_3d = self.import_3d_cb.GetValue()

        if not any([import_symbol, import_footprint, import_3d]):
            wx.MessageBox(
                "Please select at least one import option.",
                "No Options Selected",
                wx.OK | wx.ICON_WARNING
            )
            return

        # "lcsc" can be present but null in EasyEDA responses, so `or {}`
        # rather than a .get() default.
        lcsc_meta = self.selected_component.get("lcsc") or {}
        lcsc_id = self.selected_component.get("uuid") or lcsc_meta.get("number")
        if not lcsc_id:
            wx.MessageBox(
                "No LCSC ID found for selected component.",
                "Import Error",
                wx.OK | wx.ICON_ERROR
            )
            return

        # The fetch id above may be an EasyEDA uuid; anything the user reads
        # should show the LCSC part number instead (same rule as the results
        # list).
        display_id = lcsc_meta.get("number") or lcsc_id

        # Show progress dialog
        self._import_progress = wx.GenericProgressDialog(
            "Importing Component",
            f"Fetching component data for {display_id}...\n\n\n\n",
            maximum=100,
            parent=self,
            # CAN_ABORT gives the dialog its button: at 100% it becomes
            # "Close", which is how the result message is dismissed.
            style=wx.PD_APP_MODAL | wx.PD_CAN_ABORT
        )
        self._import_progress.SetSize((400, -1))
        self._cancel_import.clear()
        self._cancel_timer.Start(100)

        # Run import in background thread
        thread = threading.Thread(
            target=self._import_async,
            args=(lcsc_id, display_id, import_symbol, import_footprint,
                  import_3d),
            daemon=True
        )
        thread.start()

    def _import_async(self, lcsc_id, display_id, import_symbol,
                      import_footprint, import_3d):
        """Fetch component data and import in background thread"""
        try:
            # Get component data from cache or fetch
            component_info = None
            if lcsc_id in self.preview_cache:
                component_info = self.preview_cache[lcsc_id].get('component_data')

            if not component_info:
                component_info = self.api_client.search_component(lcsc_id)

            if not component_info:
                wx.CallAfter(self._import_finish,
                             False, "Failed to fetch component data.")
                return

            easyeda_data = component_info.get("easyeda_data")
            if not easyeda_data:
                wx.CallAfter(self._import_finish,
                             False, "No EasyEDA data available for this component.")
                return

            # Back on the GUI thread: a part that's already in the library
            # is only replaced once the user has agreed.
            if (display_id.startswith("C") and display_id[1:].isdigit()
                    and component_info.get("lcsc_id") != display_id):
                raise ValueError(f"Expected {display_id}, received {component_info.get('lcsc_id')}")
            notes = preview_changes(self.library_manager, component_info,
                                    import_symbol, import_footprint)
            wx.CallAfter(self._import_confirm, component_info, display_id,
                         import_symbol, import_footprint, import_3d, notes)

        except Exception as e:
            logger.error(f"Import failed: {e}", exc_info=True)
            wx.CallAfter(self._import_finish, False, f"Import failed:\n{str(e)}")

    def _import_confirm(self, component_info, display_id, import_symbol,
                        import_footprint, import_3d, notes=()):
        """Ask before replacing a part that's already in the library, then
        run the import (called on main thread)."""
        if self._cancel_import.is_set():
            self._stop_import()
            return
        try:
            existing = self.library_manager.find_existing(
                component_info.get("lcsc_id") or display_id)
        except Exception as e:
            # Never leave the app-modal progress dialog up.
            logger.error(f"Import failed: {e}", exc_info=True)
            self._import_finish(False, f"Import failed:\n{str(e)}")
            return
        replaced = [label for key, label, wanted in (
            ("symbol", "symbol", import_symbol),
            ("footprint", "footprint", import_footprint),
            ("model_3d", "3D model", import_3d),
        ) if wanted and existing.get(key)]
        if replaced or notes:
            lines = [f"{display_id} — review before importing"]
            if replaced:
                lines.append(f"Replace existing {', '.join(replaced)}, including your edits?")
            lines.extend(notes)
            if not replaced:
                lines.append("Import anyway?")
            answer = wx.MessageBox(
                "\n\n".join(lines),
                "Already Imported" if replaced else "Check pin and pad numbers",
                wx.YES_NO | wx.NO_DEFAULT | wx.ICON_QUESTION,
                self._import_progress or self)
            if answer != wx.YES:
                logger.info(f"Import of {display_id} cancelled during review")
                self._stop_import()
                return

        if not self._import_progress_update(30, "Importing component files..."):
            self._stop_import()
            return
        self._formats = ("step",) if self.step_only.GetValue() else ("step", "wrl")
        thread = threading.Thread(
            target=self._import_run,
            args=(component_info, display_id, import_symbol, import_footprint,
                  import_3d),
            daemon=True
        )
        thread.start()

    def _import_run(self, component_info, display_id, import_symbol,
                    import_footprint, import_3d):
        """Write the component into the libraries in background thread"""
        try:
            # Import component
            result = self.library_manager.import_component(
                easyeda_data=component_info["easyeda_data"],
                component_info=component_info,
                import_symbol=import_symbol,
                import_footprint=import_footprint,
                import_3d=import_3d,
                formats=self._formats,
                should_cancel=self._cancel_import.is_set,
            )
            if result.get("cancelled"):
                wx.CallAfter(self._stop_import)
                return

            # import_component swallows per-artifact failures into
            # result["errors"] and reports them via result["success"] — a
            # returned dict is not by itself a successful import. Reporting
            # one as success would also add the part to the session tally,
            # which is now the user's only confirmation that it landed.
            success = bool(result.get("success"))

            # Build result message
            lines = ["Import completed!\n" if success
                     else "Import did not complete.\n"]
            if result.get("symbol"):
                lines.append("Symbol: OK")
            if result.get("footprint"):
                lines.append("Footprint: OK")
            if result.get("model_3d"):
                lines.append("3D model: " + ", ".join(k.upper() for k in result["model_3d"]))
            if result.get("validation"):
                lines.append(result["validation"])
            lines.extend(result.get("warnings", []))

            errors = result.get("errors") or []
            if errors:
                lines.append("")
                lines.extend(str(err) for err in errors)

            # Notifications and the reopen hint are added on the GUI thread,
            # which knows what this session has already shown.
            wx.CallAfter(self._import_finish, success, "\n".join(lines),
                         display_id, needs_reopen(result),
                         result.get("notifications") or [],
                         bool(result.get("restart_required")))

        except Exception as e:
            logger.error(f"Import failed: {e}", exc_info=True)
            wx.CallAfter(self._import_finish, False, f"Import failed:\n{str(e)}")

    def _watch_cancel(self, event):
        if self._import_progress and self._import_progress.WasCancelled():
            self._cancel_import.set()

    def _stop_import(self):
        self._cancel_timer.Stop()
        if self._import_progress:
            self._import_progress.Destroy()
            self._import_progress = None

    def _import_progress_update(self, value, message):
        """Update progress dialog (called on main thread)"""
        if self._import_progress:
            proceed, _ = self._import_progress.Update(value, message)
            return proceed and not self._cancel_import.is_set()
        return False

    def _import_finish(self, success, message, lcsc_id=None,
                       imported_symbol=False, notifications=(),
                       restart_required=False):
        """Show final result inside the progress dialog (called on main thread)"""
        self._cancel_timer.Stop()
        fresh = self.session.new_notifications(notifications)
        if fresh:
            message += "\n\n" + "\n".join(fresh)
        # A restart notice already tells the user what to do, and restarting
        # reloads the schematic editor too, so the generic hint would only
        # repeat it.
        if (success and self.session.record(lcsc_id, imported_symbol)
                and not restart_required):
            message += "\n" + REOPEN_HINT

        if self._import_progress:
            # Update to 100% with result message, user clicks OK to dismiss
            # A long list of pin numbers can exceed the native progress dialog.
            if len(message) > 300 or message.count("\n") > 6:
                wx.MessageBox(message, "Import report", wx.OK | wx.ICON_INFORMATION,
                              self._import_progress)
            else:
                self._import_progress.Update(100, message)
            self._import_progress.Destroy()
            self._import_progress = None

        if success:
            # Stay open so several parts can be added in one visit (issue
            # #16) — search terms, results and previews are all still here.
            self._refresh_session_label()
            if self.results_list.GetItemCount():
                self.results_list.SetFocus()
            else:
                self.name_input.SetFocus()
