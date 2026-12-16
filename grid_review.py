from .diagnostics import log_error
from .language import system_text
"""Qt editor for detected longitude and latitude grid lines."""
import math
import re

from qgis.PyQt.QtCore import QItemSelectionModel, QPointF, QRectF, QSignalBlocker, Qt, pyqtSignal
from qgis.PyQt.QtGui import QBrush, QColor, QFont, QFontMetricsF, QKeySequence, QPainterPath, QPen, QPolygonF, QShortcut
from qgis.PyQt.QtWidgets import (QAbstractItemView,QApplication,QDialog,QDialogButtonBox,QFormLayout,QLineEdit,QGraphicsEllipseItem,QGraphicsItem,
                             QGraphicsItemGroup,QGraphicsLineItem,QGraphicsPolygonItem,QGraphicsRectItem,
                             QGraphicsScene,QGraphicsSimpleTextItem,QHBoxLayout,QHeaderView,QMessageBox,QSizePolicy,QStackedWidget,QTabBar,
                             QTableWidgetItem,QTabWidget,QVBoxLayout)
from . import auto_grid
from .crs_choices import ranked_crs
from .grid_refs import mgrs_zone_for_crs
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


def control_input_crs(crs,coordinate_mode=None):
    """Use the map grid's units and datum, not necessarily its output axes."""
    if coordinate_mode=="metres":
        auto_grid.metric_grid_reference(crs)
        return crs
    ref=auto_grid.spatial_reference(crs)
    if not ref.IsProjected():
        return crs
    base=ref.CloneGeogCS()
    projection=ref.GetAttrValue("PROJECTION") or ""
    wgs84=base.IsSameGeogCS(auto_grid.spatial_reference(4326))
    # Preserve the known Lambert/WGS 84 degree graticule when no labels exist.
    if coordinate_mode!="degrees" and not (projection.startswith("Lambert_Conformal_Conic") and wgs84):
        return crs
    if wgs84:
        return 4326
    code=base.GetAuthorityCode(None)
    if base.GetAuthorityName(None)=="EPSG" and code and code.isdigit():
        return int(code)
    return base.ExportToWkt()


class ControlCoordinateField(QLineEdit):
    commit_requested=pyqtSignal()

    def keyPressEvent(self,event):
        if event.key() in (Qt.Key.Key_Return,Qt.Key.Key_Enter):
            event.accept()
            self.commit_requested.emit()
            return
        super().keyPressEvent(event)


def build_control_form(parent,container,crs,values,submit,cancel):
    panel=role(QWidget(container),"toolGroup")
    layout=QFormLayout(panel)
    layout.addRow(QLabel("Координати контрольної точки",panel))
    pick=None
    if crs is None:
        choice=QHBoxLayout()
        pick=QComboBox(panel)
        pick.addItem("Оберіть систему або проєкцію",None)
        for i in range(parent.epsg.count()):
            key=parent.epsg.itemData(i)
            if key is not None:
                pick.addItem(parent.epsg.itemText(i),key)
        catalog=QPushButton("Каталог CRS…",panel)

        def open_catalog():
            key=parent.pick_crs_from_catalog(panel)
            if key is not None:
                index=pick.findData(key)
                if index<0:
                    pick.addItem(auto_grid.crs_label(key),key)
                    index=pick.count()-1
                pick.setCurrentIndex(index)

        catalog.clicked.connect(open_catalog)
        choice.addWidget(pick,1)
        choice.addWidget(catalog)
        layout.addRow(QLabel("CRS карти:",panel),choice)
    point_crs_name=QLabel(panel)
    point_crs_name.setWordWrap(True)
    layout.addRow(QLabel("CRS точки:",panel),point_crs_name)
    x=ControlCoordinateField(panel)
    y=ControlCoordinateField(panel)
    name_x,name_y=QLabel(panel),QLabel(panel)
    layout.addRow(name_x,x)
    layout.addRow(name_y,y)
    if values is not None:
        for field,value in zip((x,y),values):
            if value is not None:
                field.setText(f"{value:.12g}")
    for field in (x,y):
        field.setMaxLength(48)
    error=QLabel(panel)
    error.setWordWrap(True)
    error.hide()
    layout.addRow(error)

    def selected():
        return pick.currentData() if pick is not None else crs

    def coordinate_reference(key):
        # Editing keeps the original units of points already stored in the map.
        return key if values is not None else parent.point_entry_crs(key)

    def labels():
        key=selected()
        error.hide()
        try:
            input_key=coordinate_reference(key) if key is not None else None
            ref=auto_grid.spatial_reference(input_key) if input_key is not None else None
        except ValueError as exc:
            error.setText(str(exc))
            error.show()
            ref=None
        if ref is None:
            point_crs_name.setText("—")
            name_x.setText("X")
            name_y.setText("Y")
            x.setEnabled(False)
            y.setEnabled(False)
            return
        point_crs_name.setText(auto_grid.crs_label(input_key))
        projected=bool(ref.IsProjected())
        unit_name=ref.GetLinearUnitsName() if projected else None
        if projected and math.isclose(ref.GetLinearUnits(),1.,rel_tol=1e-8):
            unit_name="m"
        unit=f" [{unit_name}]" if unit_name else ""
        name_x.setText(("Східна координата (E)" if projected else "Довгота, °")+unit)
        name_y.setText(("Північна координата (N)" if projected else "Широта, °")+unit)
        x.setEnabled(True)
        y.setEnabled(True)

    if pick is not None:
        pick.currentIndexChanged.connect(labels)
    labels()
    buttons=QDialogButtonBox(QDialogButtonBox.StandardButton.Ok|QDialogButtonBox.StandardButton.Cancel)
    layout.addRow(buttons)

    def accept():
        key=selected()
        if key is None:
            error.setText("Оберіть CRS точки.")
            error.show()
            return
        try:
            projected=bool(auto_grid.spatial_reference(coordinate_reference(key)).IsProjected())
        except ValueError as exc:
            error.setText(str(exc))
            error.show()
            return
        try:
            result=(edit_value(x.text(),"x",metric=projected),
                    edit_value(y.text(),"y",metric=projected))
        except ValueError:
            error.setText("Введіть чинні координати у вказаній CRS.")
            error.show()
            return
        submit((*result,key))

    ok=buttons.button(QDialogButtonBox.StandardButton.Ok)
    ok.setAutoDefault(False)
    ok.setDefault(False)
    buttons.accepted.connect(accept)
    buttons.rejected.connect(cancel)
    x.commit_requested.connect(accept)
    y.commit_requested.connect(accept)
    return panel,pick if pick is not None else x


