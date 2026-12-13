import os,sys,shutil,subprocess
from pathlib import Path
from qgis.PyQt.QtGui import QAction,QIcon
from qgis.PyQt.QtWidgets import QMessageBox
from .language import load_language,tr

class GeoPDFPlugin:
    def __init__(self,iface): self.iface=iface; self.window=None
    def initGui(self):
        icon=QIcon(str(Path(__file__).with_name("icons")/"mygeopdf.svg"))
        load_language()
        self.action=QAction(icon,"MyGeoPDF",self.iface.mainWindow())
        self.refresh_language()
        self.action.triggered.connect(self.open)
        self.iface.addPluginToMenu('MyGeoPDF',self.action)
        self.iface.addToolBarIcon(self.action)
    def refresh_language(self):
        self.action.setText(tr("MyGeoPDF — Автоприв’язка"))
        self.action.setToolTip(tr("MyGeoPDF — геоприв’язка PDF-карт"))
    def open(self):
        if self.window is not None:
            self.window.show(); self.window.raise_(); self.window.activateWindow(); return
        try:
            from . import pdf_backend
            from osgeo import gdal
            import numpy
            if not pdf_backend.NATIVE and gdal.GetDriverByName('PDF') is None:
                raise RuntimeError('У цій збірці QGIS немає драйвера GDAL PDF.')
            from .main import MainWindow
            candidates=[sys.executable,str(Path(sys.prefix)/'python.exe'),shutil.which('python3'),shutil.which('python')]
            for path in dict.fromkeys(p for p in candidates if p and Path(p).is_file() and Path(p).name.lower().startswith('python')):
                try:
                    result=subprocess.run([path,'-c','import numpy; from osgeo import gdal'],capture_output=True,timeout=10,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
                    if result.returncode==0: break
                except (OSError,subprocess.TimeoutExpired): continue
            else: raise RuntimeError('Не знайдено Python QGIS для фонової обробки.')
            os.environ['GEOPDF_WORKER_PYTHON']=path
            self.window=MainWindow(self.iface)
            self.window.language_changed.connect(self.refresh_language)
            self.window.setWindowIcon(self.action.icon())
            self.window.show()
            if not pdf_backend.NATIVE:
                self.window.statusBar().showMessage('Запасний режим GDAL. Якщо PDF не має доступного текстового шару, буде використано OCR.')
        except Exception as exc: QMessageBox.critical(self.iface.mainWindow(),'MyGeoPDF',tr(str(exc)))
    def unload(self):
        self.iface.removePluginMenu('MyGeoPDF',self.action)
        self.iface.removeToolBarIcon(self.action)
        if self.window is not None: self.window.close(); self.window=None
