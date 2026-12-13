"""Compare saved project parts with the library and import missing files."""
from pathlib import Path
from .library.transaction import publish
import wx

from .utils.ui import fit_to_screen
from .library.inventory import PartFiles, inventory
from .library.project_parts import project_parts
from .bom.bom_parser import BomEntry, BomParseResult


class LibraryDialog(wx.Dialog):
    def __init__(self, parent, parts, location, manager=None, api=None):
        super().__init__(parent, title="Project and library",
                         style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER)
        self.manager, self.api = manager, api
        self.parts = parts
        self.selected = None
        self.imported_parts = []
        self.refs, missing, notices = project_parts(manager.project_path) if manager else ({}, [], [])
        layout = wx.BoxSizer(wx.VERTICAL)
        path = wx.StaticText(self, label=str(location), style=wx.ST_ELLIPSIZE_MIDDLE)
        path.SetToolTip(str(location))
        layout.Add(path, 0, wx.EXPAND | wx.ALL, 10)
        if missing:
            notices.append("No LCSC number: " + ", ".join(missing))
        if notices:
            info = wx.StaticText(self, label="  ·  ".join(notices), style=wx.ST_ELLIPSIZE_END)
            info.SetToolTip("\n".join(notices))
            layout.Add(info, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 10)
        filters = wx.BoxSizer(wx.HORIZONTAL)
        self.query = wx.SearchCtrl(self)
        self.query.SetDescriptiveText("Filter by number, reference, symbol or package")
        filters.Add(self.query, 1, wx.ALIGN_CENTER_VERTICAL)
        self.project_only = wx.CheckBox(self, label="Saved project only")
        self.project_only.Enable(bool(self.refs))
        self.incomplete = wx.CheckBox(self, label="Missing files only")
        for control in (self.project_only, self.incomplete):
            filters.Add(control, 0, wx.LEFT | wx.ALIGN_CENTER_VERTICAL, 10)
            control.Bind(wx.EVT_CHECKBOX, self._refresh)
        select = wx.Button(self, label="Select all shown")
        select.Bind(wx.EVT_BUTTON, self._select_all)
        filters.Add(select, 0, wx.LEFT | wx.ALIGN_CENTER_VERTICAL, 10)
        layout.Add(filters, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, 10)
        self.table = wx.ListCtrl(self, style=wx.LC_REPORT | wx.LC_HRULES)
        for i, (name, width) in enumerate((
                ("LCSC", 100), ("Project refs", 125), ("Symbol", 160),
                ("Footprint package", 205), ("3D files", 110), ("Missing", 230))):
            self.table.InsertColumn(i, name, width=width)
        self.table.Bind(wx.EVT_LIST_ITEM_ACTIVATED, self._lookup)
        layout.Add(self.table, 1, wx.EXPAND | wx.ALL, 10)
        self.count = wx.StaticText(self)
        layout.Add(self.count, 0, wx.LEFT | wx.BOTTOM, 10)
        actions = wx.BoxSizer(wx.HORIZONTAL)
        self.actions = []
        for label, handler in (
                ("Get missing…", self._batch), ("Get STEP…", self._step),
                ("Add local STEP…", self._local), ("Save STEP as…", self._export),
                ("Search selected", self._lookup)):
            button = wx.Button(self, label=label)
            button.Bind(wx.EVT_BUTTON, handler)
            actions.Add(button, 0, wx.RIGHT, 6)
            self.actions.append(button)
        actions.AddStretchSpacer()
        actions.Add(wx.Button(self, wx.ID_CANCEL, "Close"))
        layout.Add(actions, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 10)
        self.SetSizer(layout)
        self.query.Bind(wx.EVT_TEXT, self._refresh)
        self.table.Bind(wx.EVT_LIST_ITEM_SELECTED, self._selection)
        self.table.Bind(wx.EVT_LIST_ITEM_DESELECTED, self._selection)
        self._refresh()
        fit_to_screen(self, (995, 550), (805, 330))
        self.CenterOnParent()

    def _refresh(self, event=None):
        self.table.DeleteAllItems()
        query = self.query.GetValue().strip().casefold()
        ids = set(self.refs) if self.project_only.GetValue() else set(self.parts) | set(self.refs)
        for part in sorted(ids):
            files = self.parts.get(part, PartFiles())
            if self.incomplete.GetValue() and not files.missing():
                continue
            fields = [part, ", ".join(self.refs.get(part, [])), ", ".join(files.symbols),
                      ", ".join(files.footprints), ", ".join(sorted(files.models)),
                      ", ".join(files.missing())]
            if query not in " ".join(fields).casefold():
                continue
            row = self.table.InsertItem(self.table.GetItemCount(), part)
            for column, value in enumerate(fields[1:], 1):
                self.table.SetItem(row, column, value or "—")
        self.count.SetLabel(f"{self.table.GetItemCount()} of {len(ids)} parts  ·  "
                            "Select one or more rows to fill gaps in the library. Board files stay unchanged.")
        self._selection()
        self.Layout()

    def _select_all(self, event):
        self.table.Freeze()
        try:
            for row in range(self.table.GetItemCount()):
                self.table.Select(row)
        finally:
            self.table.Thaw()
        self._selection()

    def _selected(self):
        row = self.table.GetFirstSelected()
        while row != -1:
            yield self.table.GetItemText(row)
            row = self.table.GetNextSelected(row)

    def _selection(self, event=None):
        if event and self.table.IsFrozen():
            return
        ids = list(self._selected())
        single = len(ids) == 1
        missing = [self.parts.get(part, PartFiles()).missing() for part in ids]
        need_step = any("STEP" in items for items in missing)
        for button, enabled in zip(self.actions, (any(missing), need_step, single and need_step,
                                                  single and not need_step, single)):
            button.Enable(bool(enabled))

    def _reload(self):
        try:
            self.parts = inventory(self.manager)
            self._refresh()
        except Exception as exc:
            wx.MessageBox(str(exc), "Cannot refresh library", wx.OK | wx.ICON_ERROR, self)

    def _step(self, event):
        self._batch(event, True)

    def _batch(self, event, step_only=False):
        from .dialog_bom import BomImportDialog
        entries = []
        for part in self._selected():
            missing = self.parts.get(part, PartFiles()).missing()
            if missing and (not step_only or "STEP" in missing):
                entries.append(BomEntry(part, designators=self.refs.get(part, []),
                                        comment=", ".join(missing)))
        if not entries:
            return
        parsed = BomParseResult(entries, "LCSC", len(entries), 0)
        with BomImportDialog(self, parsed, self.api, self.manager,
                             default_options=(not step_only, not step_only, True),
                             source_name="Selected parts", missing_only=True,
                             step_only=step_only) as dialog:
            dialog.ShowModal()
            self.imported_parts.extend(dialog.imported_parts)
        self._reload()

    def _local(self, event):
        part = next(self._selected())
        packages = self.parts.get(part, PartFiles()).footprints
        if len(packages) > 1:
            with wx.SingleChoiceDialog(self, "Choose a footprint to link", part, packages) as pick:
                if pick.ShowModal() != wx.ID_OK:
                    return
                package = pick.GetStringSelection()
        else:
            package = packages[0] if packages else "Unknown"
        with wx.FileDialog(self, f"Add STEP for {part}", wildcard="STEP files|*.step;*.stp;*.STEP;*.STP",
                           style=wx.FD_OPEN | wx.FD_FILE_MUST_EXIST) as pick:
            if pick.ShowModal() != wx.ID_OK:
                return
            source = pick.GetPath()
        try:
            result = self.manager.import_component(
                {}, {"lcsc_id": part, "package": package}, False, False, True,
                missing_only=True, formats=("step",), local_step=source)
            lines = ["STEP saved." if result["success"] else "No files changed."]
            lines.extend(result["errors"] + result["warnings"] + result["notifications"])
            wx.MessageBox("\n".join(lines), part, wx.OK, self)
        except Exception as exc:
            wx.MessageBox(str(exc), part, wx.OK | wx.ICON_ERROR, self)
        self._reload()

    def _export(self, event):
        part = next(self._selected())
        with wx.FileDialog(self, "Save a copy of the STEP model", defaultFile=part + ".step",
                           wildcard="STEP files|*.step", style=wx.FD_SAVE | wx.FD_OVERWRITE_PROMPT) as pick:
            if pick.ShowModal() == wx.ID_OK:
                try:
                    source = self.manager.model_3d_path / (part + ".step")
                    target = Path(pick.GetPath())
                    if source.resolve() != target.resolve():
                        publish([(source, target)])
                except OSError as exc:
                    wx.MessageBox(str(exc), part, wx.OK | wx.ICON_ERROR, self)

    def _lookup(self, event):
        if self.table.GetSelectedItemCount() == 1:
            self.selected = next(self._selected())
            self.EndModal(wx.ID_OK)
