from .language import system_text
"""Qt editor for detected longitude and latitude grid lines."""
import math
import re

from qgis.PyQt.QtCore import QItemSelectionModel, QPointF, QRectF, Qt, pyqtSignal
from qgis.PyQt.QtGui import QBrush, QColor, QFont, QKeySequence, QPainterPath, QPen, QPolygonF, QShortcut
from qgis.PyQt.QtWidgets import (QApplication,QDialog,QDialogButtonBox,QFormLayout,QLineEdit,QGraphicsEllipseItem,QGraphicsItem,
                             QGraphicsItemGroup,QGraphicsLineItem,QGraphicsPolygonItem,QGraphicsRectItem,
                             QGraphicsScene,QGraphicsSimpleTextItem,QHBoxLayout,QHeaderView,QMessageBox,QSplitter,
                             QTableWidgetItem,QVBoxLayout)
from . import auto_grid
from .crs_choices import ranked_crs
from .auto_grid import infer_hemispheres,read_label,validate_pairs
from .georef_export import rectangle_union_area,suggested_map_crop
from .ui_style import role,result_state,style_window
from .language import (Captions,QCheckBox,QComboBox,QGraphicsView,QGroupBox,QLabel,QPushButton,
                       QTableWidget,QToolButton,QWidget,tr)


def edit_value(text, axis,*,metric=False):
    text=text.strip().replace("−","-")
    if metric:
        raw=re.sub(r"\s+(?=\d)|\s*[mм]$","",text,flags=re.I)
        if re.fullmatch(r"[+-]?\d{1,10}(?:[.,]\d+)?",raw):
            value=float(raw.replace(",","."))
            if math.isfinite(value) and abs(value)<=1e9:
                return value
        raise ValueError("Введіть координату в метрах.")
    if re.fullmatch(r"[+-]?(?:\d+(?:[.,]\d+)?|[.,]\d+)",text):
        value=float(text.replace(",","."))
    else:
        parsed=read_label(text)
        if not parsed or parsed[0]!=axis:
            raise ValueError("Введіть десяткові градуси або вкажіть N/S/E/W.")
        value=parsed[1]
    if abs(value)>(180 if axis=="x" else 90):
        raise ValueError("Координата поза допустимим діапазоном.")
    return value


def prompt_control_coordinates(parent,crs,values=None):
    ref=auto_grid.spatial_reference(crs)
    projected=bool(ref.IsProjected())
    dialog=QDialog(parent)
    dialog.setWindowTitle(tr("Координати контрольної точки"))
    layout=QFormLayout(dialog)
    layout.addRow(tr("CRS точки:"),QLabel(auto_grid.crs_label(crs)))
    x=QLineEdit(dialog)
    y=QLineEdit(dialog)
    if values is not None:
        x.setText(f"{values[0]:.12g}")
        y.setText(f"{values[1]:.12g}")
    for field in (x,y):
        field.setMaxLength(48)
    if projected:
        layout.addRow(tr("Східна координата (E)")+" ["+ref.GetLinearUnits()+"]",x)
        layout.addRow(tr("Північна координата (N)")+" ["+ref.GetLinearUnits()+"]",y)
    else:
        layout.addRow(tr("Довгота, °"),x)
        layout.addRow(tr("Широта, °"),y)
    error=QLabel(dialog)
    error.setWordWrap(True)
    error.hide()
    layout.addRow(error)
    buttons=QDialogButtonBox(QDialogButtonBox.StandardButton.Ok|QDialogButtonBox.StandardButton.Cancel)
    layout.addRow(buttons)
    result=[]

    def accept():
        try:
            result.extend((edit_value(x.text(),"x",metric=projected),
                           edit_value(y.text(),"y",metric=projected)))
        except ValueError:
            error.setText("Введіть чинні координати у вказаній CRS.")
            error.show()
            return
        dialog.accept()

    buttons.accepted.connect(accept)
    buttons.rejected.connect(dialog.reject)
    x.setFocus()
    return tuple(result) if dialog.exec()==QDialog.DialogCode.Accepted else None


