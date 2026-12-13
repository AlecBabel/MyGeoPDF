import os,sys,subprocess
import os,sys,subprocess
from pathlib import Path
from qgis.PyQt.QtGui import QAction,QIcon
from qgis.PyQt.QtWidgets import QMessageBox
from .language import load_language,system_text,tr
from .local_runtime import absolute_executable,find_on_absolute_path
from .local_runtime import absolute_executable,find_on_absolute_path

class GeoPDFPlugin:
    def __init__(self,iface): self.iface=iface; self.window=None; self._opening=False; self.setup_action=None
    def initGui(self):
        icon=QIcon(str(Path(__file__).with_name("icons")/"mygeopdf.svg"))
        load_language()
        self.action=QAction(icon,"MyGeoPDF",self.iface.mainWindow())
        self.refresh_language()
        self.action.triggered.connect(self.open)
        self.iface.addPluginToMenu('MyGeoPDF',self.action)
        self.iface.addToolBarIcon(self.action)
        if Path(__file__).with_name("requirements.txt").is_file():
            self.setup_action=QAction(system_text("Налаштувати залежності…"),self.iface.mainWindow())
            self.setup_action.triggered.connect(self.retry_setup)
            self.iface.addPluginToMenu("MyGeoPDF",self.setup_action)
    def refresh_language(self):
        self.action.setText(tr("MyGeoPDF — Автоприв’язка"))
        self.action.setToolTip(tr("MyGeoPDF — геоприв’язка PDF-карт"))
        if self.setup_action is not None:
            self.setup_action.setText(system_text("Налаштувати залежності…"))

    def _setup(self):
        from .qpip_setup import setup
        return setup(self.iface.mainWindow(),system_text)

    def _setup_feedback(self,state,explicit=False):
        if state=="pending" and explicit:
            QMessageBox.information(self.iface.mainWindow(),"MyGeoPDF",system_text("Залежності не встановлено. Повторіть налаштування через меню MyGeoPDF."))
        elif state=="installed":
            QMessageBox.information(self.iface.mainWindow(),"MyGeoPDF",system_text("Залежності встановлено. Перезапустіть QGIS, щоб завантажити їх."))
        elif state=="ready" and explicit:
            QMessageBox.information(self.iface.mainWindow(),"MyGeoPDF",system_text("Залежності вже встановлено."))

    def retry_setup(self):
        if self._opening or getattr(self.window,"_active",False):
            return
        self._opening=True
        try:
            self._setup_feedback(self._setup(),explicit=True)
        finally:
            self._opening=False
    def open(self):
        if self._opening:
            return
        self._opening=True
        try:
            self._open()
        finally:
            self._opening=False

    def _open(self):
        if self.window is not None and self.window.isVisible():
            self.window.raise_(); self.window.activateWindow(); return
        try:
            state=self._setup() if self.setup_action is not None else None
            if state not in (None,"ready"):
                # Do not open the catalogue edition in a partial GDAL-only
                # session or after a failed/declined dependency installation.
                self._setup_feedback(state)
                return
            if self.window is not None:
                self.window.show(); self.window.raise_(); self.window.activateWindow()
                self._setup_feedback(state)
                return
            from . import pdf_backend
            from osgeo import gdal
            import numpy
            if not pdf_backend.NATIVE and gdal.GetDriverByName('PDF') is None:
                raise RuntimeError('The GDAL PDF driver is not available in this QGIS installation.')
            from .main import MainWindow
            candidates=[sys.executable,str(Path(sys.prefix)/'python.exe'),find_on_absolute_path('python3'),find_on_absolute_path('python')]
            for path in dict.fromkeys(p for p in candidates if p and Path(p).name.lower().startswith('python')):
            candidates=[sys.executable,str(Path(sys.prefix)/'python.exe'),find_on_absolute_path('python3'),find_on_absolute_path('python')]
            for path in dict.fromkeys(p for p in candidates if p and Path(p).name.lower().startswith('python')):
                try:
                    path=absolute_executable(path)
                    # The verified local interpreter evaluates only this fixed import probe.
                    result=subprocess.run([path,'-c','import numpy; from osgeo import gdal'],  # nosec B603
                                          capture_output=True,timeout=10,
                                          creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
                    if result.returncode==0: break
                except (OSError,RuntimeError,subprocess.TimeoutExpired): continue
                except (OSError,RuntimeError,subprocess.TimeoutExpired): continue
            else: raise RuntimeError('Could not locate the QGIS Python interpreter for background processing.')
            os.environ['GEOPDF_WORKER_PYTHON']=path
            self.window=MainWindow(self.iface)
            self.window.language_changed.connect(self.refresh_language)
            self.window.setWindowIcon(self.action.icon())
            self.window.show()
            if not pdf_backend.NATIVE:
                self.window.statusBar().showMessage('Запасний режим GDAL. Якщо PDF не має доступного текстового шару, буде використано OCR.')
            self._setup_feedback(state)
        except Exception as exc: QMessageBox.critical(self.iface.mainWindow(),'MyGeoPDF',system_text(str(exc)))
    def unload(self):
        self.iface.removePluginMenu('MyGeoPDF',self.action)
        self.iface.removeToolBarIcon(self.action)
        if self.setup_action is not None:
            self.iface.removePluginMenu("MyGeoPDF",self.setup_action)
        if self.window is not None: self.window.close(); self.window=None