class GridPreview(QGraphicsView):
    anchorClicked=pyqtSignal(int)
    anchorMoved=pyqtSignal(int,float,float)
    interiorClicked=pyqtSignal(int)
    interiorMoved=pyqtSignal(int,float,float)
    legendSelected=pyqtSignal(object)
    legendResized=pyqtSignal(int,object)
    legendSelectionInvalid=pyqtSignal()
    controlClicked=pyqtSignal(int)
    emptyMapClicked=pyqtSignal()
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
        self.navigation_only=False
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
        self._legend_resize=None
        self.viewport().setMouseTracking(True)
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

    def scrollContentsBy(self,dx,dy):
        super().scrollContentsBy(dx,dy)
        if getattr(self,"edge_layouts",()):
            # These labels are pinned to the visible map, not to scene pixels
            # that the view can simply shift during a scrollbar update.
            self.viewport().update()

    def visible_grid_captions(self):
        """Return unobstructed caption boxes in viewport coordinates."""
        if not getattr(self,"edge_layouts",()):
            return []
        transform=self.viewportTransform()
        viewport=QRectF(self.viewport().rect())
        visible_scene=self.mapToScene(self.viewport().rect()).boundingRect().intersected(self.map_bounds)
        scale=self.render_scale
        visible=(visible_scene.left()/scale,visible_scene.top()/scale,
                 visible_scene.right()/scale,visible_scene.bottom()/scale)
        metrics=QFontMetricsF(QFont("Sans Serif",9,QFont.Weight.DemiBold))
        height=math.ceil(metrics.height())+4
        by_line=[]
        for index,(axis,frame,slope,_,captions,estimate) in enumerate(self.edge_layouts):
            if not (captions or estimate) or not self.anchor_items[index].isVisible():
                continue
            clipped=(max(frame[0],visible[0]),max(frame[1],visible[1]),
                     min(frame[2],visible[2]),min(frame[3],visible[3]))
            left,top,right,bottom=clipped
            if left>=right or top>=bottom:
                continue
            x,y=self.anchors[index].x()/scale,self.anchors[index].y()/scale
            offset=x-slope*y if axis=="x" else y-slope*x
            edges=auto_grid.grid_frame_exits(axis,(slope,offset),clipped)
            if not edges:
                continue
            available=transform.mapRect(QRectF(left*scale,top*scale,
                                               (right-left)*scale,(bottom-top)*scale))
            available=available.intersected(viewport).adjusted(3,3,-3,-3)
            if available.height()<height or available.width()<20:
                continue
            box_options=[]
            for x,y,_ in edges:
                across=y if axis=="x" else x
                near,far=(frame[1],frame[3]) if axis=="x" else (frame[0],frame[2])
                original=(captions.get(0) if abs(across-near)<1e-6 else
                          captions.get(1) if abs(across-far)<1e-6 else None)
                approximate=estimate or captions.get(0) or captions.get(1)
                if not (original or approximate):
                    continue
                text=original or f"≈ {approximate}"
                text=metrics.elidedText(text,Qt.TextElideMode.ElideRight,
                                        max(0,math.floor(available.width()-8)))
                width=math.ceil(metrics.horizontalAdvance(text))+8
                point=transform.map(QPointF(x*scale,y*scale))
                side=min(((abs(point.y()-available.top()),"top"),
                          (abs(point.y()-available.bottom()),"bottom"),
                          (abs(point.x()-available.left()),"left"),
                          (abs(point.x()-available.right()),"right")))[1]
                cx=point.x()-width/2
                cy=point.y()-height/2
                if side=="left":
                    cx=available.left()+4
                elif side=="right":
                    cx=available.right()-width-4
                elif side=="top":
                    cy=available.top()+4
                else:
                    cy=available.bottom()-height-4
                cx=min(max(cx,available.left()),available.right()-width)
                cy=min(max(cy,available.top()),available.bottom()-height)
                box=QRectF(cx,cy,width,height)
                if available.contains(box):
                    box_options.append((index,text,box,bool(original)))
            if box_options:
                by_line.append(sorted(box_options,key=lambda item:not item[3]))
        placed=[]
        occupied=set()
        represented=set()

        def add(candidate):
            index,_,box,_=candidate
            key=(index,box.x(),box.y())
            if key in occupied or any(box.adjusted(-3,-2,3,2).intersects(p[2]) for p in placed):
                return False
            placed.append(candidate)
            occupied.add(key)
            represented.add(index)
            return True

        # Give printed text precedence over estimates, then give every
        # remaining line one label before filling its opposite end.
        for options in by_line:
            for candidate in options:
                if candidate[3]:
                    add(candidate)
        for options in by_line:
            if options[0][0] not in represented:
                for candidate in options:
                    if add(candidate):
                        break
        for options in by_line:
            for candidate in options:
                add(candidate)
        return placed

    def drawForeground(self,painter,rect):
        super().drawForeground(painter,rect)
        captions=self.visible_grid_captions()
        if not captions:
            return
        painter.save()
        painter.resetTransform()
        painter.setFont(QFont("Sans Serif",9,QFont.Weight.DemiBold))
        for _,text,box,original in captions:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor("#17232c"))
            painter.drawRoundedRect(box,3,3)
            painter.setPen(QColor("#9fffff" if original else "#c0cbd1"))
            painter.drawText(box,Qt.AlignmentFlag.AlignCenter,text)
        painter.restore()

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
        self._legend_resize=None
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

    def legend_resize_hit(self,pos):
        if self.legend_selecting or self.control_mode or self.navigation_only:
            return None
        tolerance=7
        best=None
        for index in reversed(range(len(self.legend_items))):
            rect=self.legend_items[index].rect()
            a=self.mapFromScene(rect.topLeft())
            b=self.mapFromScene(rect.bottomRight())
            x,y=pos.x(),pos.y()
            if not (a.x()-tolerance<=x<=b.x()+tolerance and a.y()-tolerance<=y<=b.y()+tolerance):
                continue
            hx=min((-1,1),key=lambda side:abs(x-(a.x() if side<0 else b.x())))
            hy=min((-1,1),key=lambda side:abs(y-(a.y() if side<0 else b.y())))
            dx=abs(x-(a.x() if hx<0 else b.x()))
            dy=abs(y-(a.y() if hy<0 else b.y()))
            hx=hx if dx<=tolerance else 0
            hy=hy if dy<=tolerance else 0
            if not (hx or hy):
                continue
            score=min(dx,dy)
            if best is None or score<best[0]:
                best=(score,index,hx,hy)
        return None if best is None else best[1:]

    @staticmethod
    def legend_resize_cursor(hx,hy):
        if hx and hy:
            return Qt.CursorShape.SizeFDiagCursor if hx==hy else Qt.CursorShape.SizeBDiagCursor
        return Qt.CursorShape.SizeHorCursor if hx else Qt.CursorShape.SizeVerCursor

    def legend_resize_rect(self,pos):
        index,hx,hy,rect,origin=self._legend_resize
        delta=self.mapToScene(pos)-origin
        left,top,right,bottom=rect.left(),rect.top(),rect.right(),rect.bottom()
        width=2.*self.render_scale
        if hx<0:
            left=max(self.map_bounds.left(),min(right-width,left+delta.x()))
        elif hx>0:
            right=min(self.map_bounds.right(),max(left+width,right+delta.x()))
        if hy<0:
            top=max(self.map_bounds.top(),min(bottom-width,top+delta.y()))
        elif hy>0:
            bottom=min(self.map_bounds.bottom(),max(top+width,bottom+delta.y()))
        return QRectF(QPointF(left,top),QPointF(right,bottom))

    def cancel_legend_resize(self):
        if self._legend_resize is None:
            return False
        index,_,_,rect,_=self._legend_resize
        self._legend_resize=None
        self.legend_items[index].setRect(rect)
        self.viewport().setCursor(Qt.CursorShape.OpenHandCursor)
        return True

    def keyPressEvent(self,event):
        if event.key()==Qt.Key.Key_Escape and self.cancel_legend_resize():
            event.accept()
            return
        super().keyPressEvent(event)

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

    def decorate_edge_marker(self,item,position,text,estimate):
        badge=text or (f"≈ {estimate}" if estimate else "≈")
        align_right=position.x()>self.map_bounds.left()+.90*self.map_bounds.width()
        style=(bool(text),badge,align_right)
        if item.data(0)==style:
            return
        item.setData(0,style)
        for child in item.childItems():
            self.map_scene.removeItem(child)
        pen=QPen(QColor("#032a38" if text else "#8ba8b0"),1.25)
        if not text:
            pen.setStyle(Qt.PenStyle.DashLine)
        item.setPen(pen)
        item.setBrush(QBrush(QColor("#5afffd")) if text else QBrush())
        if badge:
            self.number_badge(item,badge,"#9fffff" if text else "#c0cbd1",position)
            if getattr(self,"edge_layouts",()):
                for child in item.childItems():
                    child.hide()  # foreground draws the viewport-aware version

    def set_anchors(self,points,corrected=None,opposite=None,primary_text=None,axes=None,estimates=None,
                    *,edge_layouts=None):
        for item in self.anchor_items+self.anchor_displacements+getattr(self,"opposite_items",[]):
            self.map_scene.removeItem(item)
        self.anchor_items=[]
        self.opposite_items=[]
        self.opposite_origins=[]
        self.anchor_axes=list(axes or ())
        self.edge_layouts=list(edge_layouts or ())
        self.anchor_origins=[self.page_to_scene(*p) for p in points]
        self.anchors=list(self.anchor_origins)
        self.anchor_displacements=[self.make_displacement() for _ in self.anchor_origins]

        def marker(p,text,estimate):
            item=QGraphicsEllipseItem(-4,-4,8,8)
            item.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIgnoresTransformations)
            item.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
            item.setPos(p)
            item.setZValue(4)
            self.map_scene.addItem(item)
            self.decorate_edge_marker(item,p,text,estimate)
            return item

        for index,p in enumerate(self.anchors):
            text=primary_text[index] if primary_text else None
            estimate=estimates[index] if estimates else None
            first=marker(p,text,estimate)
            self.anchor_items.append(first)
            if opposite is not None:
                other=opposite[index]
                q=self.page_to_scene(*other[:2]) if other else p
                self.opposite_origins.append(q)
                second=marker(q,other[2] if other else None,estimate)
                self.opposite_items.append(second)
                if other is None:
                    first.hide()
                    second.hide()

        for row,p in (corrected or {}).items():
            self.move_marker(0,row,self.page_to_scene(*p))
        self.viewport().update()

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
            ink="#d8b1ff" if marker.get("adjusted") else "#ffce73"
            highlight.setPen(QPen(QColor(ink),1.65))
            if marker["measured"]:
                highlight.setBrush(QBrush(QColor(ink)))
            self.map_scene.addItem(outline)
            self.number_badge(outline,str(number),ink,point)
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
            self.number_badge(item,str(len(self.intersections)+index),"#dec5ff",point)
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
        if interior==0 and index<len(getattr(self,"edge_layouts",())):
            axis,frame,slope,primary_index,captions,estimate=self.edge_layouts[index]
            x,y=position.x()/self.render_scale,position.y()/self.render_scale
            intercept=x-slope*y if axis=="x" else y-slope*x
            exits=auto_grid.grid_frame_exits(axis,(slope,intercept),frame)
            other=self.opposite_items[index]
            other.setVisible(bool(exits))
            if exits:
                px,py,side=exits[1-primary_index]
                q=self.page_to_scene(px,py)
                other.setPos(q)
                self.decorate_edge_marker(other,q,captions.get(side),estimate)
            self.viewport().update()
        if interior!=2:
            self.update_displacement(index,position,interior)
        return position

    def move_intersection(self,index,point):
        return self.move_marker(1,index,point)

    def hit_at(self,pos):
        hits=[((self.mapFromScene(p)-pos).manhattanLength(),0,i) for i,p in enumerate(self.anchors)
              if self.anchor_items[i].isVisible()]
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
        if event.button()==Qt.MouseButton.LeftButton:
            pos=event.position().toPoint()
            hit=self.legend_resize_hit(pos)
            if hit is not None:
                index,hx,hy=hit
                self._legend_resize=(index,hx,hy,QRectF(self.legend_items[index].rect()),self.mapToScene(pos))
                self.viewport().setCursor(self.legend_resize_cursor(hx,hy))
                self.setFocus(Qt.FocusReason.MouseFocusReason)
                event.accept()
                return
        if event.button() in (Qt.MouseButton.LeftButton,Qt.MouseButton.MiddleButton):
            self._press=event.position().toPoint()
            self._last=self._press
            self._drag=False
            hit=(self.hit_at(self._press) if event.button()==Qt.MouseButton.LeftButton
                 and not self.navigation_only else None)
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
        if self._legend_resize is not None:
            self.legend_items[self._legend_resize[0]].setRect(self.legend_resize_rect(event.position().toPoint()))
            event.accept()
            return
        if self._legend_anchor is not None:
            self.show_legend_scene(self.legend_selection_area(event.position().toPoint()))
            event.accept()
            return
        if self._press is None:
            hit=self.legend_resize_hit(event.position().toPoint())
            if hit is not None:
                self.viewport().setCursor(self.legend_resize_cursor(*hit[1:]))
            elif not (self.legend_selecting or self.control_mode):
                self.viewport().setCursor(Qt.CursorShape.OpenHandCursor)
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
        if self._legend_resize is not None and event.button()==Qt.MouseButton.LeftButton:
            index,_,_,old,_=self._legend_resize
            rect=self.legend_resize_rect(event.position().toPoint())
            self._legend_resize=None
            self.legend_items[index].setRect(rect)
            self.viewport().setCursor(Qt.CursorShape.OpenHandCursor)
            if rect!=old:
                scale=self.render_scale
                self.legendResized.emit(index,tuple(v/scale for v in
                    (rect.left(),rect.top(),rect.right(),rect.bottom())))
            event.accept()
            return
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
        elif not self._drag and event.button()==Qt.MouseButton.LeftButton and not self.navigation_only:
            hit=self.hit_at(pos)
            if hit:
                interior,index=hit
                (self.anchorClicked,self.interiorClicked,self.controlClicked)[interior].emit(index)
            else:
                self.emptyMapClicked.emit()
        self._press=None
        self._pressed_marker=None
        self.viewport().setCursor(Qt.CursorShape.CrossCursor if self.legend_selecting or self.control_mode
                                  else Qt.CursorShape.OpenHandCursor)
        event.accept()