class GridPreview(QGraphicsView):
    anchorClicked=pyqtSignal(int)
    anchorMoved=pyqtSignal(int,float,float)
    interiorClicked=pyqtSignal(int)
    interiorMoved=pyqtSignal(int,float,float)
    legendSelected=pyqtSignal(object)
    legendSelectionInvalid=pyqtSignal()
    controlClicked=pyqtSignal(int)
    controlMoved=pyqtSignal(int,float,float)
    controlPlaced=pyqtSignal(float,float)

    def __init__(self,pixmap,render_scale,parent=None):
        super().__init__(parent)
        self.setAccessibleName("Карта з виділеною точкою сітки")
        self.setMinimumSize(265,210)
        self.setDragMode(QGraphicsView.DragMode.NoDrag)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.NoAnchor)
        self.setResizeAnchor(QGraphicsView.ViewportAnchor.AnchorViewCenter)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.viewport().setCursor(Qt.CursorShape.OpenHandCursor)
        self.manual_view=False
        self._press=None
        self._drag=False
        self._pressed_marker=None
        self._marker_offset=QPointF()
        self.anchors=[]
        self.anchor_items=[]
        self.anchor_origins=[]
        self.anchor_displacements=[]
        self.intersections=[]
        self.interior_items=[]
        self.displacements=[]
        self.intersection_origins=[]
        self.controls=[]
        self.control_items=[]
        self.control_mode=False
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.render_scale=float(render_scale)
        self.map_scene=QGraphicsScene(self)
        self.setScene(self.map_scene)
        self.map_item=self.map_scene.addPixmap(pixmap)
        self.map_bounds=self.map_item.boundingRect()
        self.crop_items=[]
        self.legend_item=None
        self.legend_items=[]
        self.legend_selecting=False
        self._legend_anchor=None
        self._legend_press=None
        padx,pady=self.map_bounds.width()/2,self.map_bounds.height()/2
        self.setSceneRect(self.map_bounds.adjusted(-padx,-pady,padx,pady))
        self.target=QGraphicsItemGroup()
        self.target.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIgnoresTransformations)
        self.target.setZValue(10)
        self.map_scene.addItem(self.target)
        for color,width in (("#062432",4),("#5afffd",2)):
            pen=QPen(QColor(color),width)
            ring=QGraphicsEllipseItem(-9,-9,18,18,self.target)
            ring.setPen(pen)
            for coords in ((-17,0,-9,0),(9,0,17,0),(0,-17,0,-9),(0,9,0,17)):
                stroke=QGraphicsLineItem(*coords,self.target)
                stroke.setPen(pen)
        self.target.hide()
        self.focus=None

    def showEvent(self,event):
        super().showEvent(event)
        if not self.manual_view:
            self.refresh()

    def resizeEvent(self,event):
        super().resizeEvent(event)
        if not self.manual_view:
            self.refresh()

    def refresh(self):
        if self.focus is None:
            self.fitInView(self.map_bounds,Qt.AspectRatioMode.KeepAspectRatio)
        else:
            self.zoom_target()

    def fit_whole(self):
        self.manual_view=True
        self.fitInView(self.map_bounds,Qt.AspectRatioMode.KeepAspectRatio)

    def page_to_scene(self,x,y):
        px=min(self.map_bounds.right(),max(self.map_bounds.left(),x*self.render_scale))
        py=min(self.map_bounds.bottom(),max(self.map_bounds.top(),y*self.render_scale))
        return QPointF(px,py)

    def number_badge(self,marker,label,ink,point):
        badge=QGraphicsRectItem(marker)
        badge.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        badge.setPen(QPen(Qt.PenStyle.NoPen))
        badge.setBrush(QBrush(QColor("#17232c")))
        text=QGraphicsSimpleTextItem(label,badge)
        text.setFont(QFont("Sans Serif",9,QFont.Weight.DemiBold))
        text.setBrush(QBrush(QColor(ink)))
        text.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        bounds=text.boundingRect()
        w,h=bounds.width()+6,bounds.height()+2
        # Keep numbers inward near the right edge.
        right=point.x()>self.map_bounds.left()+.90*self.map_bounds.width()
        badge.setPos(-8-w if right else 8,-h/2)
        badge.setRect(0,0,w,h)
        text.setPos(3,1)

    def show_crop(self,box):
        for item in self.crop_items:
            self.map_scene.removeItem(item)
        self.crop_items=[]
        if box is None:
            return
        l,t,r,b=box
        area=QRectF(self.page_to_scene(l,t),self.page_to_scene(r,b)).normalized()
        shade=QPainterPath()
        shade.setFillRule(Qt.FillRule.OddEvenFill)
        shade.addRect(self.map_bounds)
        shade.addRect(area)
        dim=self.map_scene.addPath(shade,QPen(Qt.PenStyle.NoPen),QBrush(QColor(0,0,0,112)))
        pen=QPen(QColor("#ffd166"),2,Qt.PenStyle.DashLine)
        pen.setCosmetic(True)
        boundary=self.map_scene.addRect(area,pen)
        for item,z in ((dim,1),(boundary,2)):
            item.setZValue(z)
            item.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
            self.crop_items.append(item)

    def show_legend(self,boxes):
        for item in self.legend_items:
            self.map_scene.removeItem(item)
        self.legend_items=[]
        for box in boxes:
            l,t,r,b=box
            area=QRectF(self.page_to_scene(l,t),self.page_to_scene(r,b)).normalized()
            pen=QPen(QColor("#be435d"),2,Qt.PenStyle.DashLine)
            pen.setCosmetic(True)
            item=self.map_scene.addRect(area,pen,QBrush(QColor(190,67,93,76)))
            item.setZValue(2.5)
            item.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
            self.legend_items.append(item)

    def show_legend_scene(self,area):
        if area is None:
            if self.legend_item is not None:
                self.legend_item.hide()
            return
        if self.legend_item is None:
            pen=QPen(QColor("#be435d"),2,Qt.PenStyle.DashLine)
            pen.setCosmetic(True)
            self.legend_item=self.map_scene.addRect(
                area,pen,QBrush(QColor(190,67,93,76)))
            self.legend_item.setZValue(2.6)
            self.legend_item.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        else:
            self.legend_item.setRect(area)
            self.legend_item.show()

    def set_legend_selection_mode(self,active):
        self.legend_selecting=active
        self._legend_anchor=None
        self._legend_press=None
        self.show_legend_scene(None)
        self.viewport().setCursor(Qt.CursorShape.CrossCursor if active else Qt.CursorShape.OpenHandCursor)

    def legend_selection_area(self,pos):
        point=self.mapToScene(pos)
        end=QPointF(max(self.map_bounds.left(),min(point.x(),self.map_bounds.right())),
                    max(self.map_bounds.top(),min(point.y(),self.map_bounds.bottom())))
        return QRectF(self._legend_anchor,end).normalized()

    def make_displacement(self):
        line=QGraphicsLineItem()
        line.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        pen=QPen(QColor("#dc2430"),2.5)
        pen.setCosmetic(True)
        line.setPen(pen)
        line.setZValue(3)
        line.hide()
        self.map_scene.addItem(line)
        return line

    def set_anchors(self,points,corrected=None):
        for item in self.anchor_items+self.anchor_displacements:
            self.map_scene.removeItem(item)
        self.anchor_items=[]
        self.anchor_origins=[self.page_to_scene(*p) for p in points]
        self.anchors=list(self.anchor_origins)
        self.anchor_displacements=[self.make_displacement() for _ in self.anchor_origins]
        for row,p in enumerate(self.anchors,start=1):
            item=QGraphicsEllipseItem(-4,-4,8,8)
            item.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIgnoresTransformations)
            item.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
            item.setPen(QPen(QColor("#032a38"),1.25))
            item.setBrush(QColor("#5afffd"))
            item.setPos(p)
            item.setZValue(4)
            self.map_scene.addItem(item)
            self.number_badge(item,str(row),"#9fffff",p)
            self.anchor_items.append(item)
        for row,p in (corrected or {}).items():
            self.move_marker(0,row,self.page_to_scene(*p))

    def set_intersections(self,points):
        for item in self.interior_items+self.displacements:
            self.map_scene.removeItem(item)
        self.interior_items=[]
        self.intersections=[]
        self.displacements=[]
        self.intersection_origins=[]
        for number,marker in enumerate(points,start=1):
            point=self.page_to_scene(marker["x"],marker["y"])
            self.intersections.append(point)
            origin=self.page_to_scene(*marker.get("calculated",(marker["x"],marker["y"])))
            self.intersection_origins.append(origin)
            self.displacements.append(self.make_displacement())
            size=6
            diamond=QPolygonF([QPointF(0,-size),QPointF(size,0),
                               QPointF(0,size),QPointF(-size,0)])
            outline=QGraphicsPolygonItem(diamond)
            outline.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIgnoresTransformations)
            outline.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
            outline.setPen(QPen(QColor("#27233b"),3))
            outline.setPos(point)
            outline.setZValue(5)
            highlight=QGraphicsPolygonItem(diamond,outline)
            highlight.setPen(QPen(QColor("#ffce73"),1.65))
            if marker["measured"]:
                highlight.setBrush(QBrush(QColor("#ffce73")))
            self.map_scene.addItem(outline)
            self.number_badge(outline,f"Т{number}","#ffce73",point)
            self.interior_items.append(outline)
            if marker.get("adjusted"):
                self.update_displacement(number-1,point)

    def set_controls(self,points):
        for item in self.control_items:
            self.map_scene.removeItem(item)
        self.control_items=[]
        self.controls=[]
        for index,(x,y,*_) in enumerate(points,start=1):
            point=self.page_to_scene(x,y)
            item=QGraphicsRectItem(-5,-5,10,10)
            item.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIgnoresTransformations)
            item.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
            item.setBrush(QBrush(QColor("#bb8cff")))
            item.setPen(QPen(QColor("#302344"),1.4))
            item.setPos(point)
            item.setZValue(6)
            self.map_scene.addItem(item)
            self.number_badge(item,f"P{index}","#dec5ff",point)
            self.control_items.append(item)
            self.controls.append(point)

    def set_control_mode(self,enabled):
        self.control_mode=enabled
        self.viewport().setCursor(Qt.CursorShape.CrossCursor if enabled else Qt.CursorShape.OpenHandCursor)

    def marker_list(self,kind):
        return (self.anchors,self.intersections,self.controls)[kind]


    def update_displacement(self,index,point,interior=True):
        origin=(self.intersection_origins if interior else self.anchor_origins)[index]
        line=(self.displacements if interior else self.anchor_displacements)[index]
        line.setLine(origin.x(),origin.y(),point.x(),point.y())
        line.setVisible((point-origin).manhattanLength()>1e-6)

    def move_marker(self,interior,index,point):
        bounds=self.map_bounds
        position=QPointF(min(bounds.right(),max(bounds.left(),point.x())),
                         min(bounds.bottom(),max(bounds.top(),point.y())))
        self.marker_list(interior)[index]=position
        (self.anchor_items,self.interior_items,self.control_items)[interior][index].setPos(position)
        if interior!=2:
            self.update_displacement(index,position,interior)
        return position

    def move_intersection(self,index,point):
        return self.move_marker(1,index,point)

    def hit_at(self,pos):
        hits=[((self.mapFromScene(p)-pos).manhattanLength(),0,i) for i,p in enumerate(self.anchors)]
        hits.extend(((self.mapFromScene(p)-pos).manhattanLength(),1,i)
                    for i,p in enumerate(self.intersections))
        hits.extend(((self.mapFromScene(p)-pos).manhattanLength(),2,i)
                    for i,p in enumerate(self.controls))
        if hits:
            distance,interior,index=min(hits,key=lambda hit:(hit[0],-hit[1]))
            if distance<=16:
                return interior,index
        return None

    def mark(self,x,y,zoom=True):
        if not math.isfinite(x) or not math.isfinite(y):
            return
        self.focus=self.page_to_scene(x,y)
        self.target.setPos(self.focus)
        self.target.show()
        if zoom:
            self.manual_view=True
            self.zoom_target()

    def whole_scale(self):
        return min(max(1,self.viewport().width()-6)/self.map_bounds.width(),
                   max(1,self.viewport().height()-6)/self.map_bounds.height())

    def zoom_target(self):
        whole=self.whole_scale()
        zoom=max(whole,min(5.0,whole*4.5))
        self.resetTransform()
        self.scale(zoom,zoom)
        self.centerOn(self.focus)

    def wheelEvent(self,event):
        delta=event.angleDelta().y() or event.pixelDelta().y()
        if not delta:
            event.ignore()
            return
        current=self.transform().m11()
        target=min(max(current*(1.20 if delta>0 else 1/1.20),
                       self.whole_scale()*.7), max(self.whole_scale()*25,2))
        pos=event.position().toPoint()
        before=self.mapToScene(pos)
        self.scale(target/current,target/current)
        after=self.mapToScene(pos)
        center=self.mapToScene(self.viewport().rect().center())
        self.centerOn(center+before-after)
        self.manual_view=True
        event.accept()

    def mousePressEvent(self,event):
        if self.control_mode and event.button()==Qt.MouseButton.LeftButton:
            event.accept()
            return
        if self.legend_selecting and event.button()==Qt.MouseButton.LeftButton:
            pos=event.position().toPoint()
            point=self.mapToScene(pos)
            if self.map_bounds.contains(point):
                self._legend_anchor=point
                self._legend_press=pos
                self.show_legend_scene(QRectF(point,point))
                self.setFocus(Qt.FocusReason.MouseFocusReason)
            else:
                self.legendSelectionInvalid.emit()
            event.accept()
            return
        if event.button() in (Qt.MouseButton.LeftButton,Qt.MouseButton.MiddleButton):
            self._press=event.position().toPoint()
            self._last=self._press
            self._drag=False
            hit=self.hit_at(self._press) if event.button()==Qt.MouseButton.LeftButton else None
            self._pressed_marker=hit
            if hit is not None:
                interior,index=hit
                self._marker_offset=self.marker_list(interior)[index]-self.mapToScene(self._press)
            self.viewport().setCursor(Qt.CursorShape.SizeAllCursor if self._pressed_marker is not None
                                      else Qt.CursorShape.ClosedHandCursor)
            self.setFocus(Qt.FocusReason.MouseFocusReason)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self,event):
        if self._legend_anchor is not None:
            self.show_legend_scene(self.legend_selection_area(event.position().toPoint()))
            event.accept()
            return
        if self._press is None:
            return super().mouseMoveEvent(event)
        pos=event.position().toPoint()
        if self._drag or (pos-self._press).manhattanLength()>=QApplication.startDragDistance():
            self._drag=True
            self.manual_view=True
            if self._pressed_marker is not None:
                point=self.move_marker(
                    *self._pressed_marker,self.mapToScene(pos)+self._marker_offset)
                self.mark(point.x()/self.render_scale,point.y()/self.render_scale,zoom=False)
            else:
                delta=pos-self._last
                h,v=self.horizontalScrollBar(),self.verticalScrollBar()
                h.setValue(h.value()-delta.x())
                v.setValue(v.value()-delta.y())
            self._last=pos
        event.accept()

    def mouseReleaseEvent(self,event):
        if self.control_mode and event.button()==Qt.MouseButton.LeftButton:
            pos=self.mapToScene(event.position().toPoint())
            if self.map_bounds.contains(pos):
                self.controlPlaced.emit(pos.x()/self.render_scale,pos.y()/self.render_scale)
            event.accept()
            return
        if self.legend_selecting and event.button()==Qt.MouseButton.LeftButton:
            if self._legend_anchor is not None:
                pos=event.position().toPoint()
                area=self.legend_selection_area(pos)
                drawn=(pos-self._legend_press).manhattanLength()>=QApplication.startDragDistance()
                self._legend_anchor=None
                self._legend_press=None
                scale=self.render_scale
                if drawn and area.width()/scale>=2 and area.height()/scale>=2:
                    self.legendSelected.emit(tuple(v/scale for v in
                        (area.left(),area.top(),area.right(),area.bottom())))
                else:
                    self.show_legend_scene(None)
                    self.legendSelectionInvalid.emit()
            event.accept()
            return
        if self._press is None or event.button() not in (Qt.MouseButton.LeftButton,Qt.MouseButton.MiddleButton):
            return super().mouseReleaseEvent(event)
        pos=event.position().toPoint()
        if self._drag and self._pressed_marker is not None:
            interior,index=self._pressed_marker
            point=self.move_marker(interior,index,self.mapToScene(pos)+self._marker_offset)
            signal=(self.anchorMoved,self.interiorMoved,self.controlMoved)[interior]
            signal.emit(index,point.x()/self.render_scale,point.y()/self.render_scale)
        elif not self._drag and event.button()==Qt.MouseButton.LeftButton:
            hit=self.hit_at(pos)
            if hit:
                interior,index=hit
                (self.anchorClicked,self.interiorClicked,self.controlClicked)[interior].emit(index)
        self._press=None
        self._pressed_marker=None
        self.viewport().setCursor(Qt.CursorShape.CrossCursor if self.legend_selecting or self.control_mode
                                  else Qt.CursorShape.OpenHandCursor)
        event.accept()


