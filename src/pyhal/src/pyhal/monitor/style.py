"""
The HAL monitor's look: its colours, its stylesheet, its icons and the CERN logo.

The values are copied from PyPTS's GUI (`pypts/hmi/gui/palette.py`, the Light palette, and
`styles.py`), so the monitor looks like the main application - copied, not imported, because
`pyhal` never imports `pypts`. The monitor is always light (user decision 2026-11-23), so there
is one palette only. A change to the main GUI's look is not followed here on its own.
"""

from pathlib import Path

from PySide6.QtCore import QByteArray, Qt
from PySide6.QtGui import QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer

# --- the palette (PyPTS's Light) --------------------------------------------------------

BRAND = "#0033A0"
BRAND_ACCENT = "#005BAC"
WINDOW = "#f5f7fa"
MENU_BACKGROUND = "#ffffff"
TOOLBAR_BACKGROUND = "#F8FAFC"
PANEL_BACKGROUND = "#F0F4FA"
LOG_BACKGROUND = "#f5f5f5"
TEXT = "#1a1a2e"
TEXT_MUTED = "#718096"
SECTION_LABEL = "#94a3b8"
LOG_TEXT_MUTED = "#555555"
BORDER = "#e2e8f0"
BUTTON_BORDER = "#B3CFF0"
MENU_HIGHLIGHT = "#E3ECF9"
TOOLBUTTON = "#424242"
TOOLBUTTON_DISABLED = "#BDBDBD"
SCROLL_TRACK = "#edf2f7"
SCROLL_HANDLE = "#b7c7db"
SCROLL_HANDLE_HOVER = "#90a9c9"
DANGER = "#CC0000"

#: The level colours of the log panel, as PyPTS's LOG_LEVEL_COLORS.
LOG_LEVEL_COLORS: dict[str, str] = {
    "INFO": "#6abf69",
    "DEBUG": "#6897bb",
    "WARNING": "#FFCC80",
    "WARN": "#FFCC80",
    "ERROR": "#F28B82",
    "CRITICAL": "#ff7c9c",
}

#: The HAL's state, in the status line: running, busy, not reachable.
GREEN = "#2e9e44"
AMBER = "#d08a00"
GREY = "#8a8a8a"
RED = "#e03030"

#: The bar on top of a device box, by the device's state (`status.devices[].state`). A state
#: not listed, and every box while no HAL answers, is grey.
STATE_COLOURS: dict[str, str] = {
    "open": GREEN,
    "failed": RED,
    "configured": GREY,
}

#: One colour per device family (`device_types.DEVICE_TYPE_NAMES`): the box's type chip and
#: frame. No pure red or green, so a family is never read as a state.
FAMILY_COLOURS: dict[str, str] = {
    "PSU": "#e8833a",
    "DMM": "#3b7dd8",
    "Scope": "#8e5bd0",
    "Load": "#1a9e9e",
    "SSH": "#4a5a78",
    "Other": "#b08850",
}

#: A family the table above does not know (a newer HAL's).
UNKNOWN_FAMILY_COLOUR = "#8a8a8a"

#: The Stop HAL button's icon: a red X.
STOP_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 16 16"'
    ' fill="none" stroke="#CC0000" stroke-width="2.4" stroke-linecap="round">'
    '<path d="M3.5 3.5l9 9M12.5 3.5l-9 9"/>'
    "</svg>"
)

#: The Open all devices button's icon: a plug, pushed in.
OPEN_ALL_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 16 16"'
    ' fill="none" stroke="#2e9e44" stroke-width="1.4" stroke-linecap="round"'
    ' stroke-linejoin="round">'
    '<path d="M5 2v3M9 2v3M3.5 5h7v2.5a3.5 3.5 0 0 1-7 0z"/>'
    '<path d="M7 11v3M12.5 10.5v4M10.5 12.5h4"/>'
    "</svg>"
)

#: The Close all devices button's icon: a plug pulled out.
CLOSE_ALL_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 16 16"'
    ' fill="none" stroke="#424242" stroke-width="1.4" stroke-linecap="round"'
    ' stroke-linejoin="round">'
    '<path d="M5 2v3M9 2v3M3.5 5h7v2.5a3.5 3.5 0 0 1-7 0z"/>'
    '<path d="M7 11v3"/>'
    "</svg>"
)

#: The log's pin icon, as PyPTS's: outlined while the log is shown, filled ({fill}) once
#: pinned down.
PIN_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 16 16"'
    ' fill="none" stroke="{color}" stroke-width="1.4" stroke-linecap="round"'
    ' stroke-linejoin="round">'
    '<path d="M5 1.5h6"/>'
    '<path d="M6.5 1.5v4.5L4 9.5h8L9.5 6V1.5" fill="{fill}"/>'
    '<path d="M8 9.5v5"/>'
    "</svg>"
)

#: Where the monitor's pictures are.
IMAGES = Path(__file__).resolve().parent / "images"


def family_colour(device_type: str) -> str:
    """The colour of a device family."""
    return FAMILY_COLOURS.get(device_type, UNKNOWN_FAMILY_COLOUR)


def state_colour(state: str) -> str:
    """The colour of a device's state bar."""
    return STATE_COLOURS.get(state, GREY)


def svg_icon(svg: str, size: int = 16) -> QIcon:
    """An icon drawn from SVG text."""
    renderer = QSvgRenderer(QByteArray(svg.encode()))
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    renderer.render(painter)
    painter.end()
    return QIcon(pixmap)


def load_cern_logo() -> QPixmap | None:
    """The CERN logo, or None when its file cannot be read."""
    pixmap = QPixmap(str(IMAGES / "CERN_Logo.png"))
    if pixmap.isNull():
        return None
    return pixmap


