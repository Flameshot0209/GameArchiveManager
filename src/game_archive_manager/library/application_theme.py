"""Shared production palette; specialized view styles retain precedence."""
from PySide6.QtGui import QColor, QPalette

NAVY_STYLE = """
QTabWidget::pane { background: #151F2C; border: 1px solid #344960; }
QTabBar::tab { background: #223044; color: #DFEAF8; border: 1px solid #344960; }
QTabBar::tab:selected { background: #293A52; color: #FFFFFF; }
QTableView, QTreeView, QListView, QTextEdit, QPlainTextEdit {
    background: #1B2636; alternate-background-color: #223044;
    color: #DFEAF8; border: 1px solid #344960; gridline-color: #344960;
    selection-background-color: #1D579D; selection-color: #FFFFFF;
}
QHeaderView::section { background: #293A52; color: #DFEAF8; border: 1px solid #344960; }
QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox {
    background: #25334A; color: #EFF4FD; border: 1px solid #466080;
    selection-background-color: #1D579D; border-radius: 4px;
}
QMenu { background: #1B2636; color: #DFEAF8; border: 1px solid #466080; }
QMenu::item:selected { background: #1D579D; }
QMenu::item:disabled { color: #8994A6; }
QLineEdit:disabled, QComboBox:disabled { background: #223044; color: #8994A6; }
QToolTip { background: #25334A; color: #EFF4FD; border: 1px solid #466080; }
"""

def apply_application_theme(window):
    palette = window.palette()
    colors = {"Window":"#151F2C", "WindowText":"#DFEAF8", "Base":"#1B2636",
              "AlternateBase":"#223044", "Text":"#DFEAF8",
              "Button":"#263C58", "ButtonText":"#DFEAF8",
              "Highlight":"#1D579D", "HighlightedText":"#FFFFFF"}
    for role, color in colors.items():
        palette.setColor(QPalette.ColorRole[role], QColor(color))
    for role in ("WindowText", "Text", "ButtonText"):
        palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole[role], QColor("#8994A6"))
    window.setPalette(palette)
    window.setStyleSheet(window.styleSheet() + NAVY_STYLE)