class GridReview(Captions,QDialog):
    export_requested=pyqtSignal()

    def __init__(self, detected, saved=None, parent=None, *, map_pixmap=None, render_scale=1,embedded=False):
        super().__init__(parent)
        self.embedded=embedded
        self.detected=detected
        self.metric=detected.get("coordinate_mode")=="metres"
        self.pairs=None
        self.rows=[]
        self.interior_points=[]
        self._from_interior=False
        self.setWindowTitle("Перевірка координат сітки")
        self.setObjectName("myGeoReview")
        if embedded:
            self.setWindowFlags(Qt.WindowType.Widget)
        else:
            self.setWindowFlag(Qt.WindowType.WindowMaximizeButtonHint,True)
        self._review_window_geometry=None
        self._review_was_maximized=False
        if not embedded:
            self.resize(1120 if map_pixmap is not None else 810,630)
        layout=QVBoxLayout(self)
        layout.setContentsMargins(16,14,16,12)
        layout.setSpacing(10)
        top_card=role(QWidget(self),"panel")
        self.settings_panel=top_card
        top_layout=QVBoxLayout(top_card)
        top_layout.setContentsMargins(10,7,10,7)
        top_layout.setSpacing(6)
        reference=QHBoxLayout()
        reference.setSpacing(8)
        reference_label=QLabel("Система / проєкція:",top_card)
        reference.addWidget(reference_label)
        self.epsg=QComboBox(top_card)
        self.epsg.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.epsg.setMinimumContentsLength(20)
        reference_label.setBuddy(self.epsg)
        legend=detected.get("legend_crs")
        candidate,status,source=legend or (None,"","")
        automatic=candidate is not None and status=="визначено"
        if self.metric and automatic:
            try:
                auto_grid.metric_grid_reference(candidate)
            except (RuntimeError,ValueError):
                automatic=False
        if (legend or self.metric) and not automatic:
            self.epsg.addItem("Оберіть систему або проєкцію",None)
        for crs,origin in ranked_crs(candidate,metric=self.metric):
            try:
                if self.metric:
                    auto_grid.metric_grid_reference(crs)
                label=auto_grid.crs_label(crs)
            except (RuntimeError,ValueError):
                continue
            self.epsg.addItem(label,crs)
            self.epsg.setItemData(self.epsg.count()-1,origin,Qt.ItemDataRole.ToolTipRole)
        if not legend and not self.metric:
            self.epsg.setCurrentIndex(self.epsg.findData(4326))
        elif automatic:
            index=self.epsg.findData(candidate)
            if index>=0:
                self.epsg.setCurrentIndex(index)
            else:
                automatic=False
                self.epsg.insertItem(0,"Оберіть систему або проєкцію",None)
                self.epsg.setCurrentIndex(0)
        status_text="Не визначено"
        status_details="CRS не підтверджено. Виберіть його перед експортом."
        status_role="muted"
        if legend:
            if automatic:
                status_text="За написами карти"
                status_details=f"Джерело CRS: написи карти ({source})." if source else "Джерело CRS: написи карти."
                status_role="accent"
            elif candidate is not None and status=="визначено лише систему підписів":
                status_text="Перевірте проєкцію"
                status_details="Розпізнано лише CRS підписів. Підтвердьте проєкцію."
            elif status=="потрібно підтвердити":
                status_text="Потрібен вибір"
                status_details="Написи про проєкцію неповні або суперечливі."
        reference.addWidget(self.epsg,1)
        self.catalog_button=QPushButton("Каталог CRS…",top_card)
        self.catalog_button.setToolTip("Вибрати CRS із каталогу QGIS.")
        self.catalog_button.clicked.connect(self.browse_crs_catalog)
        reference.addWidget(self.catalog_button)
        self.projection_status=QLabel(top_card)
        self.projection_status.setObjectName("projectionStatus")
        self.projection_status.setTextFormat(Qt.TextFormat.PlainText)
        self.set_projection_status(status_text,status_details,status_role)
        self.epsg.activated.connect(self.mark_projection_selected)
        reference.addWidget(self.projection_status)
        self.help_shortcut=QShortcut(QKeySequence("F1"),self)
        self.help_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.help_shortcut.activated.connect(self.toggle_edit_help)
        self.fullscreen_shortcut=QShortcut(QKeySequence("F11"),self)
        self.fullscreen_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.fullscreen_shortcut.activated.connect(self.toggle_review_fullscreen)
        self.fullscreen_escape=QShortcut(QKeySequence("Escape"),self)
        self.fullscreen_escape.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.fullscreen_escape.setEnabled(False)
        self.fullscreen_escape.activated.connect(self.escape_fullscreen)
        top_layout.addLayout(reference)
        self.edit_help=role(QLabel(
            "Клацніть рядок для наближення. Для редагування двічі клацніть координату. "
            "Порожня клітинка виключає лінію. Потрібно ≥3 підписи на кожну вісь.",top_card),"muted")
        self.edit_help.setWordWrap(True)
        self.edit_help.hide()
        layout.addWidget(top_card)
        self.table=QTableWidget()
        self.table.setAccessibleDescription("F1 — редагування координат. F11 — повноекранний режим.")
        self.table.setAlternatingRowColors(True)
        self.table.setColumnCount(4)
        self.table.setHorizontalHeaderLabels(["Лінія сітки","Відступ, пт","Зчитано","Координата, м" if self.metric else "Координата, °"])
        header=self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header.setMinimumSectionSize(60)
        for column,width in enumerate((135,135,120,120)):
            self.table.setColumnWidth(column,width)
        for axis,positions in detected["pairs"].items():
            for pos,values in sorted(positions.items()):
                row=self.table.rowCount()
                self.table.insertRow(row)
                self.rows.append((axis,pos))
                if self.metric:
                    title="Східна координата (E)" if axis=="x" else "Північна координата (N)"
                else:
                    title="Довгота (зліва)" if axis=="x" else "Широта (згори)"
                raw=" / ".join(f"{v:.10g}" for v in values) or "не зчитано"
                if len(values)>1:
                    raw="суперечність: "+raw
                unsigned=detected.get("unsigned",{}).get(axis,{}).get(pos,[])
                if not values and unsigned:
                    raw=" / ".join(f"{v:.10g}°" for v in unsigned)+" (без півкулі)"
                for col,text in enumerate((title,f"{pos:.1f}",raw)):
                    item=QTableWidgetItem(text)
                    item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                    item.setToolTip(text)
                    self.table.setItem(row,col,item)
                prior=(saved or {}).get(axis,{}).get(pos,values[0] if len(values)==1 else None)
                text=prior if isinstance(prior,str) else ("" if prior is None else f"{prior:.12g}")
                self.table.setItem(row,3,QTableWidgetItem(text))
        unknown=detected.get("unsigned",{})
        self.direction_boxes={}
        self.inferred=infer_hemispheres(detected) if saved is None else {}
        if any(unknown.values()):
            directions=QHBoxLayout()
            directions.setSpacing(8)
            for axis,legend,positive,negative in (
                    ("x","Довготи без знака:","Східні (E)","Західні (W)"),
                    ("y","Широти без знака:","Північні (N)","Південні (S)")):
                if not unknown.get(axis):
                    continue
                directions.addWidget(QLabel(legend))
                pick=QComboBox()
                pick.setObjectName("hemisphere_"+axis)
                pick.addItem("Оберіть півкулю",0)
                pick.addItem(positive,1)
                pick.addItem(negative,-1)
                pick.activated.connect(lambda _,a=axis,b=pick:self.apply_direction(a,b.currentData()))
                directions.addWidget(pick)
                self.direction_boxes[axis]=pick
            directions.addStretch()
            top_layout.addLayout(directions)
        top_layout.addWidget(self.edit_help)
        self.preview=None
        self.map_split=None
        self.map_expanded=False
        self._normal_split_sizes=None
        self._suggested_crop=None
        self.crop_check=None
        self.legend_check=None
        self._legend_regions=[]
        self._legend_selecting=False
        self._coordinates_exportable=False
        self.control_add=None
        self.control_only=None
        if map_pixmap is not None and not map_pixmap.isNull():
            split=QSplitter(Qt.Orientation.Horizontal,self)
            self.map_split=split
            self.preview=role(GridPreview(map_pixmap,render_scale,split),"map")
            self._from_map=False
            map_panel=role(QWidget(split),"panel")
            box=QVBoxLayout(map_panel)
            box.setContentsMargins(10,8,10,8)
            box.setSpacing(7)
            head=QHBoxLayout()
            guide=QLabel("Блакитні мітки: номери рядків. Коліщатко: масштаб. Перетягуйте мітку або карту.")
            role(guide,"muted")
            guide.setWordWrap(True)
            head.addWidget(guide,1)
            full=QPushButton("Вся карта")
            full.clicked.connect(self.preview.fit_whole)
            head.addWidget(full)
            self.expand_map_btn=QPushButton("Розширити",map_panel)
            self.expand_map_btn.setCheckable(True)
            self.expand_map_btn.setToolTip("Залишити лише карту та її інструменти (Ctrl+M).")
            self.expand_map_btn.toggled.connect(self.toggle_wide_map)
            head.addWidget(self.expand_map_btn)
            self.map_focus_shortcut=QShortcut(QKeySequence("Ctrl+M"),self)
            self.map_focus_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            self.map_focus_shortcut.activated.connect(self.expand_map_btn.toggle)
            box.addLayout(head)
            self.setup_control_tools(box,map_panel)
            box.addWidget(self.preview,1)
            self.export_crop_panel=role(QWidget(map_panel),"toolGroup")
            self.export_crop_panel.setObjectName("exportCropOptions")
            self.export_crop_panel.setAccessibleName("Обрізання GeoTIFF")
            crop_controls=QVBoxLayout(self.export_crop_panel)
            crop_controls.setContentsMargins(9,7,9,7)
            crop_controls.setSpacing(5)
            crop_title=QLabel("Обрізання GeoTIFF",self.export_crop_panel)
            crop_title.setObjectName("exportCropTitle")
            crop_controls.addWidget(crop_title)
            check_row=QHBoxLayout()
            check_row.setSpacing(6)
            self._suggested_crop=suggested_map_crop(detected)
            if self._suggested_crop is not None:
                self.crop_check=role(QCheckBox("Обрізати до рамки",self.export_crop_panel),"cropOption")
                self.crop_check.setToolTip("Зберегти лише ділянку в жовтій рамці.")
                self.crop_check.toggled.connect(self.toggle_crop_preview)
                check_row.addWidget(self.crop_check)
            self.legend_check=role(QCheckBox("Прибрати легенду",self.export_crop_panel),"cropOption")
            self.legend_check.setToolTip("Зробити вибрані ділянки прозорими в GeoTIFF.")
            self.legend_check.toggled.connect(self.toggle_legend)
            check_row.addWidget(self.legend_check)
            check_row.addStretch()
            crop_controls.addLayout(check_row)
            self.legend_hint=role(QLabel(self.export_crop_panel),"muted")
            self.legend_hint.setWordWrap(True)
            self.legend_hint.hide()
            crop_controls.addWidget(self.legend_hint)
            legend_actions=QHBoxLayout()
            legend_actions.setAlignment(Qt.AlignmentFlag.AlignLeft)
            self.legend_add=role(QToolButton(self.export_crop_panel),"mapTool")
            self.legend_add.setText("Додати ділянку")
            self.legend_add.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            self.legend_add.clicked.connect(self.begin_legend_selection)
            self.legend_add.hide()
            legend_actions.addWidget(self.legend_add)
            self.legend_undo=role(QToolButton(self.export_crop_panel),"mapTool")
            self.legend_undo.setText("Скасувати останню")
            self.legend_undo.setToolTip("Скасувати останнє виділення.")
            self.legend_undo.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            self.legend_undo.clicked.connect(self.undo_legend_selection)
            self.legend_undo.hide()
            legend_actions.addWidget(self.legend_undo)
            self.legend_cancel=role(QToolButton(self.export_crop_panel),"mapTool")
            self.legend_cancel.setText("Скасувати вибір")
            self.legend_cancel.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            self.legend_cancel.clicked.connect(self.cancel_legend_selection)
            self.legend_cancel.hide()
            legend_actions.addWidget(self.legend_cancel)
            crop_controls.addLayout(legend_actions)
            box.addWidget(self.export_crop_panel)
            self.preview.legendSelected.connect(self.apply_legend_selection)
            self.preview.legendSelectionInvalid.connect(self.legend_selection_invalid)
            find_interior=getattr(auto_grid,"interior_markers",None)
            if find_interior:
                self.interior_points=find_interior(detected)
            if self.interior_points:
                self.preview.set_intersections(self.interior_points)
                self.preview.interiorClicked.connect(self.select_interior)
                self.preview.interiorMoved.connect(self.adjust_interior)
                legend=QLabel("Т1, Т2…: контрольні перетини. ◆ Знайдений · ◇ Розрахунковий · червона лінія: ручне зміщення.")
                role(legend,"muted")
                legend.setWordWrap(True)
                legend.setToolTip("Перетин ліній координатної сітки.")
                box.addWidget(legend)
            split.addWidget(self.table)
            if self.detected.get("manual_only") and not self.rows:
                self.table.hide()
            split.addWidget(map_panel)
            moved=self.detected.get("manual_anchors",{})
            self.preview.set_anchors([self.anchor_for_row(i,original=True) for i in range(len(self.rows))],
                                     {i:moved[k] for i,k in enumerate(self.rows) if k in moved})
            self.preview.anchorClicked.connect(self.select_from_map)
            self.preview.anchorMoved.connect(self.adjust_anchor)
            self.refresh_intersections()
            split.setChildrenCollapsible(False)
            split.setSizes([540,550])
            layout.addWidget(split,1)
            self.table.currentCellChanged.connect(lambda row,*_:self.focus_row(row))
            self.table.cellClicked.connect(lambda row,_:self.focus_row(row))
        else:
            layout.addWidget(self.table,1)
        self.result_group=QGroupBox("Результат перевірки",self)
        self.result_group.setObjectName("myGeoResult")
        footer=QVBoxLayout(self.result_group)
        summary_row=QHBoxLayout()
        self.validation_label=QLabel()
        self.validation_label.setWordWrap(True)
        self.validation_label.setTextFormat(Qt.TextFormat.PlainText)
        summary_row.addWidget(self.validation_label,1)
        self.details_button=QToolButton(self.result_group)
        self.details_button.setObjectName("myGeoDetails")
        self.details_button.setAccessibleName("Деталі перевірки")
        self.details_button.setAutoRaise(True)
        self.details_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.details_button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.details_button.setCheckable(True)
        self.details_button.toggled.connect(self.toggle_details)
        summary_row.addWidget(self.details_button)
        footer.addLayout(summary_row)
        self.validation_details=role(QLabel(),"muted")
        self.validation_details.setWordWrap(True)
        self.validation_details.setTextFormat(Qt.TextFormat.PlainText)
        self.validation_details.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.validation_details.hide()
        footer.addWidget(self.validation_details)
        self.table.itemChanged.connect(self.on_edit)
        buttons=QDialogButtonBox()
        self.back_button=QPushButton("До карти" if embedded else "Скасувати")
        buttons.addButton(self.back_button,QDialogButtonBox.ButtonRole.RejectRole)
        check=QPushButton("Перерахувати нев’язку")
        check.clicked.connect(self.validate)
        buttons.addButton(check,QDialogButtonBox.ButtonRole.ActionRole)
        self.save_button=QPushButton("Зберегти GeoTIFF…")
        buttons.addButton(self.save_button,QDialogButtonBox.ButtonRole.AcceptRole)
        role(self.save_button,"primary")
        self.save_button.setDefault(True)
        self.save_button.clicked.connect(self.accept_validated)
        buttons.rejected.connect(self.reject)
        footer.addWidget(buttons)
        layout.addWidget(self.result_group)
        style_window(self)
        for axis,sign in self.inferred.items():
            self.direction_boxes[axis].setCurrentIndex(1 if sign==1 else 2)
            self.apply_direction(axis,sign)
        self.epsg.currentIndexChanged.connect(self.validate)
        self.validate()

    def setup_control_tools(self,box,parent):
        bar=QHBoxLayout()
        self.control_add=QPushButton("Додати точку",parent)
        self.control_add.setCheckable(True)
        self.control_add.toggled.connect(self.toggle_control_mode)
        self.control_pick=QComboBox(parent)
        self.control_pick.setAccessibleName("Ручні контрольні точки")
        self.control_pick.currentIndexChanged.connect(self.focus_control)
        self.control_edit=QPushButton("Редагувати",parent)
        self.control_edit.clicked.connect(self.edit_control)
        self.control_remove=QPushButton("Видалити",parent)
        self.control_remove.clicked.connect(self.remove_control)
        self.control_only=QCheckBox("Лише ручні точки",parent)
        self.control_only.setChecked(bool(self.detected.get("manual_only")))
        self.control_only.toggled.connect(self.set_manual_only)
        self.control_hint=QLabel("Клацніть місце контрольної точки на карті.",parent)
        self.control_hint.setWordWrap(True)
        self.control_hint.hide()
        for widget in (self.control_add,self.control_pick,self.control_edit,self.control_remove):
            bar.addWidget(widget)
        bar.addStretch()
        box.addLayout(bar)
        box.addWidget(self.control_only)
        box.addWidget(self.control_hint)
        self.preview.controlPlaced.connect(self.place_control)
        self.preview.controlClicked.connect(self.select_control)
        self.preview.controlMoved.connect(self.move_control)
        self.refresh_controls()

    def refresh_controls(self,index=None):
        points=self.detected.get("control_points",())
        active=self.control_pick.currentIndex() if index is None else index
        self.control_pick.blockSignals(True)
        self.control_pick.clear()
        for i,(_,_,x,y,_) in enumerate(points,start=1):
            self.control_pick.addItem(f"P{i}: {x:.10g}, {y:.10g}")
        self.control_pick.setCurrentIndex(max(0,min(active,len(points)-1)) if points else -1)
        self.control_pick.blockSignals(False)
        for widget in (self.control_pick,self.control_edit,self.control_remove):
            widget.setVisible(bool(points))
        self.control_only.setVisible(bool(points) and bool(self.rows))
        self.preview.set_controls(points)

    def toggle_control_mode(self,enabled):
        if enabled and self.epsg.currentData() is None:
            self.control_add.setChecked(False)
            QMessageBox.information(self,tr("Ручні контрольні точки"),
                                    tr("Спочатку виберіть CRS контрольних точок."))
            return
        if enabled and self._legend_selecting:
            self.cancel_legend_selection()
        self.preview.set_control_mode(enabled)
        self.control_hint.setVisible(enabled)
        if enabled:
            self.preview.setFocus(Qt.FocusReason.OtherFocusReason)

    def set_manual_only(self,enabled):
        self.detected["manual_only"]=enabled
        self.validate()

    def place_control(self,x,y):
        self.control_add.setChecked(False)
        crs=self.epsg.currentData()
        if crs is None:
            return
        points=self.detected.setdefault("control_points",[])
        if any(math.hypot(x-p[0],y-p[1])<.5 for p in points):
            QMessageBox.information(self,tr("Ручні контрольні точки"),tr("Тут уже є ручна точка."))
            return
        values=prompt_control_coordinates(self,crs)
        if values is None:
            return
        points.append((x,y,*values,crs))
        self.refresh_controls(len(points)-1)
        self.focus_control(len(points)-1)
        self.validate()

    def select_control(self,index):
        self.control_pick.setCurrentIndex(index)
        self.focus_control(index)

    def focus_control(self,index):
        points=self.detected.get("control_points",())
        if 0<=index<len(points):
            x,y,*_=points[index]
            self.preview.mark(x,y,zoom=False)

    def move_control(self,index,x,y):
        points=self.detected.get("control_points",())
        if not 0<=index<len(points):
            return
        if not any(i!=index and math.hypot(x-p[0],y-p[1])<.5 for i,p in enumerate(points)):
            points[index]=(x,y,*points[index][2:])
        self.refresh_controls(index)
        self.focus_control(index)
        self.validate()

    def edit_control(self):
        index=self.control_pick.currentIndex()
        points=self.detected.get("control_points",())
        if not 0<=index<len(points):
            return
        x,y,e,n,crs=points[index]
        values=prompt_control_coordinates(self,crs,(e,n))
        if values is not None:
            points[index]=(x,y,*values,crs)
            self.refresh_controls(index)
            self.validate()

    def remove_control(self):
        index=self.control_pick.currentIndex()
        points=self.detected.get("control_points",())
        if 0<=index<len(points):
            points.pop(index)
            if not points and self.rows:
                self.control_only.setChecked(False)
            self.refresh_controls(index)
            if points:
                self.focus_control(self.control_pick.currentIndex())
            else:
                self.preview.target.hide()
                self.preview.focus=None
            self.validate()


    def select_crs(self,crs):
        """Add a vetted catalog choice to the recent choices and select it."""
        try:
            if self.metric:
                auto_grid.metric_grid_reference(crs)
            label=auto_grid.crs_label(crs)
        except (RuntimeError,ValueError):
            return False
        index=self.epsg.findData(crs)
        if index<0:
            self.epsg.addItem(label,crs)
            index=self.epsg.count()-1
        self.epsg.setCurrentIndex(index)
        self.mark_projection_selected(index)
        return True

    def browse_crs_catalog(self):
        from qgis.core import QgsCoordinateReferenceSystem
        from qgis.gui import QgsProjectionSelectionDialog
        selector=QgsProjectionSelectionDialog(self)
        selector.setWindowTitle(tr("Вибір CRS"))
        current=self.epsg.currentData()
        if current is not None:
            try:
                reference=QgsCoordinateReferenceSystem()
                if reference.createFromWkt(auto_grid.spatial_reference(current).ExportToWkt()):
                    selector.setCrs(reference)
            except (RuntimeError,ValueError):
                pass
        if selector.exec()!=QDialog.DialogCode.Accepted:
            return
        selected=selector.crs()
        if not selected.isValid():
            return
        authority=selected.authid()
        if authority.startswith("EPSG:") and authority[5:].isdigit():
            options=(int(authority[5:]),selected.toWkt())
        elif authority and not authority.startswith("USER:"):
            options=(authority,selected.toWkt())
        else:
            options=(selected.toWkt(),)
        for crs in options:
            if self.select_crs(crs):
                return
        QMessageBox.warning(self,system_text("Непридатна система координат"),
            system_text("Для сітки в метрах оберіть проєктовану CRS з одиницями в метрах." if self.metric else
                        "Оберіть двовимірну CRS, сумісну з підписами широти й довготи в градусах."))

    def set_projection_status(self,text,details="",tone="muted"):
        label=self.projection_status
        label.setText(text)
        label.setToolTip(details)
        label.setAccessibleDescription(details)
        role(label,tone)
        label.style().unpolish(label)
        label.style().polish(label)

    def mark_projection_selected(self,_index):
        if self.epsg.currentData() is None:
            self.set_projection_status("Потрібен вибір","Оберіть систему координат за написами карти.")
        else:
            self.set_projection_status("Вибрано вручну","Ручний вибір замінює автоматичний.")

    def toggle_edit_help(self):
        if not self.map_expanded:
            self.edit_help.setVisible(self.edit_help.isHidden())

    def toggle_review_fullscreen(self):
        host=self.window() if self.embedded else self
        view=self.preview
        center=None
        if view is not None and view.manual_view:
            center=view.mapToScene(view.viewport().rect().center())
        if host.isFullScreen():
            if self._review_was_maximized:
                host.showMaximized()
            else:
                host.showNormal()
                if self._review_window_geometry is not None:
                    host.setGeometry(self._review_window_geometry)
        else:
            self._review_window_geometry=host.geometry()
            self._review_was_maximized=host.isMaximized()
            host.showFullScreen()
        if center is not None:
            view.centerOn(center)
        full=host.isFullScreen()
        self.fullscreen_escape.setEnabled(full)

    def toggle_wide_map(self,expanded):
        if self.map_split is None or self.preview is None:
            return
        view=self.preview
        previous_center=view.mapToScene(view.viewport().rect().center())
        manual=view.manual_view
        if expanded:
            self._normal_split_sizes=self.map_split.sizes()
            self.table.hide()
        else:
            self.table.setVisible(bool(self.rows) or not self.detected.get("manual_only"))
            if self._normal_split_sizes:
                self.map_split.setSizes(self._normal_split_sizes)
        self.settings_panel.setVisible(not expanded)
        self.result_group.setVisible(not expanded)
        self.map_expanded=expanded
        self.expand_map_btn.setText("Згорнути" if expanded else "Розширити")
        self.expand_map_btn.setToolTip("Повернути налаштування й таблицю (Esc або Ctrl+M)." if expanded
                                      else "Залишити лише карту та її інструменти (Ctrl+M).")
        if manual:
            view.centerOn(previous_center)

    def escape_fullscreen(self):
        if self.control_add and self.control_add.isChecked():
            self.control_add.setChecked(False)
        elif self._legend_selecting:
            self.cancel_legend_selection()
        else:
            self.toggle_review_fullscreen()

    def keyPressEvent(self,event):
        if self.control_add and self.control_add.isChecked() and event.key()==Qt.Key.Key_Escape:
            self.control_add.setChecked(False)
            event.accept()
            return
        if self._legend_selecting and event.key()==Qt.Key.Key_Escape:
            self.cancel_legend_selection()
            event.accept()
            return
        if event.key()==Qt.Key.Key_F11 or (self.isFullScreen() and event.key()==Qt.Key.Key_Escape):
            self.toggle_review_fullscreen()
            event.accept()
            return
        if self.map_expanded and event.key()==Qt.Key.Key_Escape:
            self.expand_map_btn.setChecked(False)
            event.accept()
            return
        super().keyPressEvent(event)

    @property
    def crop_box(self):
        return self._suggested_crop if self.crop_check and self.crop_check.isChecked() else None

    @property
    def legend_boxes(self):
        """Selected rectangles in PDF page coordinates, independent from cropping."""
        return tuple(self._legend_regions) if self.legend_check and self.legend_check.isChecked() else ()

    def toggle_crop_preview(self,checked):
        self.preview.show_crop(self._suggested_crop if checked else None)
        self.refresh_legend_preview()

    def legend_covers_map(self,regions):
        left,top,right,bottom=self.crop_box or (0,0,self.detected["width"],self.detected["height"])
        masked=rectangle_union_area((max(left,x0),max(top,y0),min(right,x1),min(bottom,y1))
                                    for x0,y0,x1,y1 in regions)
        return masked>=.8*(right-left)*(bottom-top)

    def legend_selection_blocks_export(self):
        regions=self.legend_boxes
        return self._legend_selecting or bool(self.legend_check and self.legend_check.isChecked()
                                              and (not regions or self.legend_covers_map(regions)))

    def toggle_legend(self,checked):
        if checked and not self._legend_regions:
            self.begin_legend_selection()
        else:
            self._legend_selecting=False
            self.preview.set_legend_selection_mode(False)
            self.refresh_legend_preview()

    def begin_legend_selection(self):
        if self.control_add and self.control_add.isChecked():
            self.control_add.setChecked(False)
        if not self.legend_check.isChecked():
            return
        self._legend_selecting=True
        self.preview.set_legend_selection_mode(True)
        self.preview.setFocus(Qt.FocusReason.OtherFocusReason)
        self.refresh_legend_preview()

    def apply_legend_selection(self,region):
        if not self._legend_selecting:
            return
        l,t,r,b=(float(v) for v in region)
        l,t=max(0,l),max(0,t)
        r,b=min(self.detected["width"],r),min(self.detected["height"],b)
        if r-l<2 or b-t<2:
            self.legend_selection_invalid()
            return
        region=(l,t,r,b)
        if self.legend_covers_map((*self._legend_regions,region)):
            self.preview.show_legend_scene(None)
            self.legend_hint.setText("Виділення перекривають майже всю карту. Оберіть меншу ділянку.")
            return
        self._legend_regions.append(region)
        self._legend_selecting=False
        self.preview.set_legend_selection_mode(False)
        self.refresh_legend_preview()

    def legend_selection_invalid(self):
        self.legend_hint.setText("Обведіть прямокутник у межах карти.")

    def cancel_legend_selection(self):
        self._legend_selecting=False
        self.preview.set_legend_selection_mode(False)
        if not self._legend_regions:
            self.legend_check.setChecked(False)
        self.refresh_legend_preview()

    def undo_legend_selection(self):
        if self._legend_regions and not self._legend_selecting:
            self._legend_regions.pop()
            if not self._legend_regions:
                self.legend_check.setChecked(False)
            self.refresh_legend_preview()

    def refresh_legend_preview(self):
        selecting=self._legend_selecting
        regions=self.legend_boxes
        chosen=bool(regions)
        self.preview.show_legend(regions)
        self.legend_add.setVisible(chosen and not selecting)
        self.legend_undo.setVisible(chosen and not selecting)
        self.legend_cancel.setVisible(selecting)
        self.legend_hint.setVisible(selecting or chosen)
        if selecting:
            self.legend_hint.setText("Обведіть елемент легенди. Esc: скасувати.")
        elif chosen:
            if self.legend_covers_map(regions):
                self.legend_hint.setText("Виділення перекривають майже весь експорт. Скасуйте зайве.")
            else:
                self.legend_hint.setText(f"Виділено: {len(regions)}. Рожеві ділянки стануть прозорими в GeoTIFF.")
        self.refresh_export_buttons()

    def anchor_for_row(self,row,original=False):
        axis,pos=self.rows[row]
        moved=self.detected.get("manual_anchors",{}).get((axis,pos))
        if moved is not None and not original:
            return moved
        point=self.detected.get("anchors",{}).get(axis,{}).get(pos)
        if point is None:
            _,top,right,_=self.detected.get(
                "frame",(0,0,self.detected["width"],self.detected["height"]))
            point=(pos,top) if axis=="x" else (right,pos)
        return point

    def focus_row(self,row):
        if self.preview and not self._from_interior and 0<=row<len(self.rows):
            self.preview.mark(*self.anchor_for_row(row),zoom=not self._from_map)

    def select_from_map(self,row):
        if not self.preview or not 0<=row<len(self.rows):
            return
        self._from_map=True
        try:
            self.table.setCurrentCell(row,3)
            self.focus_row(row)
        finally:
            self._from_map=False

    def select_interior(self,index):
        if not self.preview or not 0<=index<len(self.interior_points):
            return
        marker=self.interior_points[index]
        associated={("x",marker["x_pos"]),("y",marker["y_pos"])}
        rows=[row for row,key in enumerate(self.rows) if key in associated]
        if rows:
            sel=self.table.selectionModel()
            flags=QItemSelectionModel.SelectionFlag
            self._from_interior=True
            try:
                sel.clearSelection()
                self.table.setCurrentCell(rows[0],3,flags.NoUpdate)
                for row in rows:
                    sel.select(self.table.model().index(row,3),flags.Select|flags.Rows)
            finally:
                self._from_interior=False
        self.preview.mark(marker["x"],marker["y"],zoom=False)

    def adjust_anchor(self,row,x,y):
        if not self.preview or not 0<=row<len(self.rows):
            return
        key=self.rows[row]
        edits=self.detected.setdefault("manual_anchors",{})
        ox,oy=self.anchor_for_row(row,original=True)
        if math.hypot(x-ox,y-oy)<.1:
            edits.pop(key,None)
            self.preview.move_marker(0,row,self.preview.page_to_scene(ox,oy))
        else:
            edits[key]=(x,y)
        self.refresh_intersections()
        self.select_from_map(row)
        self.validate()

    def refresh_intersections(self):
        if not self.preview or not self.interior_points:
            return
        geometry,moved=auto_grid.adjusted_grid(self.detected,self.detected["pairs"])
        manual=self.detected.get("manual_points",{})
        measured=self.detected.get("measured_points",{})
        for point in self.interior_points:
            k=(point["x_pos"],point["y_pos"])
            shifted=k[0] in moved["x"] or k[1] in moved["y"]
            base=auto_grid.cross_grid(geometry,*k)
            x,y=manual.get(k,base if shifted else measured.get(k,base))
            point.update(x=x,y=y,measured=k in manual or (not shifted and k in measured),
                         adjusted=k in manual)
        self.preview.set_intersections(self.interior_points)

    def adjust_interior(self,index,x,y):
        if not self.preview or not 0<=index<len(self.interior_points):
            return
        marker=self.interior_points[index]
        x=min(self.detected["width"],max(0,x))
        y=min(self.detected["height"],max(0,y))
        self.detected.setdefault("manual_points",{})[(marker["x_pos"],marker["y_pos"])]=(x,y)
        marker.update(x=x,y=y)
        self.preview.move_intersection(index,self.preview.page_to_scene(x,y))
        self.select_interior(index)
        self.validate()

    def apply_direction(self, axis, sign):
        if not sign:
            return
        candidates=self.detected.get("unsigned",{}).get(axis,{})
        signed=self.detected.get("pairs",{}).get(axis,{})
        for row,(a,pos) in enumerate(self.rows):
            options=candidates.get(pos,[])
            if a==axis and len(options)==1 and not signed.get(pos):
                target=self.table.item(row,3)
                # A second selection can correct a previous bulk choice; never replace a manual edit.
                last=target.data(Qt.ItemDataRole.UserRole)
                existing=target.text().strip()
                if not existing or last==existing:
                    text=f"{sign*options[0]:.12g}"
                    target.setData(Qt.ItemDataRole.UserRole,text)
                    target.setText(text)
        self.validate()

    def toggle_details(self,opened):
        self.details_button.setText("Деталі ▾" if opened else "Деталі ▸")
        self.details_button.setToolTip("Згорнути деталі перевірки" if opened else "Розгорнути деталі перевірки")
        self.validation_details.setVisible(opened and bool(self.validation_details.text()))

    def set_result(self,summary,details="",*,state="pending"):
        self.validation_label.setText(summary)
        result_state(self.validation_label,state)
        self.validation_details.setText(details.strip())
        self.details_button.setVisible(bool(details.strip()))
        self.toggle_details(self.details_button.isChecked())

    def on_edit(self,item):
        self.set_export_enabled(False)
        self.set_result("Координати змінено. Перерахуйте нев’язку.")

    def validate(self):
        pairs={"x":{},"y":{}}
        self.pairs=None
        self.set_export_enabled(False)
        try:
            active_rows=() if self.detected.get("manual_only") else self.rows
            for row,(axis,pos) in enumerate(active_rows):
                text=self.table.item(row,3).text().strip()
                if text:
                    try:
                        pairs[axis][pos]=edit_value(text,axis,metric=self.metric)
                    except ValueError as error:
                        raise ValueError(f"Рядок {row+1}: {error}") from error
            if self.epsg.currentData() is None:
                raise ValueError("Спочатку виберіть CRS контрольних точок." if self.detected.get("manual_only")
                                 else "Підтвердьте CRS за написами карти.")
            measure=getattr(auto_grid,"analyze_review",None)
            if measure:
                report=measure(self.detected,pairs,self.epsg.currentData())
            else:
                _,rmse,maximum=validate_pairs(pairs,self.detected["width"],self.detected["height"])
                report={"model":"","rmse_m":rmse,"max_error_m":maximum}
        except ValueError as error:
            notes=[]
            line=getattr(error,"worst_line",None)
            if line in self.rows:
                row_number=self.rows.index(line)+1
                notes.append(f"Рядок №{row_number}: найбільша контрольна нев’язка.")
            label=f"Експорт недоступний. {error}"
            if isinstance(error,auto_grid.ModelMismatch):
                if error.best_m is not None:
                    label=f"Експорт заблоковано · Контрольна нев’язка: {error.best_m:.0f} м · Допуск: {error.limit_m:.0f} м"
                else:
                    label="Експорт недоступний: жодна модель не пройшла перевірку."
                notes.insert(0,str(error))
            notes.append(self.detected.get("warning",""))
            self.set_result(label,"\n".join(n for n in notes if n),state="blocked")
            return False
        source=auto_grid.reference_description(report)
        summary=f"Перевірку пройдено · RMSE: {auto_grid.error_description(report['rmse_m'])}"
        if report.get("reference_source")=="frame_ticks":
            summary+=" · Опора: координатні поділки на рамці"
        if report.get("reference_source")=="manual_controls":
            summary+=f" · Ручні точки: {report['manual_controls']}"
        if not report.get("has_holdout",True):
            summary="Афінна прив’язка за трьома точками · Без незалежної перевірки"
        notes=[f"Модель трансформації: {report['model']}.",
               f"Опорні спостереження: {source.lower()}.",
               f"Середньоквадратична нев’язка (RMSE): {auto_grid.error_description(report['rmse_m'])}.",
               f"Максимальна нев’язка: {auto_grid.error_description(report['max_error_m'])}.",
               ("Нев’язки оцінюють узгодженість опорних даних, а не абсолютну точність."
                if report.get("manual_controls") else
                "Нев’язки оцінюють узгодженість із сіткою, а не абсолютну точність.")]
        if report.get("reference_source")!="manual_controls":
            notes.insert(2,f"Підписи: довготи — {len(pairs['x'])}, широти — {len(pairs['y'])}.")
        if not report.get("has_holdout",True):
            notes.append("Три точки визначають афінну модель, але не дають незалежної перевірки.")
        if self.inferred:
            notes.append("Перевірте півкулі, визначені за порядком підписів.")
        notes.append(self.detected.get("warning",""))
        self.set_result(summary," ".join(n for n in notes if n),state="ready")
        self.pairs=pairs
        self.set_export_enabled(True)
        return True

    def set_export_enabled(self,enabled):
        self._coordinates_exportable=enabled
        self.refresh_export_buttons()

    def refresh_export_buttons(self):
        enabled=self._coordinates_exportable and not self.legend_selection_blocks_export()
        self.save_button.setEnabled(enabled)

    def accept_validated(self):
        if self.legend_selection_blocks_export():
            return
        if self.validate():
            if self.embedded:
                self.export_requested.emit()
            else:
                self.accept()

    def reject(self):
        if self.embedded:
            self.rejected.emit()
        else:
            super().reject()

    def coordinate_edits(self):
        values={"x":{},"y":{}}
        for row,(axis,pos) in enumerate(self.rows):
            values[axis][pos]=self.table.item(row,3).text()
        return values
