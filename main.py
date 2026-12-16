from .language import system_text
import sys
from threading import Event
from pathlib import Path

from . import pdf_backend as fitz
from qgis.PyQt.QtCore import QElapsedTimer, QEventLoop, QRect, QSize, QThread, QTimer, QUrl, Qt, pyqtSignal
from qgis.PyQt.QtGui import QDesktopServices, QImage, QPixmap
from qgis.PyQt.QtWidgets import (QAbstractScrollArea,QApplication,QButtonGroup,QDialog,QFileDialog,QFrame,
                             QGraphicsScene,QGridLayout,QHBoxLayout,QInputDialog,QMainWindow,QMessageBox,
                             QRubberBand,QScrollArea,QStackedWidget,QVBoxLayout)

from .auto_grid import GridReadingCancelled,error_description,export_reviewed,read_grid_process
from .diagnostics import log_error
from .crs_choices import remember_crs
from .georef_export import original_map_scale,render_page
from .grid_review import GridReview
from .grid_refs import mgrs_square,mgrs_zone_for_crs
from .ui_style import result_state,map_tool_icon,role,style_window
from .language import (LANGUAGES,Captions,QGraphicsView,QLabel,QProgressBar,QPushButton,QStatusBar,
                       QToolButton,QWidget,change_language,load_language,refresh_language,tr)


class Task(QThread):
    stage=pyqtSignal(str)

    def __init__(self, operation):
        super().__init__()
        self.operation=operation
        self.value=None
        self.error=None

    def run(self):
        try:
            self.value=self.operation()
        except Exception as error:
            self.error=error


class PDFView(QGraphicsView):
    navigation_changed=pyqtSignal(str)
    zoom_changed=pyqtSignal(int)

    def __init__(self,parent=None):
        super().__init__(parent)
        self.pdf_scene=QGraphicsScene(self)
        self.setScene(self.pdf_scene)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAccessibleName("Відкрита PDF-карта")
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.NoAnchor)
        self.setResizeAnchor(QGraphicsView.ViewportAnchor.AnchorViewCenter)
        self.map_item=None
        self.render_scale=1
        self.original_scale=1
        self._fit=True
        self._mode="hand"
        self._box_start=None
        self._rubber=QRubberBand(QRubberBand.Shape.Rectangle,self.viewport())
        self.set_navigation("hand")

    def set_pdf(self,pixmap,scale,original_scale=1):
        self.pdf_scene.clear()
        self.map_item=self.pdf_scene.addPixmap(pixmap)
        self.render_scale=scale
        self.original_scale=original_scale
        self.pdf_scene.setSceneRect(self.map_item.boundingRect())
        self.set_navigation("hand")
        self.fit_whole()

    def set_navigation(self,mode):
        self._mode=mode
        self._box_start=None
        self._rubber.hide()
        hand=mode=="hand"
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag if hand else QGraphicsView.DragMode.NoDrag)
        self.viewport().setCursor(Qt.CursorShape.OpenHandCursor if hand else Qt.CursorShape.CrossCursor)
        self.navigation_changed.emit(mode)

    def fit_whole(self):
        if self.map_item is None:
            return
        self._fit=True
        self.resetTransform()
        self.fitInView(self.map_item,Qt.AspectRatioMode.KeepAspectRatio)
        self._report_zoom()

    def _fit_scale(self):
        bounds=self.map_item.boundingRect()
        viewport=self.viewport().size()
        # QGraphicsView.fitInView leaves two pixels on each edge.
        return min(max(1,viewport.width()-4)/max(1.,bounds.width()),
                   max(1,viewport.height()-4)/max(1.,bounds.height()))

    def _report_zoom(self):
        self.zoom_changed.emit(max(1,round(100*self.transform().m11()/self._original_zoom())))

    def _original_zoom(self):
        return self.original_scale/(self.render_scale*self.viewport().devicePixelRatioF())

    def actual_size(self):
        if self.map_item is not None:
            self._fit=False
            self._zoom_to(self._original_zoom())

    def resizeEvent(self,event):
        super().resizeEvent(event)
        if self._fit and self.map_item is not None:
            self.fit_whole()
        elif self.map_item is not None:
            self._report_zoom()

    def zoom(self,factor,anchor=None):
        if self.map_item is None:
            return
        bounds=self.map_item.boundingRect()
        rect=self.viewport().rect()
        if bounds.isEmpty() or rect.isEmpty():
            return
        base=self._fit_scale()
        current=self.transform().m11()
        original=self._original_zoom()
        target=min(max(current*factor,min(base*.5,original)),max(base*26,4.0,original*8))
        self._zoom_to(target,anchor)

    def _zoom_to(self,target,anchor=None):
        rect=self.viewport().rect()
        current=self.transform().m11()
        if abs(target-current)<1e-10:
            self._report_zoom()
            return
        point=rect.center() if anchor is None else anchor
        scene_before=self.mapToScene(point)
        self._fit=False
        self.scale(target/current,target/current)
        shift=scene_before-self.mapToScene(point)
        self.centerOn(self.mapToScene(rect.center())+shift)
        self._report_zoom()

    def wheelEvent(self,event):
        angle=event.angleDelta().y()
        pixels=event.pixelDelta().y()
        if self.map_item is None or not (angle or pixels):
            return super().wheelEvent(event)
        steps=angle/120 if angle else pixels/60
        self.zoom(1.20**max(-4,min(4,steps)),event.position().toPoint())
        event.accept()

    def mousePressEvent(self,event):
        if self.map_item is not None and event.button()==Qt.MouseButton.LeftButton:
            if self._mode=="area":
                self._box_start=event.position().toPoint()
                self._rubber.setGeometry(QRect(self._box_start,self._box_start))
                self._rubber.show()
                self.setFocus()
                event.accept()
                return
            self._fit=False
        super().mousePressEvent(event)

    def mouseMoveEvent(self,event):
        if self._box_start is not None:
            self._rubber.setGeometry(QRect(self._box_start,event.position().toPoint()).normalized())
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self,event):
        if self._box_start is not None and event.button()==Qt.MouseButton.LeftButton:
            box=QRect(self._box_start,event.position().toPoint()).normalized()
            self._box_start=None
            self._rubber.hide()
            area=self.mapToScene(box).boundingRect().intersected(self.map_item.boundingRect())
            if box.width()>=12 and box.height()>=12 and not area.isEmpty():
                old=self.transform().m11()
                self.zoom(min(self.viewport().width()/area.width(),
                              self.viewport().height()/area.height())/old)
                self.centerOn(area.center())
                self.set_navigation("hand")
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def keyPressEvent(self,event):
        key=event.key()
        if self.map_item is not None:
            if key in (Qt.Key.Key_Plus,Qt.Key.Key_Equal,Qt.Key.Key_Minus):
                self.zoom(1/1.20 if key==Qt.Key.Key_Minus else 1.20)
            elif key==Qt.Key.Key_0:
                self.fit_whole()
            elif key==Qt.Key.Key_1:
                self.actual_size()
            elif key==Qt.Key.Key_Escape and self._mode=="area":
                self.set_navigation("hand")
            else:
                return super().keyPressEvent(event)
            event.accept()
            return
        super().keyPressEvent(event)


