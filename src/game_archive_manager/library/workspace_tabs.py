"""Compact Qt workspace primitives; retain existing controls and close semantics."""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QMenu, QPushButton, QTabWidget, QScrollArea, QFrame, QSizePolicy, QDialog


def compact_button(button):
    """Keep action controls at their natural size, even in a wide workspace."""
    button.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
    button.setStyleSheet("QPushButton { min-height: 0px; padding: 4px 9px; }")
    return button


class ControlMenu(QPushButton):
    """Proxy secondary operations without duplicating their handlers or authority.

    The original controls still own their enabled state, tooltips and callbacks.
    Menu entries are rebuilt at open time so stale actions cannot bypass checks.
    """
    def __init__(self, label, groups, parent=None):
        super().__init__(label, parent)
        self.setObjectName("compactActionsMenu")
        compact_button(self)
        self._groups = tuple(tuple(group) for group in groups)
        self._menu = QMenu(self)
        self.setMenu(self._menu)
        self._menu.aboutToShow.connect(self.populate)
        for group in self._groups:
            for button in group:
                button.hide()

    def populate(self):
        self._menu.clear()
        for i, group in enumerate(self._groups):
            if i:
                self._menu.addSeparator()
            for button in group:
                action = self._menu.addAction(button.text())
                action.setEnabled(button.isEnabled())
                action.setToolTip(button.toolTip())
                action.triggered.connect(lambda checked=False, b=button: b.click() if b.isEnabled() else None)


class WorkspaceTabs(QTabWidget):
    """Keep page instances alive when switching; invoke their normal close paths."""
    def __init__(self, primary, title, parent=None):
        super().__init__(parent)
        self.primary = primary
        self.setObjectName("libraryWorkspaceTabs")
        self.setDocumentMode(True)
        self.setMovable(True)
        self.setTabsClosable(True)
        self.tabBar().setUsesScrollButtons(True)
        self.tabBar().setElideMode(Qt.TextElideMode.ElideRight)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        self.addTab(primary, title)
        self.tabBar().setTabButton(0, self.tabBar().ButtonPosition.RightSide, None)
        self.tabCloseRequested.connect(self.close_index)
        self._pages = {}

    def open_page(self, page, label):
        host = self._pages.get(page)
        if host is None:
            # Scroll fallback for legacy forms at quarter-screen dimensions.
            # The primary library remains a normal, independently scrolling grid.
            page.setParent(self, Qt.WindowType.Widget)
            if isinstance(page, QDialog):
                page.setModal(False)
                page.finished.connect(lambda _result, p=page: self.forget(p))
            host = QScrollArea()
            host.setObjectName("workspacePageScroll")
            host.setFrameShape(QFrame.Shape.NoFrame)
            host.setWidgetResizable(True)
            host.setWidget(page)
            self._pages[page] = host
            self.addTab(host, label)
        self.setCurrentWidget(host)
        page.show()

    def forget(self, page):
        host = self._pages.pop(page, None)
        if host is not None:
            # Retain the page for its owner; don't destroy it during close/focus.
            index = self.indexOf(host)
            if index >= 0:
                self.removeTab(index)
            host.takeWidget()
            page.setParent(self, Qt.WindowType.Widget)
            page.hide()
            host.deleteLater()

    def close_page(self, page):
        if page is None:
            return True
        if isinstance(page, QDialog):
            # Once reparented as an embedded widget, QWidget.close() is
            # not a reliable QDialog completion signal. Explicitly finish
            # the dialog so its owner releases the review and scratch scope.
            page.reject()
        elif not page.close():
            return False
        self.forget(page)
        return True

    def close_index(self, index):
        host = self.widget(index)
        if host is self.primary:
            return
        for page, wrapper in tuple(self._pages.items()):
            if wrapper is host:
                self.close_page(page)
                break
