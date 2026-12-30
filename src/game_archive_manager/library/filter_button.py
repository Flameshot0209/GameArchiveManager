"""Qt presentation for shared library filters."""
from PySide6.QtCore import Signal
from PySide6.QtWidgets import (QPushButton, QDialog, QDialogButtonBox, QCheckBox,
    QVBoxLayout, QScrollArea, QWidget, QGroupBox)
from .library_filters import facets, UNASSIGNED

class FilterButton(QPushButton):
    changed = Signal()
    def __init__(self, parent=None):
        super().__init__("Filters", parent)
        self.setObjectName("libraryFilters")
        self.selected = {}
        self.options = {}
        self.clicked.connect(self._edit_filters)
    def set_options(self, options):
        self.options = {group: set(values) for group, values in options.items()}
        self._update_label()
    def set_records(self, records, *, editor=False):
        options = {}
        for record in records:
            for group, vals in facets(record, editor=editor).items():
                options.setdefault(group, set()).update(vals)
        if not editor:
            options.setdefault("Archive status", set()).update(("Verified","Not verified","Downloading"))
        options.setdefault("Collections", set()).add(UNASSIGNED)
        self.set_options(options)
    def _update_label(self):
        count = sum(len(values) for values in self.selected.values())
        self.setText(f"Filters ({count})" if count else "Filters")
    def _edit_filters(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("Filters")
        dialog.resize(440, 530)
        layout = QVBoxLayout(dialog)
        scroll = QScrollArea(dialog)
        scroll.setWidgetResizable(True)
        content = QWidget(scroll)
        groups = QVBoxLayout(content)
        boxes = {}
        for group in dict.fromkeys([*self.options, *self.selected]):
            panel = QGroupBox(group, content)
            choices = QVBoxLayout(panel)
            for option in sorted(self.options.get(group,set()) | self.selected.get(group,set()), key=str.casefold):
                box = QCheckBox("Unassigned games" if option == UNASSIGNED else option, panel)
                box.setChecked(option in self.selected.get(group,set()))
                choices.addWidget(box)
                boxes[group, option] = box
            groups.addWidget(panel)
        groups.addStretch()
        scroll.setWidget(content)
        layout.addWidget(scroll)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel, dialog)
        apply = buttons.addButton("Apply Filters", QDialogButtonBox.ButtonRole.AcceptRole)
        apply.setDefault(True)
        clear = buttons.addButton("Clear Filters", QDialogButtonBox.ButtonRole.ResetRole)
        clear.clicked.connect(lambda: [box.setChecked(False) for box in boxes.values()])
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            selected = {}
            for (group, option), box in boxes.items():
                if box.isChecked():
                    selected.setdefault(group,set()).add(option)
            if selected != {g:v for g,v in self.selected.items() if v}:
                self.selected = selected
                self._update_label()
                self.changed.emit()
        dialog.deleteLater()
    def choose(self, group, value, checked):
        choices = self.selected.setdefault(group,set())
        if checked:
            choices.add(value)
        else:
            choices.discard(value)
        self._update_label()
        self.changed.emit()
    def clear_all(self):
        self.selected.clear()
        self._update_label()
        self.changed.emit()