class ExportResultDialog(Captions,QDialog):
    layer_added=pyqtSignal(str)

    def __init__(self,parent,output,info,*,source_directory=""):
        super().__init__(parent)
        self.output=Path(output).absolute()
        self.source_directory=source_directory
        self.next_pdf=""
        self._added_layer_id=None
        self.setWindowTitle("GeoTIFF збережено")
        self.setWindowFlag(Qt.WindowType.WindowCloseButtonHint,True)
        self.setObjectName("myGeoExportResult")
        self.setMinimumWidth(460)
        layout=QVBoxLayout(self)
        layout.setContentsMargins(16,14,16,14)
        layout.setSpacing(10)
        report=role(QWidget(self),"panel")
        body=QVBoxLayout(report)
        body.setContentsMargins(12,10,12,10)
        body.setSpacing(7)

        def label(text,tone=None,selectable=False):
            widget=QLabel(text,report)
            widget.setTextFormat(Qt.TextFormat.PlainText)
            widget.setWordWrap(True)
            if tone:
                role(widget,tone)
            if selectable:
                widget.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            body.addWidget(widget)
            return widget

        label(str(self.output),"accent",selectable=True)
        label(f"{info['crs_label']} · {info['width_px']} × {info['height_px']} пікселів · {info['render_dpi']} DPI\n"
              f"Модель трансформації: {info['model']}\n"
              f"Опорні спостереження: {info['reference_description'].lower()}\n"
              f"Середньоквадратична нев’язка (RMSE): {error_description(info['rmse_m'])}\n"
              f"Максимальна нев’язка: {error_description(info['max_error_m'])}",selectable=True)
        if info.get("high_residual"):
            notice=label(f"Експортовано з перевищенням допуску. Допуск: {error_description(info['threshold_m'])}.")
            result_state(notice,"warning")
        if not info.get("has_holdout",True):
            label("Три точки визначають афінну модель, але не дають незалежної перевірки.","muted")
        self.open_feedback=label("")
        self.open_feedback.hide()
        self.qgis_feedback=label("")
        self.qgis_feedback.hide()
        self.report_scroll=QScrollArea(self)
        self.report_scroll.setObjectName("myGeoExportReportScroll")
        self.report_scroll.setAccessibleName(tr("Деталі експорту"))
        self.report_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.report_scroll.setWidgetResizable(True)
        self.report_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.report_scroll.setSizeAdjustPolicy(QAbstractScrollArea.SizeAdjustPolicy.AdjustToContentsOnFirstShow)
        self.report_scroll.setWidget(report)
        layout.addWidget(self.report_scroll,1)
        actions=QHBoxLayout()
        self.open_file=QPushButton("Відкрити GeoTIFF",self)
        self.open_file.setToolTip("Відкрити в системній програмі для TIFF.")
        self.open_file.clicked.connect(lambda:self.open_target(folder=False))
        self.open_folder=QPushButton("Відкрити папку",self)
        self.open_folder.clicked.connect(lambda:self.open_target(folder=True))
        for button in (self.open_file,self.open_folder):
            button.setAutoDefault(False)
            actions.addWidget(button)
        actions.addStretch(1)
        layout.addLayout(actions)
        primary_actions=QHBoxLayout()
        self.open_new_map=QPushButton("Відкрити нову карту…",self)
        self.open_new_map.setAutoDefault(False)
        self.open_new_map.setToolTip("Вибрати наступну PDF-карту для геоприв’язки.")
        self.open_new_map.clicked.connect(self.choose_next_pdf)
        primary_actions.addWidget(self.open_new_map)
        primary_actions.addStretch(1)
        self.add_layer_btn=role(QPushButton("Додати до проєкту QGIS",self),"primary")
        self.add_layer_btn.setAutoDefault(False)
        self.add_layer_btn.clicked.connect(self.add_saved_layer)
        primary_actions.addWidget(self.add_layer_btn)
        self.go_layer_btn=role(QPushButton("Перейти до шару в QGIS",self),"primary")
        self.go_layer_btn.setAutoDefault(False)
        self.go_layer_btn.setToolTip("Вибрати шар у проєкті та наблизити карту до нього.")
        self.go_layer_btn.clicked.connect(self.go_to_saved_layer)
        self.go_layer_btn.hide()
        primary_actions.addWidget(self.go_layer_btn)
        layout.addLayout(primary_actions)
        style_window(self)
        screen=self.screen()
        if screen is not None:
            self.resize(max(520,self.minimumSizeHint().width()),
                        min(self.sizeHint().height(),int(screen.availableGeometry().height()*.8)))

    def choose_next_pdf(self):
        path,_=QFileDialog.getOpenFileName(self,tr("Відкрити нову карту"),self.source_directory,"PDF (*.pdf)")
        if path:
            self.next_pdf=path
            self.accept()

    def open_target(self,*,folder):
        target=self.output.parent if folder else self.output
        exists=target.is_dir() if folder else target.is_file()
        if exists and QDesktopServices.openUrl(QUrl.fromLocalFile(str(target))):
            self.open_feedback.hide()
            return
        log_error("Output folder could not be opened" if folder else "Exported GeoTIFF could not be opened", warning=True)
        self.open_feedback.setText("Не вдалося відкрити папку." if folder else
                                   "Не вдалося відкрити GeoTIFF. Скористайтеся кнопкою «Відкрити папку».")
        self.open_feedback.show()

    def add_saved_layer(self):
        if self._added_layer_id is not None or not self.add_layer_btn.isEnabled():
            return
        self.add_layer_btn.setEnabled(False)
        message=""
        try:
            from qgis.core import QgsProject,QgsRasterLayer
            if not self.output.is_file():
                message="GeoTIFF не знайдено за вказаним шляхом."
            else:
                layer=QgsRasterLayer(str(self.output),self.output.stem)
                added=QgsProject.instance().addMapLayer(layer) if layer.isValid() else None
                self._added_layer_id=added.id() if added is not None else None
                if self._added_layer_id is None:
                    message="QGIS не зміг додати шар."
            if self._added_layer_id is None:
                log_error("Exported GeoTIFF is missing or was rejected by QGIS", warning=True)
        except (OSError,RuntimeError) as error:
            log_error("Adding the GeoTIFF layer to QGIS failed", error)
            message="QGIS не зміг додати шар."
        if self._added_layer_id is not None:
            message="Шар додано до поточного проєкту QGIS."
            self.setWindowTitle("GeoTIFF додано до проєкту QGIS")
            self.add_layer_btn.hide()
            self.go_layer_btn.show()
            self.layer_added.emit(str(self.output))
        else:
            self.add_layer_btn.setEnabled(True)
        self.qgis_feedback.setText(message)
        self.qgis_feedback.show()

    def go_to_saved_layer(self):
        if self._added_layer_id is None:
            return
        from qgis.core import QgsProject
        layer=QgsProject.instance().mapLayer(self._added_layer_id)
        if layer is None:
            self._added_layer_id=None
            self.go_layer_btn.hide()
            self.add_layer_btn.setEnabled(True)
            self.add_layer_btn.show()
            self.setWindowTitle("GeoTIFF збережено")
            self.qgis_feedback.setText("Доданий шар уже відсутній у поточному проєкті QGIS.")
            self.qgis_feedback.show()
            return
        plugin_window=self.parentWidget()
        iface=plugin_window.iface
        try:
            if not iface.setActiveLayer(layer):
                raise RuntimeError("QGIS did not select the exported layer")
            iface.zoomToActiveLayer()
        except RuntimeError as error:
            log_error("Could not navigate to the exported QGIS layer",error,warning=True)
            self.qgis_feedback.setText("Не вдалося перейти до шару в QGIS.")
            self.qgis_feedback.show()
            return

        # End the modal result dialog before revealing the project window.
        self.accept()
        plugin_window.hide()
        project_window=iface.mainWindow()

        def focus_project():
            project_window.raise_()
            project_window.activateWindow()
            iface.mapCanvas().setFocus(Qt.FocusReason.OtherFocusReason)

        QTimer.singleShot(0,focus_project)


