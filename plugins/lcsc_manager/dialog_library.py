"""Browse local artifacts and look up an existing part for re-import."""
import wx

from .utils.ui import fit_to_screen


class LibraryDialog(wx.Dialog):
    def __init__(self, parent, parts, location):
        super().__init__(parent, title="Imported parts",
                         style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER)
        self.parts = parts
        self.selected = None
        layout = wx.BoxSizer(wx.VERTICAL)
        path = wx.StaticText(self, label=str(location), style=wx.ST_ELLIPSIZE_MIDDLE)
        path.SetToolTip(str(location))
        layout.Add(path, 0, wx.EXPAND | wx.ALL, 10)
        self.query = wx.SearchCtrl(self)
        self.query.SetDescriptiveText("Filter by LCSC number, symbol or package")
        self.query.Bind(wx.EVT_TEXT, self._refresh)
        layout.Add(self.query, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, 10)
        self.table = wx.ListCtrl(self, style=wx.LC_REPORT | wx.LC_SINGLE_SEL)
        for i, (name, width) in enumerate((
                ("LCSC", 100), ("Symbol", 215), ("Footprint package", 290), ("3D files", 120))):
            self.table.InsertColumn(i, name, width=width)
        self.table.Bind(wx.EVT_LIST_ITEM_ACTIVATED, self._lookup)
        layout.Add(self.table, 1, wx.EXPAND | wx.ALL, 10)
        buttons = wx.BoxSizer(wx.HORIZONTAL)
        self.count = wx.StaticText(self)
        buttons.Add(self.count, 1, wx.ALIGN_CENTER_VERTICAL)
        self.lookup = wx.Button(self, label="Search selected")
        self.lookup.Bind(wx.EVT_BUTTON, self._lookup)
        self.table.Bind(wx.EVT_LIST_ITEM_SELECTED, lambda e: self.lookup.Enable())
        self.table.Bind(wx.EVT_LIST_ITEM_DESELECTED, lambda e: self.lookup.Disable())
        buttons.Add(self.lookup, 0, wx.RIGHT, 8)
        buttons.Add(wx.Button(self, wx.ID_CANCEL, "Close"))
        layout.Add(buttons, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 10)
        self.SetSizer(layout)
        self._refresh()
        fit_to_screen(self, (800, 480), (530, 330))
        self.CenterOnParent()

    def _refresh(self, event=None):
        self.table.DeleteAllItems()
        self.lookup.Disable()
        query = self.query.GetValue().strip().casefold()
        for part, files in sorted(self.parts.items()):
            fields = [part, ", ".join(files.symbols), ", ".join(files.footprints),
                      ", ".join(sorted(files.models))]
            if query not in " ".join(fields).casefold():
                continue
            row = self.table.InsertItem(self.table.GetItemCount(), part)
            for column, value in enumerate(fields[1:], 1):
                self.table.SetItem(row, column, value or "—")
        self.count.SetLabel(f"{self.table.GetItemCount()} of {len(self.parts)} parts")
        self.Layout()

    def _lookup(self, event):
        row = self.table.GetFirstSelected()
        if row != -1:
            self.selected = self.table.GetItemText(row)
            self.EndModal(wx.ID_OK)
