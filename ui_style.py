"""Theme tokens shared by MyGeoPDF windows; never style the QGIS application."""
from pathlib import Path

from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtGui import QIcon, QPalette, QPixmap
from qgis.PyQt.QtWidgets import QApplication


# Restrained navigation palette. Interface accents stay distinct from map markers.
DARK={
    "canvas":"#1b1e1a","panel":"#242821","field":"#30362b","stripe":"#293025",
    "text":"#eef0e5","muted":"#c0c6b7","edge":"#6b735f","hover":"#414936",
    "pressed":"#2d3629","disabled":"#2d312a","dim":"#a8aea1","accent":"#ced5a7",
    "primary":"#4b5b34","primary_hover":"#53663a","primary_down":"#3d4b2b",
    "selection":"#435536","ring":"#e4c777","success":"#b9d6a5","danger":"#efa99b",
    "tool_active":"#cbd6ad","tool_ink":"#222a1d",
}
LIGHT={
    "canvas":"#e8eae1","panel":"#f6f7f0","field":"#edf0e5","stripe":"#ecefe4",
    "text":"#24291f","muted":"#525b49","edge":"#7c8570","hover":"#dee4d3",
    "pressed":"#d4dcc7","disabled":"#dfe3d8","dim":"#555f51","accent":"#3d542d",
    "primary":"#455731","primary_hover":"#3d4f29","primary_down":"#334324",
    "selection":"#435536","ring":"#765105","success":"#3b6130","danger":"#8b3930",
    "tool_active":"#435536","tool_ink":"#ffffff",
}
STYLES="""
QWidget#myGeoCentral, QDialog#myGeoReview, QDialog#myGeoExportResult {{
    background: {canvas}; color: {text};
}}
QWidget[geoRole="panel"] {{
    background: {panel}; border: 1px solid {edge}; border-radius: 4px;
}}
QLabel {{ color: {text}; }}
QLabel[geoRole="muted"] {{ color: {muted}; }}
QLabel[geoRole="accent"] {{ color: {accent}; }}
QLabel[geoState="ready"] {{ color: {success}; font-weight: bold; }}
QLabel[geoState="blocked"] {{ color: {danger}; font-weight: bold; }}
QLabel[geoState="warning"] {{ color: {ring}; font-weight: bold; }}
QLabel[geoState="pending"] {{ color: {text}; font-weight: bold; }}

QPushButton {{
    background: {field}; color: {text};
    border: 2px solid {edge}; border-radius: 4px;
    padding: 5px 11px; min-height: 22px; font-weight: bold;
}}
QPushButton:hover {{ background: {hover}; }}
QPushButton:pressed, QPushButton:checked {{ background: {pressed}; }}
QPushButton[geoRole="primary"] {{
    background: {primary}; color: #ffffff; border-color: {primary};
}}
QPushButton[geoRole="primary"]:hover {{ background: {primary_hover}; border-color: {primary_hover}; }}
QPushButton[geoRole="primary"]:pressed {{ background: {primary_down}; border-color: {primary_down}; }}
QPushButton:focus, QPushButton[geoRole="primary"]:focus {{ border-color: {ring}; }}
QPushButton:disabled, QPushButton[geoRole="primary"]:disabled {{
    background: {disabled}; color: {dim}; border-color: {edge};
}}
QToolButton#myGeoDetails {{
    background: transparent; color: {accent}; border: 1px solid transparent;
    border-radius: 4px; padding: 2px 5px; min-height: 17px;
}}
QToolButton#myGeoDetails:hover {{ text-decoration: underline; }}
QToolButton#myGeoDetails:focus {{ border-color: {ring}; }}

QWidget#myGeoMapTools {{ background: {panel}; border-radius: 6px; }}
QWidget[geoRole="toolGroup"] {{
    background: {canvas}; border: 1px solid {edge}; border-radius: 6px;
}}
QToolButton[geoRole="mapTool"] {{
    background: transparent; color: {text}; border: 1px solid transparent;
    border-radius: 4px; padding: 3px 7px; font-weight: 600;
}}
QToolButton[geoRole="mapTool"]:hover {{ background: {hover}; }}
QToolButton[geoRole="mapTool"]:checked, QToolButton[geoRole="mapTool"]:checked:hover {{
    background: {tool_active}; color: {tool_ink};
}}
QToolButton[geoRole="mapTool"]:pressed {{ border-color: {edge}; }}
QToolButton[geoRole="mapTool"]:focus, QToolButton[geoRole="mapTool"]:checked:focus {{
    border-color: {ring};
}}
QToolButton#myGeoZoomPercent {{ color: {muted}; font-weight: 600; }}

QWidget#exportCropOptions {{
    background: {canvas}; border: 1px solid {edge}; border-radius: 6px;
}}
QLabel#exportCropTitle {{ color: {accent}; font-weight: 700; }}
QCheckBox[geoRole="cropOption"] {{
    background: {field}; padding: 4px 8px; spacing: 7px;
    border: 1px solid transparent; border-radius: 4px; min-height: 19px;
}}
QCheckBox[geoRole="cropOption"]:hover {{ background: {hover}; }}
QCheckBox[geoRole="cropOption"]:checked {{ background: {pressed}; border-color: {edge}; }}
QCheckBox[geoRole="cropOption"]:focus {{ border-color: {ring}; }}
QCheckBox[geoRole="cropOption"]::indicator {{
    width: 14px; height: 14px; border-radius: 3px;
    border: 1px solid {edge}; background: {canvas};
}}
QCheckBox[geoRole="cropOption"]::indicator:checked {{
    border-color: {primary}; background: {primary}; image: url("{crop_check_icon}");
}}

QComboBox, QLineEdit {{
    color: {text}; background: {field}; border: 1px solid {edge};
    border-radius: 3px; padding: 5px 8px; min-height: 19px;
    selection-background-color: {selection}; selection-color: #ffffff;
}}
QComboBox:focus, QLineEdit:focus {{ border-color: {ring}; }}
QComboBox QAbstractItemView {{
    color: {text}; background: {panel};
    selection-background-color: {selection}; selection-color: #ffffff;
}}
QCheckBox {{ color: {text}; spacing: 7px; }}
QMenu {{
    background: {panel}; color: {text}; border: 1px solid {edge};
    padding: 3px;
}}
QMenu::item {{ padding: 5px 12px; }}
QMenu::item:selected {{ background: {selection}; color: #ffffff; }}
QMenu::item:disabled {{ color: {dim}; }}
QToolTip {{
    background: {panel}; color: {text}; border: 1px solid {edge};
    padding: 4px;
}}
QCheckBox:disabled {{ color: {dim}; }}

QTableWidget {{
    color: {text}; background: {panel}; alternate-background-color: {stripe};
    border: 1px solid {edge}; gridline-color: {edge};
    selection-background-color: {selection}; selection-color: #ffffff;
}}
QHeaderView {{ background: {field}; }}
QHeaderView::section, QTableCornerButton::section {{
    background: {field}; color: {text}; border: 0;
    border-bottom: 1px solid {edge}; border-right: 1px solid {edge};
    padding: 5px 5px; font-weight: bold;
}}
QScrollBar:horizontal {{
    background: {canvas}; border: none; height: 12px; margin: 1px;
}}
QScrollBar:vertical {{
    background: {canvas}; border: none; width: 12px; margin: 1px;
}}
QScrollBar::handle:horizontal, QScrollBar::handle:vertical {{
    background: {edge}; border-radius: 3px; min-width: 24px; min-height: 24px;
}}
QScrollBar::handle:horizontal:hover, QScrollBar::handle:vertical:hover {{
    background: {muted};
}}
QScrollBar::add-line, QScrollBar::sub-line {{
    width: 0; height: 0; background: transparent; border: none;
}}
QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}
QGraphicsView[geoRole="map"] {{ background: {panel}; border: 1px solid {edge}; }}
QSplitter::handle:horizontal {{ background: {canvas}; width: 8px; }}
QSplitter::handle:horizontal:hover {{ background: {accent}; }}

QGroupBox#myGeoResult {{
    background: {panel}; color: {text}; border: 1px solid {edge};
    border-radius: 4px; margin-top: 11px; padding-top: 7px; font-weight: bold;
}}
QGroupBox#myGeoResult::title {{
    background: {canvas}; subcontrol-origin: margin; left: 12px; padding: 0 5px;
}}
QProgressBar {{
    background: {field}; border: 1px solid {edge}; border-radius: 3px; text-align: center;
}}
QProgressBar::chunk {{ background: {primary}; border-radius: 3px; }}
QStatusBar {{ background: {canvas}; color: {muted}; }}
"""