class MainWindow(Captions,QMainWindow):
    language_changed=pyqtSignal()

    def __init__(self, iface):
        super().__init__(iface.mainWindow(), Qt.WindowType.Window)
        current_language=load_language()
        self.iface=iface
        self.setWindowTitle("MyGeoPDF • Автоприв’язка")
        self.resize(1200,850)
        self.pdf_path=None
        self._grid_attempted=False
        self.review=None
        self._parked_review=None
        self._active=False
        container=QWidget(self)
        container.setObjectName("myGeoCentral")
        container.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        layout=QVBoxLayout(container)
        layout.setContentsMargins(16,14,16,12)
        layout.setSpacing(12)
        strip=role(QWidget(container),"panel")
        strip.setObjectName("myGeoCommandStrip")
        self.command_strip=strip
        commands=QHBoxLayout(strip)
        commands.setContentsMargins(10,8,10,8)
        commands.setSpacing(10)
        self.open_btn=QPushButton("Відкрити карту",strip)
        self.open_btn.setObjectName("myGeoOpenMap")
        self.open_btn.setToolTip("Відкрити PDF-карту.")
        self.open_btn.clicked.connect(self.open_pdf)
        self.auto_grid_btn=role(QPushButton("Зчитати координати",strip),"primary")
        self.auto_grid_btn.setObjectName("myGeoReadGrid")
        self.auto_grid_btn.setToolTip("Зчитати підписи координат і відкрити перевірку")
        self.auto_grid_btn.clicked.connect(self.read_or_reread)
        self.auto_grid_btn.setEnabled(False)
        self.manual_btn=QPushButton("Ручні точки",strip)
        self.manual_btn.clicked.connect(self.open_manual_review)
        self.manual_btn.hide()
        for button in (self.open_btn,self.auto_grid_btn):
            button.setMinimumHeight(44)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.open_btn.setMinimumWidth(154)
        self.auto_grid_btn.setMinimumWidth(188)
        commands.addWidget(self.open_btn)
        commands.addWidget(self.auto_grid_btn)
        commands.addWidget(self.manual_btn)
        commands.addStretch()
        switch=role(QWidget(strip),"toolGroup")
        switch.setAccessibleName("Мова інтерфейсу")
        switch_layout=QHBoxLayout(switch)
        switch_layout.setContentsMargins(3,3,3,3)
        switch_layout.setSpacing(2)
        self.language_buttons=QButtonGroup(switch)
        for code,name,tip in LANGUAGES:
            button=role(QToolButton(switch),"mapTool")
            button.setObjectName("myGeoLanguage_"+code)
            button.setText(name)
            button.setToolTip(tip)
            button.setAccessibleName(tip)
            button.setMinimumSize(35,28)
            button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setCheckable(True)
            self.language_buttons.addButton(button)
            button.setChecked(code==current_language)
            button.clicked.connect(lambda _=False,lang=code:self.switch_language(lang))
            switch_layout.addWidget(button)
        commands.addWidget(switch)
        layout.addWidget(strip)
        work_area=QWidget(container)
        workspace=QGridLayout(work_area)
        workspace.setContentsMargins(0,0,0,0)
        self.pages=QStackedWidget(work_area)
        self.loader=self.make_loader(work_area)
        workspace.addWidget(self.pages,0,0)
        workspace.addWidget(self.loader,0,0,Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignBottom)
        self.loader.hide()
        self.welcome=self.make_welcome()
        self.viewer=role(PDFView(self.pages),"map")
        self.pages.addWidget(self.welcome)
        self.pages.addWidget(self.viewer)
        self.pages.setCurrentWidget(self.welcome)
        self.map_toolbar=self.make_map_toolbar(container)
        layout.addWidget(self.map_toolbar)
        self.pages.currentChanged.connect(lambda _:self.map_toolbar.setVisible(
            self.pages.currentWidget() is self.viewer))
        self.map_toolbar.hide()
        layout.addWidget(work_area,stretch=1)
        self.setCentralWidget(container)
        self.setStatusBar(QStatusBar(self))
        style_window(self)
        self.statusBar().showMessage("Карту не відкрито.")

    def switch_language(self,lang):
        change_language(lang)
        refresh_language(self)
        self.language_changed.emit()

    def make_map_toolbar(self,parent):
        panel=QWidget(parent)
        panel.setObjectName("myGeoMapTools")
        panel.setAccessibleName("Перегляд карти")
        panel.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        controls=QHBoxLayout(panel)
        controls.setContentsMargins(7,4,7,4)
        controls.setSpacing(8)

        def group():
            box=role(QWidget(panel),"toolGroup")
            row=QHBoxLayout(box)
            row.setContentsMargins(3,3,3,3)
            row.setSpacing(2)
            controls.addWidget(box)
            return row

        def tool(name,glyph,label,tip,row):
            btn=role(QToolButton(row.parentWidget()),"mapTool")
            btn.setObjectName(name)
            btn.setText(label)
            btn.setAccessibleName(tip.split(".")[0])
            btn.setToolTip(tip)
            btn.setIcon(map_tool_icon(glyph))
            btn.setIconSize(QSize(16,16))
            btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon if label
                                   else Qt.ToolButtonStyle.ToolButtonIconOnly)
            btn.setMinimumSize(32,30)
            btn.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            row.addWidget(btn)
            return btn

        modes=group()
        hand=tool("myGeoMapHand","hand","Рука","Перемістити карту перетягуванням.",modes)
        area=tool("myGeoMapArea","area","Ділянка","Наблизити виділену ділянку. Esc: скасувати.",modes)
        self.map_modes=QButtonGroup(panel)
        for btn,mode in ((hand,"hand"),(area,"area")):
            btn.setCheckable(True)
            self.map_modes.addButton(btn)
            btn.clicked.connect(lambda _=False,m=mode:self.viewer.set_navigation(m))
        hand.setChecked(True)
        area.clicked.connect(lambda:self.viewer.setFocus())
        self.viewer.navigation_changed.connect(lambda mode:(hand if mode=="hand" else area).setChecked(True))

        zoom=group()
        minus=tool("myGeoZoomOut","minus","","Віддалити (−).",zoom)
        minus.clicked.connect(lambda:self.viewer.zoom(1/1.20))
        count=role(QToolButton(zoom.parentWidget()),"mapTool")
        count.setText("100%")
        count.setObjectName("myGeoZoomPercent")
        count.setAccessibleName("Масштаб відносно оригіналу")
        count.setToolTip("Натисніть, щоб показати оригінальний розмір (100%, клавіша 1).")
        count.setMinimumHeight(30)
        count.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        count.setCursor(Qt.CursorShape.PointingHandCursor)
        count.clicked.connect(self.viewer.actual_size)
        count.setMinimumWidth(count.fontMetrics().horizontalAdvance("00000%")+8)
        zoom.addWidget(count)
        self.viewer.zoom_changed.connect(lambda percent:count.setText(f"{percent}%"))
        plus=tool("myGeoZoomIn","plus","","Наблизити (+).",zoom)
        plus.clicked.connect(lambda:self.viewer.zoom(1.20))
        whole=tool("myGeoZoomWhole","whole","Вся карта","Показати весь аркуш (0).",zoom)
        whole.clicked.connect(self.viewer.fit_whole)
        controls.addStretch(1)
        return panel

    def make_loader(self,parent):
        card=role(QWidget(parent),"panel")
        card.setObjectName("myGeoProcessing")
        card.setMinimumWidth(285)
        card.setMaximumWidth(570)
        box=QVBoxLayout(card)
        box.setContentsMargins(16,10,16,10)
        box.setSpacing(7)
        self.loader_label=QLabel(card)
        self.loader_label.setWordWrap(True)
        self.loader_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        font=self.loader_label.font()
        font.setPointSize(15)
        font.setBold(True)
        self.loader_label.setFont(font)
        box.addWidget(self.loader_label)
        self.loader_bar=QProgressBar(card)
        self.loader_bar.setAccessibleName("Перебіг обробки PDF")
        self.loader_bar.setTextVisible(False)
        self.loader_bar.setRange(0,0)
        self.loader_bar.setFixedHeight(14)
        box.addWidget(self.loader_bar)
        self.loader_hint=role(QLabel(card),"muted")
        self.loader_hint.setWordWrap(True)
        self.loader_hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        box.addWidget(self.loader_hint)
        self.loader_elapsed=role(QLabel(card),"accent")
        self.loader_elapsed.setAlignment(Qt.AlignmentFlag.AlignCenter)
        box.addWidget(self.loader_elapsed)
        self.loader_cancel=QPushButton("Скасувати зчитування",card)
        self.loader_cancel.hide()
        box.addWidget(self.loader_cancel,alignment=Qt.AlignmentFlag.AlignHCenter)
        return card

    def make_welcome(self):
        page=QWidget(self.pages)
        outer=QHBoxLayout(page)
        outer.addStretch(1)
        card=role(QWidget(page),"panel")
        card.setMaximumWidth(640)
        text=QVBoxLayout(card)
        text.setContentsMargins(24,24,24,24)
        text.setSpacing(14)
        text.addStretch(1)
        brand=role(QLabel("MyGeoPDF",card),"accent")
        brand_font=brand.font()
        brand_font.setPointSize(11)
        brand_font.setBold(True)
        brand.setFont(brand_font)
        text.addWidget(brand)
        title=QLabel("Геоприв’язка карти",card)
        title_font=title.font()
        title_font.setPointSize(24)
        title_font.setBold(True)
        title.setFont(title_font)
        title.setWordWrap(True)
        text.addWidget(title)
        copy=QLabel(
            "Потрібна PDF-карта з підписами широти й довготи.",card)
        copy.setWordWrap(True)
        text.addWidget(copy)
        for step in (
            "1. Відкрийте PDF-карту.",
            "2. Зчитайте й перевірте координати.",
            "3. Збережіть GeoTIFF. За потреби додайте його до QGIS.",
        ):
            line=QLabel(step,card)
            line.setWordWrap(True)
            text.addWidget(line)
        text.addStretch(1)
        outer.addWidget(card,8,Qt.AlignmentFlag.AlignVCenter)
        outer.addStretch(1)
        return page

    def closeEvent(self,event):
        if self._active:
            if not self.loader_cancel.isHidden():
                self.loader_cancel.click()
            event.ignore()
            return
        if self.review is not None:
            self.review.end_control_entry()
        super().closeEvent(event)

    def run_task(self,label,operation=None,*,hint="",grid_path=None,alternative=False,mgrs_context=None):
        cancel=Event()
        worker=Task(operation if grid_path is None else
                    lambda:read_grid_process(grid_path,cancel,worker.stage.emit,alternative=alternative,mgrs_context=mgrs_context))
        worker.stage.connect(self.loader_hint.setText)
        def stop():
            cancel.set()
            self.loader_cancel.setEnabled(False)
            self.loader_hint.setText("Скасування зчитування…")
        self.loader_cancel.setVisible(grid_path is not None)
        self.loader_cancel.setEnabled(grid_path is not None)
        if grid_path is not None:
            self.loader_cancel.clicked.connect(stop)
        loop=QEventLoop()
        elapsed=QElapsedTimer()
        refresh=QTimer(self)
        previous_page=self.pages.currentWidget()
        previous_status=self.statusBar().source_message
        self._active=True
        self.open_btn.setEnabled(False)
        self.update_review_commands()
        self.loader_label.setText(label)
        self.loader_hint.setText(hint)
        self.loader_hint.setVisible(grid_path is not None or bool(hint))
        self.loader_elapsed.setText("0 с")
        if previous_page is self.review:
            previous_page.setEnabled(False)
        self.loader.show()
        self.loader.raise_()
        self.statusBar().showMessage(label)
        self.loader.repaint()
        self.loader_bar.repaint()
        elapsed.start()
        def update_elapsed():
            minutes,seconds=divmod(elapsed.elapsed()//1000,60)
            self.loader_elapsed.setText(
                f"{minutes} хв {seconds:02d} с" if minutes else f"{seconds} с")
        refresh.timeout.connect(update_elapsed)
        refresh.start(1000)
        worker.finished.connect(loop.quit)
        launch=QTimer(self)
        launch.setSingleShot(True)
        launch.timeout.connect(worker.start)
        launch.start(35)
        try:
            loop.exec()
        finally:
            launch.stop()
            refresh.stop()
            worker.wait()
            launch.deleteLater()
            refresh.deleteLater()
            if grid_path is not None:
                self.loader_cancel.clicked.disconnect(stop)
                self.loader_cancel.hide()
            self.loader.hide()
            if previous_page is self.review:
                previous_page.setEnabled(True)
            self.statusBar().showMessage(previous_status)
            self._active=False
            self.open_btn.setEnabled(True)
            self.update_review_commands()
        if worker.error:
            raise worker.error
        return worker.value

    def open_pdf(self):
        path,_=QFileDialog.getOpenFileName(self,tr("Відкрити карту"),
                     str(Path(self.pdf_path).parent) if self.pdf_path else "", "PDF (*.pdf)")
        if path:
            self.open_pdf_path(path)

    def open_pdf_path(self,path):
        def preview():
            with fitz.open(path) as doc:
                if not len(doc):
                    raise ValueError("PDF не має сторінок.")
                page=doc[0]
                original=original_map_scale(page)
                pix,scale=render_page(page,max(2.,original))
                image=QImage(pix.samples,pix.width,pix.height,pix.stride,QImage.Format.Format_RGB888).copy()
                return image,scale,original,page.rect.width,page.rect.height
        try:
            image,scale,original,width,height=self.run_task("Відкриття PDF…",preview)
            if self.review is not None:
                self.close_review()
            self.discard_parked_review()
            self.pages.setCurrentWidget(self.viewer)
            self.viewer.set_pdf(QPixmap.fromImage(image),scale,original)
            self.pdf_path=str(Path(path).resolve())
            self._pdf_size=(width,height)
            self._grid_attempted=False
            self.update_review_commands()
            self.statusBar().showMessage(self.pdf_path)
            return True
        except Exception as error:
            log_error("PDF preview could not be opened", error)
            QMessageBox.critical(self,system_text("Не вдалося відкрити PDF"),system_text(str(error)))
            return False

    def open_manual_review(self):
        if not self.pdf_path or self._active or self.review is not None:
            return
        if self._parked_review is not None:
            self.show_review(self._parked_review)
            return
        width,height=self._pdf_size
        detected={"pairs":{"x":{},"y":{}},"width":width,"height":height,
                  "frame":(0.,0.,width,height),"mode":"Ручні контрольні точки",
                  "legend_crs":(None,"не визначено",""),"manual_only":True}
        item=self.viewer.map_item
        review=GridReview(detected,parent=self.pages,embedded=True,
                          map_pixmap=item.pixmap(),render_scale=self.viewer.render_scale)
        review.rejected.connect(self.close_review)
        review.export_requested.connect(self.export_from_review)
        review.mgrs_square_requested.connect(self.read_with_mgrs_square)
        self.pages.addWidget(review)
        self.show_review(review)


    def read_with_mgrs_square(self):
        if not self.pdf_path or self._active or self.review is None:
            return
        epsg=mgrs_zone_for_crs(self.review.epsg.currentData())
        if epsg is None and not self.review.mgrs_selected():
            return
        value,ok=QInputDialog.getText(self,tr("Квадрат MGRS"),
                 tr("Введіть повну зону й квадрат MGRS зі своєї карти, наприклад 31U DQ."))
        if not ok:
            return
        try:
            square_epsg=mgrs_square(value)[0]
            if epsg is not None and square_epsg!=epsg:
                QMessageBox.warning(self,tr("Квадрат MGRS"),
                                    tr("Квадрат MGRS не відповідає зоні або півкулі вибраної CRS."))
                return
        except (ValueError,RuntimeError) as error:
            QMessageBox.warning(self,tr("Квадрат MGRS"),system_text(str(error)))
            return
        self.export_auto_grid(alternative=True,mgrs_context=value)

    def export_auto_grid(self,*,alternative=False,mgrs_context=None):
        if not self.pdf_path or self._active:
            return
        path=self.pdf_path
        previous=self.review or self._parked_review
        self._grid_attempted=True
        try:
            detected=self.run_task(
                "Альтернативне зчитування координат…" if alternative else "Зчитування координат…",
                grid_path=path,hint="Підготовка PDF…",alternative=alternative,mgrs_context=mgrs_context)
            if previous is not None:
                counts={axis:sum(bool(values) or bool(detected.get("unsigned",{}).get(axis,{}).get(pos))
                                 for pos,values in detected["pairs"][axis].items())
                        for axis in ("x","y")}
                edited=previous.coordinate_edits()
                old_counts={axis:sum(bool(v.strip()) for v in edited[axis].values()) for axis in ("x","y")}
                old_has_points=bool(previous.interior_points)
                if min(counts.values())<3 and (
                        any(counts[axis]<old_counts[axis] for axis in counts) or
                        (old_has_points and not detected.get("geometry") and not all(counts.values()))):
                    self.statusBar().showMessage(
                        "Новий прохід не знайшов достатньо підписів. Попередній результат збережено.")
                    return
                title=tr("Замінити результат зчитування?")
                counts_text=tr("Знайдено підписів: E {x}, N {y}." if detected.get("coordinate_mode")=="metres"
                               else "Знайдено підписів: довготи {x}, широти {y}.").format(**counts)
                message=tr("Новий результат замінить поточні координати й ручні правки.")
                if previous.detected.get("control_points"):
                    message=tr("Новий результат замінить координати сітки. Додані вручну точки збережуться.")
                had_review_data=(any(old_counts.values()) or old_has_points
                                 or bool(previous.detected.get("manual_anchors"))
                                 or bool(previous.detected.get("grid_point_values"))
                                 or bool(previous.detected.get("excluded_crossings"))
                                 or bool(previous.crop_box or previous.legend_boxes))
                if had_review_data and QMessageBox.question(self,title,counts_text+"\n\n"+message,
                        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                        QMessageBox.StandardButton.No)!=QMessageBox.StandardButton.Yes:
                    return
            if previous is not None and previous.detected.get("control_points"):
                detected["control_points"]=list(previous.detected["control_points"])
            item=self.viewer.map_item
            review=GridReview(detected,parent=self.pages,embedded=True,
                              map_pixmap=item.pixmap() if item else None,
                              render_scale=self.viewer.render_scale)
            review.rejected.connect(self.close_review)
            review.export_requested.connect(self.export_from_review)
            review.mgrs_square_requested.connect(self.read_with_mgrs_square)
            source=previous.preview if previous is not None and previous.preview is not None else self.viewer
            center=None
            if review.preview is not None and getattr(source,"manual_view",not self.viewer._fit):
                center=source.mapToScene(source.viewport().rect().center())
                review.preview.manual_view=True
                review.preview.setTransform(source.transform())
            self.pages.addWidget(review)
            if self.review is not None:
                self.close_review()
            self.discard_parked_review()
            self.show_review(review)
            if center is not None:
                review.preview.centerOn(center)
        except GridReadingCancelled:
            self.statusBar().showMessage("Зчитування скасовано. PDF не змінено.")
        except Exception as error:
            log_error("Coordinate reading failed", error)
            QMessageBox.critical(self,system_text("Не вдалося зчитати координати"),system_text(str(error)))

    def update_review_commands(self):
        cached=self._parked_review is not None and self.review is None
        self.auto_grid_btn.setText("Зчитати заново" if self._grid_attempted else "Зчитати координати")
        self.auto_grid_btn.setToolTip(
            "Розпізнати координати іншим способом. Правки зберігаються до підтвердження."
            if self._grid_attempted else "Зчитати підписи координат і відкрити перевірку.")
        self.auto_grid_btn.setEnabled(not self._active and self.pdf_path is not None)
        self.manual_btn.setText("До перевірки" if cached else "Ручні точки")
        self.manual_btn.setToolTip("Повернутися до перевірки без повторного OCR." if cached else "")
        can_enter_manual=self.pdf_path is not None and self.review is None
        self.manual_btn.setVisible(can_enter_manual)
        self.manual_btn.setEnabled(can_enter_manual and not self._active)

    def show_review(self,review):
        self.review=review
        self._parked_review=None
        self.pages.setCurrentWidget(review)
        self.update_review_commands()
        self.statusBar().showMessage("Перевірте координати перед експортом.")

    def read_or_reread(self):
        self.export_auto_grid(alternative=self._grid_attempted)

    def discard_parked_review(self):
        if self._parked_review is not None:
            self.pages.removeWidget(self._parked_review)
            self._parked_review.deleteLater()
            self._parked_review=None

    def close_review(self):
        review=self.review
        if review is None or self._active:
            return
        review.end_control_entry()
        if self.isFullScreen() and review._review_window_geometry is not None:
            review.toggle_review_fullscreen()
        self.review=None
        self._parked_review=review
        self.pages.setCurrentWidget(self.viewer)
        self.update_review_commands()
        self.statusBar().showMessage(self.pdf_path or "")

    def export_from_review(self):
        review=self.review
        if review is None or self._active or review.control_entry is not None:
            return
        path=self.pdf_path
        detected=review.detected
        allow_high_residual=review.allow_high_residual_export
        review.allow_high_residual_export=False
        try:
            epsg=review.epsg.currentData()
            crop_box=review.crop_box
            legend_boxes=review.legend_boxes
            suffix="_auto_crop.tif" if crop_box else "_auto.tif"
            default=str(Path(path).with_name(Path(path).stem+suffix))
            output,_=QFileDialog.getSaveFileName(self,tr("Зберегти GeoTIFF"),default,"GeoTIFF (*.tif *.tiff)")
            if not output:
                return
            if Path(output).suffix.lower() not in (".tif",".tiff"):
                output=str(Path(output).with_suffix(".tif"))
                if Path(output).exists() and QMessageBox.question(
                        self,system_text("Замінити GeoTIFF?"),system_text("Файл уже існує:")+f"\n{output}",
                        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                        QMessageBox.StandardButton.No)!=QMessageBox.StandardButton.Yes:
                    return
            info=self.run_task("Запис GeoTIFF…",
                               lambda:export_reviewed(path,output,detected,review.pairs,epsg,
                                                      crop_box=crop_box,legend_boxes=legend_boxes,
                                                      allow_high_residual=allow_high_residual))
        except GridReadingCancelled:
            self.statusBar().showMessage("Зчитування скасовано. PDF не змінено.")
            return
        except Exception as error:
            log_error("GeoTIFF export failed", error)
            QMessageBox.critical(self,system_text("Не вдалося зберегти GeoTIFF"),system_text(str(error)))
            return
        try:
            remember_crs(epsg)
        except (OSError,RuntimeError,ValueError):
            pass
        self.statusBar().showMessage("Створено GeoTIFF: "+output)
        result=ExportResultDialog(self,output,info,source_directory=str(Path(path).parent))
        result.layer_added.connect(lambda file:self.statusBar().showMessage("Додано шар до проєкту QGIS: "+file))
        while True:
            result.next_pdf=""
            result.exec()
            if not result.next_pdf or self.open_pdf_path(result.next_pdf):
                break
        result.deleteLater()


