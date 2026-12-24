"""Colours and the Qt style sheet (supern0va's dark layout A, plus a few undev additions)."""
BG, PANEL, PANEL2, BORDER, ROWLINE = "#0F1217", "#151A21", "#1A2029", "#252C36", "#1E252E"
TEXT, MUTED, ACCENT, OK, WARN, DANGER = "#E6E9EE", "#AEB6C2", "#5B9DFF", "#7FD6A4", "#F2C46D", "#F2A3A3"

QSS = f"""
* {{ font-family: Inter, "Segoe UI", "SF Pro Text", Ubuntu, sans-serif; font-size: 13px; color: {TEXT}; }}
QMainWindow, QWidget#Content {{ background: {BG}; }}
QDialog {{ background: {PANEL}; }}
QFrame#WarnBox {{ background: #2E2418; border: 1px solid #5C4A22; border-radius: 8px; }}
QFrame#WarnBox QLabel {{ color: #F5DFAE; background: transparent; }}
QWidget#Sidebar {{ background: {PANEL}; border-right: 1px solid {BORDER}; }}
QLabel#AppTitle {{ font-size: 16px; font-weight: 700; }}
QLabel#Version {{ margin: 0 8px; padding: 3px 8px; border-radius: 6px; background: #1E2A3D; color: {ACCENT}; font-weight: 700; font-size: 12px; }}
QLabel#PageTitle {{ font-size: 22px; font-weight: 700; }}
QLabel#Muted {{ color: {MUTED}; font-size: 12px; }}
QLabel#TileValue {{ font-size: 20px; font-weight: 700; }}
QLabel#SectionTitle {{ font-size: 15px; font-weight: 700; }}
QLabel#NavSection {{ color: #7C8796; font-size: 11px; font-weight: 700; padding: 14px 12px 4px; letter-spacing: 1px; }}
QLabel#MockTag {{ background: #3A2F17; color: {WARN}; border-radius: 5px; padding: 1px 6px; font-size: 10px; font-weight: 700; }}
QLabel#MockBanner {{ background: #2A2418; color: #F5DFAE; border: 1px solid #5C4A22; border-radius: 8px; padding: 10px 14px; }}
QLabel#Banner {{ background: #1E2A3D; color: {TEXT}; border: 1px solid #2F4466; border-radius: 8px; padding: 10px 14px; }}
QLabel#BannerWarn {{ background: #2E2418; color: #F5DFAE; border: 1px solid #5C4A22; border-radius: 8px; padding: 10px 14px; }}
QLabel#Mono {{ font-family: "JetBrains Mono", Consolas, Menlo, monospace; font-size: 12px; }}
QPushButton#Nav {{ text-align: left; padding: 0 12px; min-height: 38px; border: 0; border-radius: 8px; color: {MUTED}; background: transparent; font-size: 14px; }}
QPushButton#Nav:hover {{ background: {PANEL2}; color: {TEXT}; }}
QPushButton#Nav:checked {{ background: #222A35; color: #FFFFFF; font-weight: 600; }}
QFrame#Card {{ background: {PANEL}; border: 1px solid {BORDER}; border-radius: 10px; }}
QPushButton {{ min-height: 36px; padding: 0 14px; border-radius: 8px; border: 1px solid #343D4A; background: {PANEL2}; }}
QPushButton:hover {{ border-color: #4A5566; }}
QPushButton:disabled {{ color: #6B7380; }}
QPushButton#Primary {{ background: {ACCENT}; color: #0B1220; border: 0; font-weight: 600; }}
QPushButton#Primary:disabled {{ background: #2A3A55; color: #8A98AD; }}
QPushButton#Danger {{ color: {DANGER}; border-color: #5A2A2A; }}
QTableWidget, QTableView {{ background: {PANEL}; border: 1px solid {BORDER}; border-radius: 10px; gridline-color: {ROWLINE};
               font-family: "JetBrains Mono", Consolas, Menlo, monospace; selection-background-color: #1C2430; selection-color: {TEXT}; }}
QHeaderView::section {{ background: {PANEL}; color: {MUTED}; border: 0; border-bottom: 1px solid {BORDER}; padding: 8px 10px; font-weight: 600; }}
QTableWidget::item, QTableView::item {{ padding: 6px; border-bottom: 1px solid {ROWLINE}; }}
QLineEdit, QSpinBox, QComboBox, QPlainTextEdit, QListWidget {{ background: {BG}; border: 1px solid #343D4A; border-radius: 8px; padding: 6px 8px; }}
QLineEdit:disabled, QComboBox:disabled, QSpinBox:disabled {{ color: #6B7380; }}
QPlainTextEdit#Log {{ font-family: "JetBrains Mono", Consolas, Menlo, monospace; font-size: 12px; }}
QStatusBar {{ background: {PANEL}; color: {MUTED}; border-top: 1px solid {BORDER}; }}
QScrollArea {{ border: 0; background: transparent; }}
QScrollArea > QWidget > QWidget {{ background: transparent; }}
QCheckBox, QRadioButton {{ spacing: 8px; }}
QTabWidget::pane {{ border: 0; }}
QTabBar::tab {{ background: transparent; color: {MUTED}; padding: 8px 14px; margin-right: 4px; border-radius: 8px; font-size: 13px; }}
QTabBar::tab:selected {{ background: #222A35; color: #FFFFFF; font-weight: 600; }}
QTabBar::tab:hover {{ color: {TEXT}; }}
QProgressBar {{ background: {BG}; border: 1px solid #343D4A; border-radius: 6px; text-align: center; height: 14px; }}
QProgressBar::chunk {{ background: {ACCENT}; border-radius: 5px; }}
QScrollBar:vertical {{ background: transparent; width: 10px; margin: 2px; }}
QScrollBar:horizontal {{ background: transparent; height: 10px; margin: 2px; }}
QScrollBar::handle {{ background: #343D4A; border-radius: 4px; min-height: 30px; min-width: 30px; }}
QScrollBar::handle:hover {{ background: #4A5566; }}
QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}
QCheckBox::indicator, QRadioButton::indicator {{ width: 15px; height: 15px; border: 1px solid #4A5566; background: {BG}; }}
QCheckBox::indicator {{ border-radius: 4px; }}
QRadioButton::indicator {{ border-radius: 8px; }}
QCheckBox::indicator:checked, QRadioButton::indicator:checked {{ background: {ACCENT}; border-color: {ACCENT}; }}
QCheckBox::indicator:disabled {{ border-color: #2A313B; }}
QSpinBox::up-button, QSpinBox::down-button {{ width: 0; border: 0; }}
QComboBox::drop-down {{ border: 0; width: 22px; }}
QComboBox QAbstractItemView {{ background: {PANEL2}; border: 1px solid {BORDER}; selection-background-color: #222A35; }}
QToolTip {{ background: {PANEL2}; color: {TEXT}; border: 1px solid {BORDER}; padding: 6px; }}
"""