def theme_tokens(dark=None):
    if dark is None:
        dark=QApplication.palette().color(QPalette.ColorRole.Window).lightness()<128
    return DARK if dark else LIGHT


def style_window(widget,*,dark=None):
    check_icon=(Path(__file__).resolve().parent/"icons"/"check.svg").as_posix()
    widget.setStyleSheet(STYLES.format(**theme_tokens(dark),crop_check_icon=check_icon))


_TOOL_PATHS={
    "hand":"M7 11.5V6a1.25 1.25 0 0 1 2.5 0v3.2m0 0V3.7a1.25 1.25 0 0 1 2.5 0v5.5m0 0V5a1.25 1.25 0 0 1 2.5 0v4.7m0 0V7.4a1.25 1.25 0 0 1 2.5 0v5.7a5.2 5.2 0 0 1-5.2 5.2h-1.7a4.8 4.8 0 0 1-4-2.2l-2.7-4.3a1.4 1.4 0 0 1 2.1-1.7l1.5 1.5",
    "area":"M3 7V3h4m6 0h4v4m0 6v4h-4m-6 0H3v-4M7 10h6m-3-3v6",
    "plus":"M4.5 10h11m-5.5-5.5v11",
    "minus":"M4.5 10h11",
    "whole":"M3 7V3h4m6 0h4v4m0 6v4h-4m-6 0H3v-4M7 7h6v6H7Z",
}


def map_tool_icon(name):
    """Rasterize the small vector glyphs at each common display scale."""
    theme=theme_tokens()
    icon=QIcon()
    for state,color in ((QIcon.State.Off,theme["text"]),(QIcon.State.On,theme["tool_ink"])):
        for scale in (1,2,3):
            size=16*scale
            svg=(f'<svg xmlns="http://www.w3.org/2000/svg" width="{size}" height="{size}" '
                 f'viewBox="0 0 20 20"><path d="{_TOOL_PATHS[name]}" fill="none" '
                 f'stroke="{color}" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/></svg>')
            pix=QPixmap()
            if pix.loadFromData(svg.encode(),"SVG"):
                pix.setDevicePixelRatio(scale)
                icon.addPixmap(pix,QIcon.Mode.Normal,state)
    return icon


def role(widget,name):
    widget.setProperty("geoRole",name)
    if name in ("panel","toolGroup"):
        widget.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
    return widget


def result_state(widget,state):
    if widget.property("geoState")!=state:
        widget.setProperty("geoState",state)
        widget.style().unpolish(widget)
        widget.style().polish(widget)
        widget.update()