class EqualReviewTabBar(QTabBar):
    """Divide the bar into equally wide tabs, eliding labels if needed."""
    def tabSizeHint(self,index):
        size=super().tabSizeHint(index)
        if self.count():
            share,extra=divmod(self.width(),self.count())
            size.setWidth(share+int(index<extra))
        return size

    def minimumTabSizeHint(self,index):
        return self.tabSizeHint(index)


class EqualReviewTabs(QTabWidget):
    def __init__(self,parent):
        super().__init__(parent)
        bar=EqualReviewTabBar(self)
        bar.setElideMode(Qt.TextElideMode.ElideRight)
        bar.setUsesScrollButtons(False)
        self.setTabBar(bar)
        self.setSizePolicy(QSizePolicy.Policy.Ignored,QSizePolicy.Policy.Expanding)

    def resizeEvent(self,event):
        self.tabBar().setFixedWidth(self.contentsRect().width())
        super().resizeEvent(event)


class GridReview(Captions,QDialog):
    grid_add_label="Додати лінію сітка"
    grid_cancel_label="Скасувати додавання лінії"
    point_add_label="Додати точку"
    point_cancel_label="Скасувати додавання"

    export_requested=pyqtSignal()
    mgrs_square_requested=pyqtSignal()

    def __init__(self, detected, saved=None, parent=None, *, map_pixmap=None, render_scale=1,embedded=False):
        super().__init__(parent)
        self.embedded=embedded
        self.control_entry=None
        self.grid_line_entry=None
        self.grid_selection=None
        self.detected=detected
        self.metric=detected.get("coordinate_mode")=="metres"
        self.pairs=None
        self.over_limit_report=None
        self.allow_high_residual_export=False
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
        reference_label=QLabel("CRS / сітка карти:",top_card)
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
            detail=f"{label}\n{origin}" if crs==auto_grid.LAMBERT_31 else origin
            self.epsg.setItemData(self.epsg.count()-1,detail,Qt.ItemDataRole.ToolTipRole)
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
        # MGRS is a grid notation. Keep the real projected CRS in UserRole
        # and give the MGRS choice its own index, even if it uses a listed UTM CRS.
        self.mgrs_index=-1
        if embedded:
            zone=detected.get("mgrs_epsg")
            mgrs_confirmed=(automatic and zone is not None
                            and mgrs_zone_for_crs(candidate)==zone)
            self.mgrs_index=self.epsg.count()
            title=f"MGRS · {auto_grid.crs_label(zone)}" if mgrs_confirmed else "MGRS"
            self.epsg.addItem(title,zone if mgrs_confirmed else None)
            self.epsg.setItemData(self.mgrs_index,
                "MGRS — позначення сітки. Для експорту потрібна зона WGS 84 / UTM.",
                Qt.ItemDataRole.ToolTipRole)
            if mgrs_confirmed:
                self.epsg.setCurrentIndex(self.mgrs_index)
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
        self.mgrs_btn=QPushButton("Квадрат MGRS…",top_card)
        self.mgrs_btn.setToolTip("Вкажіть зону й квадрат зі своєї карти для скорочених підписів.")
        self.mgrs_btn.clicked.connect(lambda: self.mgrs_square_requested.emit())
        reference.addWidget(self.mgrs_btn)
        self.epsg.currentIndexChanged.connect(self.update_mgrs_button)
        self.update_mgrs_button()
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
        self._configure_scroll(self.table)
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
                self.append_grid_row(axis,pos,values,saved,
                                     manual=(axis,pos) in detected.get("manual_line_samples",{}))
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
        self.review_area=None
        self.map_panel=None
        self.map_expanded=False
        self._suggested_crop=None
        self.crop_check=None
        self.legend_check=None
        self._legend_regions=[]
        self._legend_selecting=False
        self._coordinates_exportable=False
        self.control_add=None
        self.control_only=None
        self.setup_point_table()
        if map_pixmap is not None and not map_pixmap.isNull():
            self.review_area=QWidget(self)
            panels=QHBoxLayout(self.review_area)
            panels.setContentsMargins(0,0,0,0)
            panels.setSpacing(8)
            map_panel=role(QWidget(self.review_area),"panel")
            self.map_panel=map_panel
            map_panel.setSizePolicy(QSizePolicy.Policy.Ignored,QSizePolicy.Policy.Expanding)
            self.preview=role(GridPreview(map_pixmap,render_scale,map_panel),"map")
            self._from_map=False
            box=QVBoxLayout(map_panel)
            box.setContentsMargins(10,8,10,8)
            box.setSpacing(7)
            head=QHBoxLayout()
            guide=QLabel("Крайові мітки: підписи з карти. ≈ — ймовірне значення, якщо його відомо. "
                         "Коліщатко: масштаб. Перетягуйте мітку або карту.")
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
            self.preview.legendResized.connect(self.resize_legend_region)
            self.preview.legendSelectionInvalid.connect(self.legend_selection_invalid)
            find_interior=getattr(auto_grid,"interior_markers",None)
            if find_interior:
                self.interior_points=find_interior(detected)
            self.preview.interiorClicked.connect(self.select_interior)
            self.preview.interiorMoved.connect(self.adjust_interior)
            self.grid_add.setEnabled(True)
            self.point_legend=role(QLabel(
                "◆ Знайдені · ◇ Ймовірні · ■ Ручні · червона лінія: зміщення"),"muted")
            self.point_legend.setWordWrap(True)
            self.point_legend.setToolTip(
                "Ймовірні точки обчислено за лініями сітки, але не підтверджено на зображенні.")
            box.addWidget(self.point_legend)
            panels.addWidget(self.review_tabs,1)
            panels.addWidget(map_panel,1)
            self.refresh_grid_anchors()
            self.preview.anchorClicked.connect(self.select_from_map)
            self.preview.anchorMoved.connect(self.adjust_anchor)
            self.refresh_intersections()
            layout.addWidget(self.review_area,1)
            self.table.currentCellChanged.connect(lambda row,*_:self.focus_row(row))
            self.table.cellClicked.connect(lambda row,_:self.focus_row(row))
        else:
            layout.addWidget(self.review_tabs,1)
        self.refresh_point_table()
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
        check.clicked.connect(lambda: self.validate(log_failure=True))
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

    @staticmethod
    def _configure_scroll(table):
        table.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        table.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        table.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        table.setSizeAdjustPolicy(QAbstractItemView.SizeAdjustPolicy.AdjustIgnored)

    def setup_point_table(self):
        self.review_tabs=EqualReviewTabs(self)
        self.review_tabs.setObjectName("myGeoReviewLists")
        self.points_table=QTableWidget()
        self.points_table.setObjectName("myGeoControlPointList")
        self._configure_scroll(self.points_table)
        self.points_table.setAlternatingRowColors(True)
        self.points_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.points_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.points_table.setEditTriggers(QAbstractItemView.EditTrigger.DoubleClicked |
                                          QAbstractItemView.EditTrigger.EditKeyPressed)
        self.points_table.verticalHeader().hide()
        self.points_table.setColumnCount(5)
        self.points_table.setHorizontalHeaderLabels(["Точка","Тип","X","Y","CRS"])
        header=self.points_table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header.setMinimumSectionSize(52)
        for column,width in enumerate((58,115,106,106,115)):
            self.points_table.setColumnWidth(column,width)
        self.points_table.currentCellChanged.connect(lambda row,*_:self.focus_point_row(row))
        self.points_table.cellClicked.connect(lambda row,_:self.focus_point_row(row))
        self.points_table.itemChanged.connect(self.edit_point_cell)
        grid_page=QWidget(self.review_tabs)
        grid_layout=QVBoxLayout(grid_page)
        grid_layout.setContentsMargins(0,0,0,0)
        toolbar=QHBoxLayout()
        self.grid_add=QPushButton(self.grid_add_label,grid_page)
        self.grid_add.setEnabled(False)
        self.grid_add.clicked.connect(self.begin_grid_line)
        self.grid_add.setToolTip("Введіть координату й позначте дві точки на лінії карти.")
        toolbar.addWidget(self.grid_add)
        self.grid_hint=QLabel(grid_page)
        self.grid_hint.setWordWrap(True)
        self.grid_hint.hide()
        toolbar.addWidget(self.grid_hint,1)
        self.grid_body=QStackedWidget(grid_page)
        self.grid_body.addWidget(self.table)
        self.grid_empty_help=QWidget(self.grid_body)
        help_layout=QVBoxLayout(self.grid_empty_help)
        help_layout.setContentsMargins(12,12,12,12)
        title=role(QLabel("Координатну сітку не виявлено",self.grid_empty_help),"accent")
        font=title.font()
        font.setBold(True)
        title.setFont(font)
        help_layout.addWidget(title)
        for text in (
                "Якщо на карті видно підписи сітки, повторіть зчитування або додайте лінії вручну у вкладці «Координатна сітка».",
                "Якщо сітки немає або підписи нечитабельні, відкрийте «Контрольні точки» → «Додати точку». Позначте на карті щонайменше три точки з відомими координатами, які не лежать на одній прямій. Для незалежної перевірки додайте четверту точку."):
            label=QLabel(text,self.grid_empty_help)
            label.setWordWrap(True)
            label.setTextFormat(Qt.TextFormat.PlainText)
            help_layout.addWidget(label)
        help_layout.addStretch()
        self.grid_body.addWidget(self.grid_empty_help)
        self.grid_body.setCurrentWidget(self.table if self.rows or self.detected.get("manual_only")
                                        else self.grid_empty_help)
        grid_layout.addWidget(self.grid_body,1)
        grid_layout.addLayout(toolbar)
        self.grid_form=role(QWidget(grid_page),"toolGroup")
        form=QVBoxLayout(self.grid_form)
        fields=QHBoxLayout()
        self.grid_axis=QComboBox(self.grid_form)
        self.grid_axis.setAccessibleName("Лінія сітки")
        self.grid_axis.addItem("Східна координата (E)" if self.metric else "Довгота","x")
        self.grid_axis.addItem("Північна координата (N)" if self.metric else "Широта","y")
        self.grid_value=ControlCoordinateField(self.grid_form)
        units="Координата, м" if self.metric else "Координата, °"
        self.grid_value.setAccessibleName(tr(units))
        self.grid_value.setPlaceholderText(tr(units))
        self.grid_value.commit_requested.connect(self.submit_grid_line)
        self.grid_continue=QPushButton("Вибрати на карті",self.grid_form)
        self.grid_continue.setAutoDefault(False)
        self.grid_continue.clicked.connect(self.submit_grid_line)
        fields.addWidget(self.grid_axis)
        fields.addWidget(self.grid_value,1)
        fields.addWidget(self.grid_continue)
        form.addLayout(fields)
        self.grid_error=role(QLabel(self.grid_form),"muted")
        self.grid_error.setWordWrap(True)
        self.grid_error.hide()
        form.addWidget(self.grid_error)
        self.grid_form.hide()
        grid_layout.addWidget(self.grid_form)
        self.grid_tab=self.review_tabs.addTab(grid_page,tr("Координатна сітка"))
        self.points_page=QWidget(self.review_tabs)
        points_layout=QVBoxLayout(self.points_page)
        points_layout.setContentsMargins(0,0,0,0)
        points_layout.addWidget(self.points_table,1)
        self.point_footer=QHBoxLayout()
        points_layout.addLayout(self.point_footer)
        self.points_tab=self.review_tabs.addTab(self.points_page,tr("Контрольні точки"))
        if self.detected.get("manual_only"):
            self.review_tabs.setCurrentIndex(self.points_tab)
        self.point_keys=[]

    def append_grid_row(self,axis,pos,values,saved=None,*,manual=False):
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
        unsigned=self.detected.get("unsigned",{}).get(axis,{}).get(pos,[])
        if not values and unsigned:
            raw=" / ".join(f"{v:.10g}°" for v in unsigned)+" (без півкулі)"
        if manual:
            raw="Вручну"
        for col,text in enumerate((title,f"{pos:.1f}",raw)):
            item=QTableWidgetItem(text)
            item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            item.setToolTip(text)
            self.table.setItem(row,col,item)
        prior=(saved or {}).get(axis,{}).get(pos,values[0] if len(values)==1 else None)
        text=prior if isinstance(prior,str) else ("" if prior is None else f"{prior:.12g}")
        self.table.setItem(row,3,QTableWidgetItem(text))

    def begin_grid_line(self):
        if not self.preview or self.control_entry is not None:
            return
        if self.grid_line_entry is not None or not self.grid_form.isHidden():
            self.cancel_grid_line()
            return
        if self.control_add.isChecked():
            self.control_add.setChecked(False)
        if self._legend_selecting:
            self.cancel_legend_selection()
        self.grid_value.clear()
        self.grid_error.hide()
        self.grid_form.show()
        self.grid_add.setText(self.grid_cancel_label)
        self.refresh_export_buttons()
        self.grid_value.setFocus(Qt.FocusReason.OtherFocusReason)

    def submit_grid_line(self):
        if self.grid_form.isHidden():
            return
        axis=self.grid_axis.currentData()
        try:
            coordinate=edit_value(self.grid_value.text(),axis,metric=self.metric)
            for row,(family,_) in enumerate(self.rows):
                if family!=axis:
                    continue
                try:
                    existing=edit_value(self.table.item(row,3).text(),axis,metric=self.metric)
                except ValueError:
                    continue
                if abs(existing-coordinate)<1e-9:
                    raise ValueError("Лінія з цією координатою вже є в таблиці.")
        except ValueError as err:
            self.grid_error.setText(str(err))
            self.grid_error.show()
            return
        self.grid_form.hide()
        self.start_grid_line(axis,coordinate)

    def start_grid_line(self,axis,value):
        if self.control_add.isChecked():
            self.control_add.setChecked(False)
        if self._legend_selecting:
            self.cancel_legend_selection()
        self.grid_line_entry=(axis,value,None)
        self.grid_add.setText(self.grid_cancel_label)
        self.grid_hint.setText("Клацніть першу точку на лінії сітки.")
        self.grid_hint.show()
        self.preview.set_control_mode(True)
        self.preview.setFocus(Qt.FocusReason.OtherFocusReason)
        self.refresh_export_buttons()

    def cancel_grid_line(self):
        if self.grid_line_entry is None and self.grid_form.isHidden():
            return
        self.grid_line_entry=None
        self.grid_form.hide()
        self.grid_add.setText(self.grid_add_label)
        self.grid_hint.hide()
        self.preview.target.hide()
        self.preview.set_control_mode(False)
        self.refresh_export_buttons()

    def place_grid_line_point(self,x,y):
        axis,value,first=self.grid_line_entry
        frame=self.detected.get("frame",(0.,0.,self.detected["width"],self.detected["height"]))
        left,top,right,bottom=frame
        if not (left<=x<=right and top<=y<=bottom):
            self.grid_hint.setText("Виберіть точку в межах рамки карти.")
            return
        if first is None:
            self.grid_line_entry=(axis,value,(x,y))
            self.preview.mark(x,y,zoom=False)
            self.grid_hint.setText("Клацніть другу точку далі на тій самій лінії.")
            return
        x0,y0=first
        rise,run,span,origin,offset,edge=(
            (x-x0,y-y0,bottom-top,y0,x0,top) if axis=="x" else
            (y-y0,x-x0,right-left,x0,y0,right))
        if abs(run)<max(2.,span*.08) or abs(rise)>abs(run):
            self.grid_hint.setText("Виберіть другу точку далі вздовж лінії сітки.")
            return
        slope=rise/run
        intercept=offset-slope*origin
        position=slope*edge+intercept
        if (not auto_grid.grid_frame_exits(axis,(slope,intercept),frame) or
                any(abs(k-position)<.05 for k in self.detected["pairs"][axis])):
            self.grid_hint.setText("Лінію не додано. Виберіть іншу другу точку.")
            return
        self.cancel_grid_line()
        geometry=self.detected.get("geometry")
        if not geometry:
            geometry={a:{p:(0.,p) for p in lines} for a,lines in self.detected["pairs"].items()}
            self.detected["geometry"]=geometry
        geometry[axis][position]=(slope,intercept)
        self.detected.setdefault("manual_line_samples",{})[(axis,position)]=(first,(x,y))
        self.detected["pairs"][axis][position]=[value]
        with QSignalBlocker(self.table):
            self.append_grid_row(axis,position,[value],manual=True)
        self.grid_body.setCurrentWidget(self.table)
        # Recompute display samples without changing coordinates of existing lines.
        excluded=self.detected.get("excluded_crossings",set())
        self.interior_points=[p for p in auto_grid.interior_markers(self.detected)
                              if (p["x_pos"],p["y_pos"]) not in excluded]
        self.clear_point_selection()
        self.refresh_grid_anchors()
        self.refresh_intersections()
        self.table.setCurrentCell(len(self.rows)-1,3)
        if self.control_only.isChecked():
            self.control_only.setChecked(False)
        else:
            self.validate()

    def refresh_grid_anchors(self):
        detected=self.detected
        moved=self.detected.get("manual_anchors",{})
        anchors=[self.anchor_for_row(i,original=True) for i in range(len(self.rows))]
        specs={(a,p,side):label for a,p,side,label in detected.get("edge_captions",())}
        geometry=detected.get("geometry") or {"x":{},"y":{}}
        frame=detected.get("frame",(0,0,detected["width"],detected["height"]))
        left,top,right,bottom=frame
        opposite=[]
        titles=[]
        estimates=[]
        layouts=[]
        self._true_grid_anchor_positions={}
        for index,(axis,p) in enumerate(self.rows):
            x,y=anchors[index]
            cross,edges=(y,(top,bottom)) if axis=="x" else (x,(left,right))
            side=int(abs(cross-edges[1])<abs(cross-edges[0]))
            line=geometry[axis].get(p,(0.,p))
            exits=auto_grid.grid_frame_exits(axis,line,frame)
            real_sides={exit_side for _,_,exit_side in exits}
            captions={edge:specs[(axis,p,edge)] for edge in (0,1)
                      if edge in real_sides and (axis,p,edge) in specs}
            values=detected["pairs"][axis].get(p,())
            if (axis,p) in detected.get("manual_line_samples",{}):
                text=self.table.item(index,3).text().strip()
                try:
                    values=(edit_value(text,axis,metric=self.metric),)
                except ValueError:
                    values=()
            unsigned=detected.get("unsigned",{}).get(axis,{}).get(p,())
            estimate=None
            if len(values)==1 and (
                    not unsigned or all(abs(abs(values[0])-v)<1e-7 for v in unsigned)):
                estimate=captions.get(side) or captions.get(1-side) or (
                    f"{values[0]:.10g}"+(" m" if self.metric else "°"))
            elif not values and len(unsigned)==1:
                estimate=captions.get(side) or captions.get(1-side) or f"{unsigned[0]:.10g}°"
            if exits:
                primary_index=min(range(2),key=lambda j:
                                  (exits[j][2]!=side,math.dist((x,y),exits[j][:2])))
                ax,ay,near_side=exits[primary_index]
                bx,by,far_side=exits[1-primary_index]
                anchors[index]=(ax,ay)
                self._true_grid_anchor_positions[index]=(ax,ay)
                opposite.append((bx,by,captions.get(far_side)))
                titles.append(captions.get(near_side))
            else:
                primary_index=side
                opposite.append(None)
                titles.append(None)
            estimates.append(estimate)
            layouts.append((axis,frame,line[0],primary_index,captions,estimate))
        self.preview.set_anchors(anchors,{i:moved[k] for i,k in enumerate(self.rows) if k in moved},
                                 opposite,titles,[axis for axis,_ in self.rows],estimates,
                                 edge_layouts=layouts)

    def retranslate(self):
        super().retranslate()
        if hasattr(self,"grid_value"):
            units=tr("Координата, м" if self.metric else "Координата, °")
            self.grid_value.setAccessibleName(units)
            self.grid_value.setPlaceholderText(units)
        if hasattr(self,"review_tabs"):
            if self.grid_tab is not None:
                self.review_tabs.setTabText(self.grid_tab,tr("Координатна сітка"))
            self.review_tabs.setTabText(self.points_tab,tr("Контрольні точки"))

    def refresh_point_table(self):
        if not hasattr(self,"points_table"):
            return
        table=self.points_table
        selected=table.currentRow()
        selected_key=self.point_keys[selected] if 0<=selected<len(self.point_keys) else None
        top=table.verticalScrollBar().value()
        grid_values={key:self.table.item(i,3).text().strip() for i,key in enumerate(self.rows)}
        records=[]
        keys=[]
        changes=self.detected.get("grid_point_values",{})
        for index,point in enumerate(self.interior_points):
            k=(point["x_pos"],point["y_pos"])
            edited=changes.get(k,{})
            if point.get("adjusted") or edited:
                kind,shape="Скоригована","◆"
            elif point["measured"]:
                kind,shape="Знайдена","◆"
            else:
                kind,shape="Ймовірна","◇"
            x=f"{edited[0]:.12g}" if 0 in edited else grid_values.get(("x",k[0])) or "—"
            y=f"{edited[1]:.12g}" if 1 in edited else grid_values.get(("y",k[1])) or "—"
            records.append((f"{shape} {index+1}",kind,x,y,"—"))
            keys.append(("grid",index))
        for index,point in enumerate(self.detected.get("control_points",())):
            _,_,first,second,crs=point
            reference=f"EPSG:{crs}" if type(crs) is int else auto_grid.crs_label(crs)
            records.append((f"■ {len(self.interior_points)+index+1}","Ручна",f"{first:.12g}",f"{second:.12g}",reference))
            keys.append(("manual",index))
        self.point_keys=keys
        with QSignalBlocker(table):
            table.setRowCount(len(records))
            for row,record in enumerate(records):
                for col,value in enumerate(record):
                    item=QTableWidgetItem(value)
                    if col in (2,3):
                        if keys[row][0]=="manual":
                            crs=self.detected["control_points"][keys[row][1]][4]
                            projected=auto_grid.spatial_reference(crs).IsProjected()
                        else:
                            projected=self.metric
                        item.setToolTip(("Східна координата (E)" if col==2 else "Північна координата (N)")
                                        if projected else ("Довгота, °" if col==2 else "Широта, °"))
                    else:
                        item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                        item.setToolTip(value)
                    table.setItem(row,col,item)
            if selected_key in keys:
                table.setCurrentCell(keys.index(selected_key),0)
            else:
                table.clearSelection()
                table.setCurrentCell(-1,-1)
            table.verticalScrollBar().setValue(top)
        if hasattr(self,"point_legend"):
            self.point_legend.setVisible(bool(records))

    def edit_point_cell(self,item):
        row,col=item.row(),item.column()
        if col not in (2,3) or not 0<=row<len(self.point_keys):
            return
        kind,index=self.point_keys[row]
        if kind=="grid":
            self.edit_grid_point_cell(index,col,item)
            return
        points=self.detected["control_points"]
        point=list(points[index])
        previous=point[col]
        try:
            projected=bool(auto_grid.spatial_reference(point[4]).IsProjected())
            point[col]=edit_value(item.text(),"x" if col==2 else "y",metric=projected)
        except ValueError as error:
            with QSignalBlocker(self.points_table):
                item.setText(f"{previous:.12g}")
            QMessageBox.warning(self,tr("Координати контрольної точки"),tr(str(error)))
            return
        with QSignalBlocker(self.points_table):
            item.setText(f"{point[col]:.12g}")
        if point[col]!=previous:
            points[index]=tuple(point)
            if self.control_pick is not None:
                self.control_pick.setItemText(index,f"{len(self.interior_points)+index+1}: {point[2]:.10g}, {point[3]:.10g}")
            self.validate()

    def grid_point_key(self,index):
        point=self.interior_points[index]
        return point["x_pos"],point["y_pos"]

    def grid_point_values(self,index):
        k=self.grid_point_key(index)
        changes=self.detected.get("grid_point_values",{}).get(k,{})
        values=[changes.get(0),changes.get(1)]
        for row,(axis,pos) in enumerate(self.rows):
            i=0 if axis=="x" else 1
            if values[i] is None and pos==k[i]:
                text=self.table.item(row,3).text()
                try:
                    values[i]=edit_value(text,axis,metric=self.metric)
                except ValueError:
                    pass
        return values

    def edit_grid_point_cell(self,index,col,item):
        i=col-2
        previous=self.grid_point_values(index)[i]
        text=item.text().strip()
        if not text or text=="—":
            self.detected.get("grid_point_values",{}).get(self.grid_point_key(index),{}).pop(i,None)
        else:
            try:
                value=edit_value(text,"x" if i==0 else "y",metric=self.metric)
            except ValueError as error:
                with QSignalBlocker(self.points_table):
                    item.setText(f"{previous:.12g}" if previous is not None else "—")
                QMessageBox.warning(self,tr("Координати контрольної точки"),tr(str(error)))
                return
            self.detected.setdefault("grid_point_values",{}).setdefault(self.grid_point_key(index),{})[i]=value
        current=self.grid_point_values(index)[i]
        row=item.row()
        with QSignalBlocker(self.points_table):
            item.setText(f"{current:.12g}" if current is not None else "—")
            changed=bool(self.detected.get("grid_point_values",{}).get(self.grid_point_key(index)))
            if changed:
                self.points_table.item(row,1).setText(tr("Скоригована"))
        self.validate()

    def select_point_row(self,key):
        if key in self.point_keys:
            row=self.point_keys.index(key)
            if self.points_table.currentRow()!=row:
                with QSignalBlocker(self.points_table):
                    self.points_table.setCurrentCell(row,0)

    def focus_point_row(self,row):
        if not self.preview:
            return
        if not 0<=row<len(self.point_keys):
            self.clear_point_selection()
            return
        kind,index=self.point_keys[row]
        if kind=="manual":
            self.select_control(index)
            x,y,*_=self.detected["control_points"][index]
        else:
            point=self.interior_points[index]
            self.select_interior(index)
            x,y=point["x"],point["y"]
        self.preview.manual_view=True
        self.preview.centerOn(self.preview.page_to_scene(x,y))


    def setup_control_tools(self,box,parent):
        bar=QHBoxLayout()
        self.control_add=QPushButton(self.point_add_label,self.points_page)
        self.control_add.setAutoDefault(False)
        self.control_add.setCheckable(True)
        self.control_add.toggled.connect(self.toggle_control_mode)
        self.point_footer.addWidget(self.control_add)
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
        for widget in (self.control_pick,self.control_edit,self.control_remove):
            bar.addWidget(widget)
        bar.addStretch()
        box.addLayout(bar)
        box.addWidget(self.control_only)
        box.addWidget(self.control_hint)
        self.control_form_area=QWidget(parent)
        self.control_form_layout=QVBoxLayout(self.control_form_area)
        self.control_form_layout.setContentsMargins(0,0,0,0)
        self.control_form_area.hide()
        box.addWidget(self.control_form_area)
        self.preview.controlPlaced.connect(self.place_control)
        self.preview.controlClicked.connect(self.select_control)
        self.preview.emptyMapClicked.connect(self.clear_point_selection)
        self.preview.controlMoved.connect(self.move_control)
        self.refresh_controls()

    def refresh_controls(self,index=None):
        points=self.detected.get("control_points",())
        active=self.control_pick.currentIndex() if index is None else index
        self.control_pick.blockSignals(True)
        self.control_pick.clear()
        for i,(_,_,x,y,_) in enumerate(points,start=1):
            self.control_pick.addItem(f"{len(self.interior_points)+i}: {x:.10g}, {y:.10g}")
        self.control_pick.setCurrentIndex(active if 0<=active<len(points) else -1)
        self.control_pick.blockSignals(False)
        self.update_control_actions()
        self.control_only.setVisible(bool(points) and bool(self.rows))
        self.preview.set_controls(points)
        self.refresh_point_table()

    def toggle_control_mode(self,enabled):
        if enabled:
            self.cancel_grid_line()
        if enabled and self._legend_selecting:
            self.cancel_legend_selection()
        self.preview.set_control_mode(enabled)
        self.control_add.setText(self.point_cancel_label if enabled else self.point_add_label)
        self.control_hint.setText("Клацніть місце контрольної точки на карті.")
        self.control_hint.setVisible(enabled)
        if enabled:
            self.preview.setFocus(Qt.FocusReason.OtherFocusReason)

    def set_manual_only(self,enabled):
        self.detected["manual_only"]=enabled
        self.validate()

    def begin_control_entry(self,x,y,crs,values,callback):
        if self.control_entry is not None:
            return
        self.cancel_grid_line()
        if self._legend_selecting:
            self.cancel_legend_selection()
        def submit(result):
            if self.control_entry is None:
                return
            self.end_control_entry()
            callback(result)

        panel,field=build_control_form(self,self.control_form_area,crs,values,submit,
                                       self.end_control_entry)
        self.control_entry=panel
        self.control_form_layout.addWidget(panel)
        self.control_form_area.show()
        self.preview.navigation_only=True
        self.preview.mark(x,y,zoom=False)
        self.set_point_entry_lock(True)
        field.setFocus(Qt.FocusReason.OtherFocusReason)

    def set_point_entry_lock(self,active):
        widgets=(self.control_add,self.control_pick,self.control_edit,self.control_remove,
                 self.control_only,self.settings_panel,self.review_tabs,self.export_crop_panel)
        if active:
            self._entry_disabled=[widget for widget in widgets if widget.isEnabled()]
        for widget in self._entry_disabled:
            widget.setEnabled(not active)
        self.refresh_export_buttons()

    def end_control_entry(self):
        if self.control_entry is None:
            return
        panel,self.control_entry=self.control_entry,None
        self.control_form_layout.removeWidget(panel)
        self.control_form_area.hide()
        panel.deleteLater()
        self.preview.navigation_only=False
        self.preview.target.hide()
        self.set_point_entry_lock(False)
        self.preview.setFocus(Qt.FocusReason.OtherFocusReason)

    def point_entry_crs(self,crs):
        mode=self.detected.get("coordinate_mode")
        if mode is None and any(values for bank in ("pairs","unsigned")
                                for family in self.detected.get(bank,{}).values()
                                for values in family.values()):
            mode="degrees"
        return control_input_crs(crs,mode)

    def place_control(self,x,y):
        if self.grid_line_entry is not None:
            self.place_grid_line_point(x,y)
            return
        if self.control_entry is not None:
            return
        self.control_add.setChecked(False)
        crs=self.epsg.currentData()
        points=self.detected.setdefault("control_points",[])
        if any(math.hypot(x-p[0],y-p[1])<.5 for p in points):
            QMessageBox.information(self,tr("Ручні контрольні точки"),tr("Тут уже є ручна точка."))
            return

        def commit(result):
            e,n,key=result
            if crs is None:
                self.select_crs(key)
            points.append((x,y,e,n,self.point_entry_crs(key)))
            self.refresh_controls(len(points)-1)
            self.focus_control(len(points)-1)
            self.validate()

        self.begin_control_entry(x,y,crs,None,commit)

    def update_control_actions(self):
        selected=0<=self.control_pick.currentIndex()<len(self.detected.get("control_points",()))
        self.control_pick.setVisible(selected)
        for widget in (self.control_edit,self.control_remove):
            widget.setVisible(selected or self.grid_selection is not None)

    def clear_grid_selection(self):
        if self.grid_selection is None:
            return
        self.grid_selection=None
        row=self.points_table.currentRow()
        if 0<=row<len(self.point_keys) and self.point_keys[row][0]=="grid":
            with QSignalBlocker(self.points_table):
                self.points_table.clearSelection()
                self.points_table.setCurrentCell(-1,-1)
        if self.control_pick is not None:
            self.update_control_actions()

    def clear_point_selection(self):
        self.clear_grid_selection()
        self.clear_control_selection()
        if self.preview is not None:
            self.preview.target.hide()
            self.preview.focus=None

    def clear_control_selection(self):
        if self.control_pick is None or self.control_pick.currentIndex()<0:
            return
        self.control_pick.setCurrentIndex(-1)
        row=self.points_table.currentRow()
        if 0<=row<len(self.point_keys) and self.point_keys[row][0]=="manual":
            with QSignalBlocker(self.points_table):
                self.points_table.clearSelection()
                self.points_table.setCurrentCell(-1,-1)
        self.preview.target.hide()
        self.preview.focus=None

    def select_control(self,index):
        self.clear_grid_selection()
        self.control_pick.setCurrentIndex(index)
        self.focus_control(index)

    def focus_control(self,index):
        self.update_control_actions()
        points=self.detected.get("control_points",())
        if 0<=index<len(points):
            x,y,*_=points[index]
            self.preview.mark(x,y,zoom=False)
            self.select_point_row(("manual",index))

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
        if self.grid_selection is not None:
            self.edit_grid_point(self.grid_selection)
            return
        index=self.control_pick.currentIndex()
        points=self.detected.get("control_points",())
        if self.control_entry is not None or not 0<=index<len(points):
            return
        x,y,e,n,crs=points[index]

        def commit(result):
            points[index]=(x,y,*result)
            self.refresh_controls(index)
            self.focus_control(index)
            self.validate()

        self.begin_control_entry(x,y,crs,(e,n),commit)

    def edit_grid_point(self,index):
        if self.control_entry is not None or not 0<=index<len(self.interior_points):
            return
        crs=self.epsg.currentData()
        if crs is None:
            QMessageBox.warning(self,tr("Координати контрольної точки"),tr("Оберіть CRS точки."))
            return
        point=self.interior_points[index]
        try:
            crs=control_input_crs(crs,"metres" if self.metric else "degrees")
        except ValueError as error:
            QMessageBox.warning(self,tr("Координати контрольної точки"),tr(str(error)))
            return

        def commit(result):
            x,y,_=result
            self.detected.setdefault("grid_point_values",{})[self.grid_point_key(index)]={0:x,1:y}
            self.refresh_point_table()
            self.select_interior(index)
            self.validate()

        self.begin_control_entry(point["x"],point["y"],crs,self.grid_point_values(index),commit)

    def remove_grid_point(self,index):
        if self.control_entry is not None or not 0<=index<len(self.interior_points):
            return
        key=self.grid_point_key(index)
        self.clear_point_selection()
        self.detected.setdefault("excluded_crossings",set()).add(key)
        self.detected.get("grid_point_values",{}).pop(key,None)
        self.detected.get("manual_points",{}).pop(key,None)
        self.interior_points.pop(index)
        self.refresh_intersections()
        self.validate()

    def remove_control(self):
        if self.grid_selection is not None:
            self.remove_grid_point(self.grid_selection)
            return
        index=self.control_pick.currentIndex()
        points=self.detected.get("control_points",())
        if 0<=index<len(points):
            self.clear_control_selection()
            points.pop(index)
            if not points and self.rows:
                self.control_only.setChecked(False)
            self.refresh_controls(-1)
            self.validate()


    def mgrs_selected(self):
        return self.mgrs_index>=0 and self.epsg.currentIndex()==self.mgrs_index

    def update_mgrs_button(self):
        compatible=self.embedded and (self.mgrs_selected()
                                      or mgrs_zone_for_crs(self.epsg.currentData()) is not None)
        self.mgrs_btn.setVisible(compatible)
        self.mgrs_btn.setEnabled(compatible)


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

    def pick_crs_from_catalog(self,parent):
        from qgis.core import QgsCoordinateReferenceSystem
        from qgis.gui import QgsProjectionSelectionDialog
        selector=QgsProjectionSelectionDialog(parent)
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
            return None
        selected=selector.crs()
        if not selected.isValid():
            return None
        authority=selected.authid()
        if authority.startswith("EPSG:") and authority[5:].isdigit():
            options=(int(authority[5:]),selected.toWkt())
        elif authority and not authority.startswith("USER:"):
            options=(authority,selected.toWkt())
        else:
            options=(selected.toWkt(),)
        for crs in options:
            try:
                if self.metric:
                    auto_grid.metric_grid_reference(crs)
                else:
                    auto_grid.spatial_reference(crs)
                return crs
            except (RuntimeError,ValueError):
                continue
        QMessageBox.warning(parent,system_text("Непридатна система координат"),
            system_text("Для сітки в метрах оберіть проєктовану CRS з одиницями в метрах." if self.metric else
                        "Оберіть двовимірну CRS, сумісну з підписами широти й довготи в градусах."))
        return None

    def browse_crs_catalog(self):
        crs=self.pick_crs_from_catalog(self)
        if crs is not None:
            self.select_crs(crs)

    def set_projection_status(self,text,details="",tone="muted"):
        label=self.projection_status
        label.setText(text)
        label.setToolTip(details)
        label.setAccessibleDescription(details)
        role(label,tone)
        label.style().unpolish(label)
        label.style().polish(label)

    def mark_projection_selected(self,_index):
        if self.mgrs_selected() and self.epsg.currentData() is None:
            self.set_projection_status("Потрібен квадрат MGRS",
                                       "Вкажіть зону й квадрат зі своєї карти для скорочених підписів.")
        elif self.epsg.currentData() is None:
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
        if expanded and self.grid_line_entry is not None:
            self.cancel_grid_line()
        if self.review_area is None or self.preview is None:
            return
        view=self.preview
        previous_center=view.mapToScene(view.viewport().rect().center())
        manual=view.manual_view
        self.review_tabs.setVisible(not expanded)
        self.review_area.layout().activate()
        self.settings_panel.setVisible(not expanded)
        self.result_group.setVisible(not expanded)
        self.map_expanded=expanded
        self.expand_map_btn.setText("Згорнути" if expanded else "Розширити")
        self.expand_map_btn.setToolTip("Повернути налаштування й таблицю (Esc або Ctrl+M)." if expanded
                                      else "Залишити лише карту та її інструменти (Ctrl+M).")
        if manual:
            view.centerOn(previous_center)

    def escape_fullscreen(self):
        if self.preview is not None and self.preview.cancel_legend_resize():
            return
        if self.control_entry is not None:
            self.end_control_entry()
        elif self.grid_line_entry is not None or not self.grid_form.isHidden():
            self.cancel_grid_line()
        elif self.control_add and self.control_add.isChecked():
            self.control_add.setChecked(False)
        elif self._legend_selecting:
            self.cancel_legend_selection()
        else:
            self.toggle_review_fullscreen()

    def keyPressEvent(self,event):
        if ((self.grid_line_entry is not None or not self.grid_form.isHidden())
                and event.key()==Qt.Key.Key_Escape):
            self.cancel_grid_line()
            event.accept()
            return
        if self.control_entry is not None and event.key()==Qt.Key.Key_Escape:
            self.end_control_entry()
            event.accept()
            return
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
        self.cancel_grid_line()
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

    def resize_legend_region(self,index,box):
        if self._legend_selecting or not self.legend_check.isChecked():
            return
        if not 0<=index<len(self._legend_regions):
            return
        l,t,r,b=(float(v) for v in box)
        if not all(math.isfinite(v) for v in (l,t,r,b)):
            self.refresh_legend_preview()
            return
        l,t=max(0,l),max(0,t)
        r,b=min(self.detected["width"],r),min(self.detected["height"],b)
        candidate=list(self._legend_regions)
        candidate[index]=(l,t,r,b)
        if r-l<2 or b-t<2:
            self.refresh_legend_preview()
            return
        if self.legend_covers_map(candidate):
            self.refresh_legend_preview()
            self.legend_hint.setText("Виділення перекривають майже всю карту. Оберіть меншу ділянку.")
            return
        self._legend_regions[:]=candidate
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
                self.legend_hint.setText(f"Виділено: {len(regions)}. Рожеві ділянки стануть прозорими в GeoTIFF. "
                                         "Щоб змінити межі, перетягніть край або кут.")
        self.refresh_export_buttons()

    def anchor_for_row(self,row,original=False):
        axis,pos=self.rows[row]
        moved=self.detected.get("manual_anchors",{}).get((axis,pos))
        if moved is not None and not original:
            return moved
        point=getattr(self,"_true_grid_anchor_positions",{}).get(row)
        if point is not None:
            return point
        point=self.detected.get("anchors",{}).get(axis,{}).get(pos)
        if point is None:
            _,top,right,_=self.detected.get(
                "frame",(0,0,self.detected["width"],self.detected["height"]))
            point=(pos,top) if axis=="x" else (right,pos)
        return point

    def focus_row(self,row):
        if self.preview and not self._from_interior and 0<=row<len(self.rows):
            self.clear_point_selection()
            if self.preview.anchor_items[row].isVisible():
                self.preview.mark(*self.anchor_for_row(row),zoom=not self._from_map)
            else:
                self.preview.target.hide()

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
        self.clear_control_selection()
        self.grid_selection=index
        self.update_control_actions()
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
        self.select_point_row(("grid",index))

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
        if not self.preview:
            return
        if not self.interior_points:
            self.preview.set_intersections([])
            self.refresh_controls()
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
        self.refresh_controls()

    def adjust_interior(self,index,x,y):
        if not self.preview or not 0<=index<len(self.interior_points):
            return
        marker=self.interior_points[index]
        x=min(self.detected["width"],max(0,x))
        y=min(self.detected["height"],max(0,y))
        self.detected.setdefault("manual_points",{})[(marker["x_pos"],marker["y_pos"])]=(x,y)
        marker.update(x=x,y=y)
        self.refresh_intersections()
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
        self.over_limit_report=None
        self.allow_high_residual_export=False
        if (self.preview and item.column()==3
                and self.rows[item.row()] in self.detected.get("manual_line_samples",{})):
            self.refresh_grid_anchors()
        self.refresh_point_table()
        self.set_export_enabled(False)
        self.set_result("Координати змінено. Перерахуйте нев’язку.")

    def validation_line_note(self,line,pairs):
        if line not in self.rows:
            return ""
        axis,pos=line
        value=pairs[axis].get(pos)
        if value is None:
            return ""
        if self.metric:
            label_axis="лінія E" if axis=="x" else "лінія N"
            coordinate=f"{value:.10g} m"
        else:
            label_axis="лінія довготи" if axis=="x" else "лінія широти"
            direction=("EW" if axis=="x" else "NS")[int(value<0)]
            coordinate=f"{abs(value):.10g}° {direction}"
        return f"Найбільша контрольна нев’язка: {label_axis} {coordinate}."

    def validate(self, *_signal_args, log_failure=False):
        pairs={"x":{},"y":{}}
        self.pairs=None
        self.over_limit_report=None
        self.allow_high_residual_export=False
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
                if self.mgrs_selected():
                    raise ValueError(tr("Вкажіть зону й квадрат зі своєї карти для скорочених підписів."))
                raise ValueError("Спочатку виберіть CRS контрольних точок." if self.detected.get("manual_only")
                                 else "Підтвердьте CRS за написами карти.")
            measure=getattr(auto_grid,"analyze_review",None)
            if measure:
                report=measure(self.detected,pairs,self.epsg.currentData(),allow_high_residual=True)
            else:
                _,rmse,maximum=validate_pairs(pairs,self.detected["width"],self.detected["height"])
                report={"model":"","rmse_m":rmse,"max_error_m":maximum}
        except ValueError as error:
            if log_failure:
                log_error("Georeferencing validation failed", error, warning=True)
            notes=[]
            line_note=self.validation_line_note(getattr(error,"worst_line",None),pairs)
            if line_note:
                notes.append(line_note)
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
        if report.get("reference_source")=="frame_ticks" and not report.get("uses_drawn_lines"):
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
        if report.get("high_residual"):
            self.over_limit_report=report
            notes.insert(0,self.validation_line_note(report.get("worst_line"),pairs))
            summary=(f"Завелика нев’язка · RMSE: {auto_grid.error_description(report['rmse_m'])} · "
                     f"Максимальна нев’язка: {auto_grid.error_description(report['max_error_m'])} · "
                     f"Допуск: {auto_grid.error_description(report['threshold_m'])}")
        self.set_result(summary," ".join(n for n in notes if n),
                        state="warning" if self.over_limit_report else "ready")
        self.pairs=pairs
        self.set_export_enabled(True)
        return True

    def set_export_enabled(self,enabled):
        self._coordinates_exportable=enabled
        self.refresh_export_buttons()

    def refresh_export_buttons(self):
        enabled=(self._coordinates_exportable and self.control_entry is None
                 and self.grid_line_entry is None and self.grid_form.isHidden()
                 and not self.legend_selection_blocks_export())
        self.save_button.setEnabled(enabled)

    def confirm_high_residual_export(self,report):
        warning=QMessageBox(self)
        warning.setIcon(QMessageBox.Icon.Warning)
        warning.setWindowTitle(tr("Завелика нев’язка"))
        warning.setTextFormat(Qt.TextFormat.PlainText)
        warning.setText(tr("Максимальна нев’язка перевищує допуск. Положення об’єктів на GeoTIFF може бути неточним."))
        warning.setInformativeText(tr(
            f"Середньоквадратична нев’язка (RMSE): {auto_grid.error_description(report['rmse_m'])}\n"
            f"Максимальна нев’язка: {auto_grid.error_description(report['max_error_m'])}\n"
            f"Допуск: {auto_grid.error_description(report['threshold_m'])}"))
        proceed=warning.addButton(tr("Продовжити експорт"),QMessageBox.ButtonRole.AcceptRole)
        adjust=warning.addButton(tr("Скоригувати точки"),QMessageBox.ButtonRole.RejectRole)
        warning.setDefaultButton(adjust)
        warning.setEscapeButton(adjust)
        warning.exec()
        approved=warning.clickedButton() is proceed
        warning.deleteLater()
        if not approved:
            self.review_tabs.setCurrentIndex(self.points_tab)
            self.details_button.setChecked(True)
            self.points_table.setFocus(Qt.FocusReason.OtherFocusReason)
        return approved

    def accept_validated(self):
        if (self.control_entry is not None or self.grid_line_entry is not None
                or not self.grid_form.isHidden() or self.legend_selection_blocks_export()):
            return
        if self.validate(log_failure=True):
            if self.over_limit_report:
                if not self.confirm_high_residual_export(self.over_limit_report):
                    return
                self.allow_high_residual_export=True
            if self.embedded:
                self.export_requested.emit()
            else:
                self.accept()

    def reject(self):
        self.cancel_grid_line()
        self.end_control_entry()
        if self.embedded:
            self.rejected.emit()
        else:
            super().reject()

    def coordinate_edits(self):
        values={"x":{},"y":{}}
        for row,(axis,pos) in enumerate(self.rows):
            values[axis][pos]=self.table.item(row,3).text()
        return values