#: The window's stylesheet: the parts of PyPTS's that the monitor's widgets use.
STYLESHEET = f"""
QMainWindow, QDialog {{
    background-color: {WINDOW};
    color: {TEXT};
}}
QMenuBar {{
    background-color: {MENU_BACKGROUND};
    color: {TEXT};
    border-bottom: 1px solid {BORDER};
    padding: 2px 0;
}}
QMenuBar::item {{
    padding: 5px 12px;
}}
QMenuBar::item:selected {{
    background-color: {MENU_HIGHLIGHT};
    color: {BRAND};
}}
QMenuBar::item:disabled {{
    color: {TOOLBUTTON_DISABLED};
}}
QMenu {{
    background-color: {MENU_BACKGROUND};
    color: {TEXT};
    border: 1px solid {BORDER};
    border-radius: 6px;
    padding: 4px 0;
}}
QMenu::item {{
    padding: 5px 20px;
}}
QMenu::item:selected {{
    background-color: {MENU_HIGHLIGHT};
    color: {BRAND};
}}
QMenu::item:disabled {{
    color: {TOOLBUTTON_DISABLED};
}}
QToolBar {{
    background-color: {TOOLBAR_BACKGROUND};
    border-bottom: 1px solid {BORDER};
    padding: 4px 10px;
    spacing: 4px;
}}
QToolBar QToolButton {{
    border: none;
    border-radius: 6px;
    padding: 2px 8px;
    font-size: 10px;
    color: {TOOLBUTTON};
}}
QToolBar QToolButton:hover {{
    background-color: {MENU_HIGHLIGHT};
    color: {BRAND};
}}
QToolBar QToolButton:disabled {{
    color: {TOOLBUTTON_DISABLED};
}}
QLabel#engineeringBanner {{
    font-size: 13px;
    font-weight: 600;
    color: {DANGER};
    padding-right: 12px;
}}
QWidget#statusLine {{
    background-color: {PANEL_BACKGROUND};
    border-bottom: 1px solid {BORDER};
}}
QWidget#statusLine QLabel {{
    color: {TEXT_MUTED};
}}
QLabel#sectionLabel {{
    font-size: 10px;
    padding-left: 9px;
    font-weight: 600;
    color: {SECTION_LABEL};
    letter-spacing: 0.08em;
}}
QScrollArea#deviceArea {{
    background-color: {WINDOW};
    border: none;
}}
QFrame#deviceBox {{
    background-color: rgba(255, 255, 255, 215);
    border-radius: 6px;
}}
QLabel#deviceName {{
    font-weight: 600;
    color: {TEXT};
}}
QLabel#deviceState {{
    color: {TEXT_MUTED};
}}
QLabel#deviceError {{
    color: {RED};
}}
QLabel#familyChip {{
    color: #ffffff;
    border-radius: 7px;
    padding: 1px 8px;
    font-size: 10px;
    font-weight: 600;
}}
QPlainTextEdit#logPanel {{
    background-color: {LOG_BACKGROUND};
    border: 1px solid {BORDER};
    border-radius: 4px;
}}
QPushButton#logLevelButton {{
    background-color: transparent;
    color: {TEXT_MUTED};
    border: 1px solid {BUTTON_BORDER};
    border-radius: 8px;
    padding: 1px 8px;
    font-size: 10px;
    font-weight: 600;
}}
QPushButton#logLevelButton:hover {{
    border: 1px solid {BRAND_ACCENT};
}}
QPushButton#logLevelButton[level="DEBUG"]:checked {{
    background-color: {LOG_LEVEL_COLORS["DEBUG"]};
    border: 1px solid {LOG_LEVEL_COLORS["DEBUG"]};
    color: {TEXT};
}}
QPushButton#logLevelButton[level="INFO"]:checked {{
    background-color: {LOG_LEVEL_COLORS["INFO"]};
    border: 1px solid {LOG_LEVEL_COLORS["INFO"]};
    color: {TEXT};
}}
QPushButton#logLevelButton[level="WARNING"]:checked {{
    background-color: {LOG_LEVEL_COLORS["WARNING"]};
    border: 1px solid {LOG_LEVEL_COLORS["WARNING"]};
    color: {TEXT};
}}
QPushButton#logLevelButton[level="ERROR"]:checked {{
    background-color: {LOG_LEVEL_COLORS["ERROR"]};
    border: 1px solid {LOG_LEVEL_COLORS["ERROR"]};
    color: {TEXT};
}}
QPushButton#logPinButton {{
    background-color: transparent;
    border: 1px solid transparent;
    border-radius: 4px;
    padding: 1px 3px;
}}
QPushButton#logPinButton:hover {{
    border: 1px solid {BRAND_ACCENT};
}}
QScrollBar:vertical, QScrollBar:horizontal {{
    background: {SCROLL_TRACK};
    border: none;
    margin: 0;
}}
QScrollBar:vertical {{
    width: 10px;
}}
QScrollBar:horizontal {{
    height: 10px;
}}
QScrollBar::handle:vertical, QScrollBar::handle:horizontal {{
    background: {SCROLL_HANDLE};
    border-radius: 4px;
    min-height: 24px;
    min-width: 24px;
}}
QScrollBar::handle:hover {{
    background: {SCROLL_HANDLE_HOVER};
}}
QScrollBar::add-line, QScrollBar::sub-line {{
    width: 0;
    height: 0;
}}
QScrollBar::add-page, QScrollBar::sub-page {{
    background: none;
}}
QSplitter::handle {{
    background-color: {BORDER};
}}
QSplitter::handle:vertical {{
    height: 4px;
}}
"""
