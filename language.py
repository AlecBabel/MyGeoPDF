"""Plugin-local language switching; QGIS and editable coordinate values stay untouched."""
import re
from functools import lru_cache
from pathlib import Path

from qgis.PyQt.QtCore import QLocale, QSettings, QSignalBlocker, Qt
from qgis.PyQt import QtWidgets as qt

_KEY="MyGeoPDF/uiLanguage"
_language="en"
LANGUAGES=(("en","EN","English"),("fr","FR","Français"),("de","DE","Deutsch"),
           ("it","IT","Italiano"),("pl","PL","Polski"),("uk","UA","Українська"))
_SUPPORTED={code for code,_,_ in LANGUAGES}
_FILES={"en":"english.txt","fr":"french.txt","de":"german.txt","it":"italian.txt","pl":"polish.txt"}


@lru_cache(maxsize=len(_FILES))
def catalog(code):
    lines=Path(__file__).with_name(_FILES[code]).read_text(encoding="utf-8").splitlines()
    return dict(line.split(" => ",1) for line in lines if line.strip())


_EN=catalog("en")
_CYR=re.compile("[А-Яа-яІіЇїЄєҐґ]")
_FRAGMENTS=re.compile(r"(?<![\w])(?:"+"|".join(re.escape(s) for s in sorted(_EN,key=len,reverse=True))+r")(?![\w])")


def language():
    return _language


def system_language():
    system=QLocale.system()
    preferred=system.uiLanguages()
    # Prefer the system display language to its number/date locale.
    tag=preferred[0] if preferred else system.name()
    code=re.split(r"[_-]",tag,maxsplit=1)[0].lower()
    return code if code in _SUPPORTED else "en"


def load_language():
    global _language
    saved=QSettings().value(_KEY)
    _language=saved if isinstance(saved,str) and saved in _SUPPORTED else system_language()
    return _language


def change_language(value):
    global _language
    _language=value if value in _SUPPORTED else "en"
    QSettings().setValue(_KEY,_language)


def tr(text,code=None):
    code=code or _language
    if code=="uk" or not _CYR.search(text):
        return text
    # Paths are data, not copy; protect absolute paths and paths in status/errors.
    if re.match(r"^(?:[A-Za-z]:[\\/]|/|\\\\)",text):
        return text
    messages=catalog(code)
    if text in messages:
        return messages[text]
    # Phrase matching covers composed diagnostics without changing their numeric values.
    prefix=re.match(r"^([^:\n]+:[ \t]*)(?=(?:[A-Za-z]:[\\/]|/|\\\\))",text)
    if prefix:
        return tr(prefix[1].strip(),code)+" "+text[prefix.end():]
    result=_FRAGMENTS.sub(lambda m:messages.get(m[0],_EN[m[0]]),text)
    return re.sub(r"(?<=\d),(?=\d+ m\b)",".",result) if code=="en" else result


def system_text(text):
    return tr(text,"en")


_ROLE=int(Qt.ItemDataRole.UserRole)+29


class Captions:
    def _remember(self,part,text):
        sources=self.__dict__.setdefault("_ui_sources",{})
        sources[part]=text
        getattr(super(),"set"+part)(tr(text))

    def setText(self,text): self._remember("Text",text)
    def setToolTip(self,text): self._remember("ToolTip",text)
    def setAccessibleName(self,text): self._remember("AccessibleName",text)
    def setAccessibleDescription(self,text): self._remember("AccessibleDescription",text)
    def setWindowTitle(self,text): self._remember("WindowTitle",text)
    def setTitle(self,text): self._remember("Title",text)

    def retranslate(self):
        for part,text in getattr(self,"_ui_sources",{}).items():
            getattr(super(),"set"+part)(tr(text))


class TextConstructor(Captions):
    _part="Text"

    def __init__(self,*args,**kwargs):
        if args and isinstance(args[0],str):
            text=args[0]
            super().__init__(tr(text),*args[1:],**kwargs)
            self.__dict__.setdefault("_ui_sources",{})[self._part]=text
        else:
            super().__init__(*args,**kwargs)


class QLabel(TextConstructor,qt.QLabel): pass
class QPushButton(TextConstructor,qt.QPushButton): pass
class QToolButton(TextConstructor,qt.QToolButton): pass
class QCheckBox(TextConstructor,qt.QCheckBox): pass
class QGroupBox(TextConstructor,qt.QGroupBox): _part="Title"
class QWidget(Captions,qt.QWidget): pass
class QGraphicsView(Captions,qt.QGraphicsView): pass
class QProgressBar(Captions,qt.QProgressBar): pass


class QStatusBar(qt.QStatusBar):
    source_message=""
    def showMessage(self,message,timeout=0):
        self.source_message=message
        super().showMessage(system_text(message),timeout)

    def retranslate(self):
        if self.currentMessage():
            super().showMessage(system_text(self.source_message))


class QComboBox(Captions,qt.QComboBox):
    def addItem(self,text,userData=None):
        self.insertItem(self.count(),text,userData)

    def insertItem(self,index,text,userData=None):
        super().insertItem(index,tr(text),userData)
        self.setItemData(index,text,_ROLE)

    def setItemData(self,index,value,role=Qt.ItemDataRole.UserRole):
        if role==Qt.ItemDataRole.ToolTipRole and isinstance(value,str):
            super().setItemData(index,value,_ROLE+1)
            value=tr(value)
        super().setItemData(index,value,role)

    def retranslate(self):
        super().retranslate()
        with QSignalBlocker(self):
            for i in range(self.count()):
                text=self.itemData(i,_ROLE)
                if text is not None:
                    self.setItemText(i,tr(text))
                tip=self.itemData(i,_ROLE+1)
                if tip is not None:
                    super().setItemData(i,tr(tip),Qt.ItemDataRole.ToolTipRole)


class QTableWidget(Captions,qt.QTableWidget):
    def setHorizontalHeaderLabels(self,labels):
        self.header_sources=tuple(labels)
        super().setHorizontalHeaderLabels([tr(x) for x in labels])

    def setItem(self,row,column,item):
        if column!=3:
            item.setData(_ROLE,(item.text(),item.toolTip()))
            item.setText(tr(item.text()))
            item.setToolTip(tr(item.toolTip()))
        super().setItem(row,column,item)

    def retranslate(self):
        super().retranslate()
        with QSignalBlocker(self):
            self.setHorizontalHeaderLabels(self.header_sources)
            for row in range(self.rowCount()):
                for col in range(self.columnCount()):
                    item=self.item(row,col)
                    data=item.data(_ROLE) if item else None
                    if data is not None:
                        item.setText(tr(data[0]))
                        item.setToolTip(tr(data[1]))


def refresh_language(root):
    for widget in (root,*root.findChildren(qt.QWidget)):
        if hasattr(widget,"retranslate"):
            widget.retranslate()
