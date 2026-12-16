"""Georeference the first page of a civil map with confirmed control points."""
from configparser import ConfigParser
from pathlib import Path
import math
import re
import tempfile

MODELS = {"Affine": (1, 3), "Polynomial 2": (2, 6),
          "Polynomial 3": (3, 10), "Thin Plate Spline": (None, 3)}
PREVIEW_PIXELS = 25_000_000
PREVIEW_SIDE = 12000


def export_software():
    metadata=ConfigParser(interpolation=None)
    metadata.read(Path(__file__).with_name("metadata.txt"),encoding="utf-8")
    name=metadata.get("general","name",fallback="MyGeoPDF").strip()
    version=metadata.get("general","version",fallback="").strip()
    return " ".join(part for part in (name,version) if part)


def bounded_scale(width, height, requested=2, max_pixels=PREVIEW_PIXELS, max_side=PREVIEW_SIDE):
    """Keep the complete page, reducing DPI only if the raster budget requires it."""
    if not all(math.isfinite(v) and v > 0 for v in (width,height,requested)):
        raise ValueError("Некоректні розміри сторінки PDF.")
    def fits(scale):
        w,h = math.ceil(width*scale), math.ceil(height*scale)
        return w*h <= max_pixels and max(w,h) <= max_side
    if fits(requested):
        return float(requested)
    lo,hi = 0., min(requested, max_side/max(width,height), math.sqrt(max_pixels/width/height))
    for _ in range(48):
        mid=(lo+hi)/2
        if fits(mid):
            lo=mid
        else:
            hi=mid
    return lo


def render_page(page, requested=2, *, preview=True):
    from . import pdf_backend as fitz
    scale = bounded_scale(page.rect.width,page.rect.height,requested) if preview else float(requested)
    # MuPDF uses single-precision matrices. Leave a fraction of a pixel
    # of headroom for capped resolutions so rounding cannot exceed the budget.
    if scale < requested:
        scale *= 0.9999
    pix = page.get_pixmap(matrix=fitz.Matrix(scale,scale),colorspace=fitz.csRGB,alpha=False)
    return pix,scale


def raster_density(page,*,min_coverage=.20):
    """Pixels per PDF point for images that occupy a substantial part of the page."""
    from . import pdf_backend as fitz
    best=0.
    rect=page.rect
    if not fitz.NATIVE:
        return best
    for image in page.get_image_info():
        box=fitz.Rect(image["bbox"]) * page.rotation_matrix
        if (box & rect).get_area()<min_coverage*rect.get_area():
            continue
        a,b,c,d,_,_=image["transform"]
        pw,ph=math.hypot(a,b),math.hypot(c,d)
        if min(pw,ph)>0:
            best=max(best,image["width"]/pw,image["height"]/ph)
    return best


def original_map_scale(page):
    """Use the native scan density, or PDF page points for vector pages."""
    return raster_density(page,min_coverage=.60) or 1.


def rgb_from_pixmap(pix):
    import numpy as np
    return np.frombuffer(pix.samples,dtype=np.uint8).reshape(pix.height,pix.width,3)


def load_input(pdf, scale=2):
    from . import pdf_backend as fitz
    with fitz.open(str(pdf)) as doc:
        if not len(doc):
            raise ValueError("PDF не має сторінок.")
        pix,_ = render_page(doc[0],scale,preview=False)
        return rgb_from_pixmap(pix)


LAMBERT_31="lcc-wgs84-31-45-50"
LAMBERT_LABEL="Рівнокутна конічна проєкція Ламберта / WGS 84 (осьовий меридіан 31° E; стандартні паралелі 45° N і 50° N)"


def spatial_reference(crs):
    from osgeo import osr
    srs=osr.SpatialReference()
    code=None
    if crs==LAMBERT_31:
        srs.SetProjCS("WGS 84 / Lambert Conformal Conic 31E 45N 50N")
        srs.SetWellKnownGeogCS("WGS84")
        srs.SetLCC(45.,50.,0.,31.,0.,0.)
        srs.SetLinearUnits("metre",1.)
    elif isinstance(crs,int) and not isinstance(crs,bool):
        code=srs.ImportFromEPSG(crs)
    elif isinstance(crs,str) and re.fullmatch(r"[A-Z][A-Z0-9_]{1,12}:[A-Z0-9_.-]{1,24}",crs):
        code=srs.SetFromUserInput(crs)
    elif isinstance(crs,str) and len(crs)<100000 and re.match(
            r"^(PROJCRS|PROJCS|GEOGCRS|GEOGCS|GEODCRS|GEODETICCRS|BOUNDCRS)\s*\[",crs):
        code=srs.ImportFromWkt(crs)
    else:
        raise ValueError("Не вдалося розпізнати систему координат.")
    if code not in (None,0):
        raise ValueError("Не вдалося відкрити систему координат у GDAL.")
    base=srs.CloneGeogCS() if srs.IsProjected() else srs
    if (srs.IsCompound() or not (srs.IsProjected() or srs.IsGeographic())
            or srs.GetAxesCount()!=2 or not math.isclose(base.GetAngularUnits(),math.pi/180,rel_tol=1e-8)):
        raise ValueError("Потрібна двовимірна система з географічними підписами в градусах.")
    srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    return srs


def crs_label(crs):
    if crs==LAMBERT_31:
        return LAMBERT_LABEL
    srs=spatial_reference(crs)
    name=srs.GetName() or "Власна система координат"
    authority=srs.GetAuthorityName(None)
    code=srs.GetAuthorityCode(None)
    return f"{name} ({authority}:{code})" if authority and code else name


def projection_functions(srs):
    import numpy as np
    from osgeo import osr
    geographic=srs.CloneGeogCS()
    geographic.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    def conversion(src,dst):
        transform=osr.CoordinateTransformation(src,dst)
        def convert(xy):
            try:
                result=np.asarray(transform.TransformPoints(np.asarray(xy).tolist()),dtype=float)[:,:2]
            except RuntimeError as error:
                raise ValueError("Не вдалося перетворити координати проєкції.") from error
            if not np.isfinite(result).all():
                raise ValueError("Перетворення проєкції дало некоректні координати.")
            return result
        return convert
    return conversion(geographic,srs),conversion(srs,geographic)


def fit_points(points, width, height, epsg, method):
    from osgeo import gdal, osr
    import numpy as np
    order, minimum = MODELS[method]
    rows = list(points)
    complete = [r for r in rows if r[2] is not None and r[3] is not None]
    if len(complete) != len(rows):
        raise ValueError("Заповніть координати всіх маркерів або видаліть незаповнені.")
    if len(complete) < minimum:
        raise ValueError(f"{method}: потрібно щонайменше {minimum} контрольних точок.")
    xy = np.asarray(complete, dtype=float)
    if xy.ndim != 2 or xy.shape[1] != 4 or not np.isfinite(xy).all():
        raise ValueError("Некоректний набір контрольних точок.")
    x, y, lon, lat = xy.T
    if not ((x >= 0) & (x <= width) & (y >= 0) & (y <= height)).all():
        raise ValueError("Контрольна точка за межами сторінки.")
    if not ((abs(lon) <= 180) & (abs(lat) <= 90)).all():
        raise ValueError("Довгота має бути в межах ±180°, широта в межах ±90°.")
    if np.ptp(lon) > 180:
        raise ValueError("Карти через меридіан ±180° не підтримуються.")
    norm = (xy[:, :2] - xy[:, :2].mean(axis=0)) / max(width, height)
    a, b = norm.T
    basis = np.column_stack([a**i * b**(d-i) for d in range((order or 1)+1)
                             for i in range(d+1)])
    if np.linalg.matrix_rank(basis) < basis.shape[1] or np.linalg.cond(basis) > 1e8:
        raise ValueError("Точки недостатньо рознесені. Розташуйте їх по всій площі карти.")
    if len(set(zip(x, y))) != len(x) or len(set(zip(lon, lat))) != len(x):
        raise ValueError("Є дублікати контрольних точок.")
    if np.linalg.matrix_rank(xy[:, 2:] - xy[:, 2:].mean(axis=0)) < 2:
        raise ValueError("Географічні координати не можуть лежати на одній лінії.")
    srs=spatial_reference(epsg)
    project,unproject=projection_functions(srs) if srs.IsProjected() else (None,None)
    targets=project(xy[:,2:]) if project else xy[:,2:]
    if order == 1:
        coeff = np.linalg.lstsq(basis, targets, rcond=None)[0]
        # basis = 1, normalized Y, normalized X.
        scale = max(width, height)
        origin = coeff[0] - np.array([xy[:, 1].mean(), xy[:, 0].mean()]) @ coeff[1:] / scale
        gt = (float(origin[0]), float(coeff[2, 0]/scale), float(coeff[1, 0]/scale),
              float(origin[1]), float(coeff[2, 1]/scale), float(coeff[1, 1]/scale))
        spatial = coeff[1:]
        if abs(np.linalg.det(spatial)) < 1e-15 or np.linalg.cond(spatial) > 1e6:
            raise ValueError("Трансформація вироджена. Перевірте координати точок.")
        predicted = basis @ coeff
        gcps, transformer_options = None, None
    else:
        gcps = [gdal.GCP(float(e), float(n), 0., float(px), float(py))
                for (px,py),(e,n) in zip(xy[:,:2],targets)]
        transformer_options = (["METHOD=GCP_TPS"] if order is None
                               else ["METHOD=GCP_POLYNOMIAL", f"MAX_GCP_ORDER={order}"])
        mem = gdal.GetDriverByName("MEM").Create("", width, height, 0)
        mem.SetGCPs(gcps, srs.ExportToWkt())
        transformer = gdal.Transformer(mem, None, transformer_options)
        if transformer is None:
            raise ValueError("Не вдалося побудувати трансформацію з указаних точок.")
        result = [transformer.TransformPoint(False, float(px), float(py)) for px, py in xy[:, :2]]
        if not all(ok for ok, _ in result):
            raise ValueError("Трансформація не визначена для частини контрольних точок.")
        predicted = np.asarray([p[:2] for _, p in result])
        gt = None
    if not np.isfinite(predicted).all():
        raise ValueError("Трансформація дала некоректні координати.")
    if unproject:
        predicted=unproject(predicted)
    # Approximate spherical distances are deliberately labelled approximate.
    p_lat, t_lat = np.radians(predicted[:,1]), np.radians(lat)
    dlat, dlon = p_lat - t_lat, np.radians(predicted[:,0] - lon)
    q = np.sin(dlat/2)**2 + np.cos(p_lat)*np.cos(t_lat)*np.sin(dlon/2)**2
    residual = 2*6371008.8*np.arcsin(np.sqrt(np.clip(q,0,1)))
    return {"srs":srs, "gt":gt, "gcps":gcps, "order":order, "count":len(rows),
            "rmse":float(np.sqrt(np.mean(residual**2))), "max_error":float(residual.max())}


def export_map(pdf, output, points, epsg, method, rgb=None, fit=None):
    from osgeo import gdal
    import numpy as np
    output = Path(output)
    if output.resolve() == Path(pdf).resolve():
        raise ValueError("Оберіть інше ім’я: вихідний PDF не можна перезаписати.")
    drivers = {".tif":"GTiff", ".tiff":"GTiff", ".pdf":"PDF"}
    driver_name = drivers.get(output.suffix.lower())
    if not driver_name:
        raise ValueError("Оберіть розширення .tif або .pdf.")
    driver = gdal.GetDriverByName(driver_name)
    if driver is None or not driver.GetMetadataItem("DCAP_CREATECOPY"):
        raise RuntimeError(f"У цій збірці GDAL немає підтримки запису {driver_name}.")
    if rgb is None:
        rgb = load_input(pdf)
    height, width, _ = rgb.shape
    if fit is None:
        fit = fit_points(points, width, height, epsg, method)
    ds = gdal.GetDriverByName("MEM").Create("", width, height, 3, gdal.GDT_Byte)
    for index, color in enumerate((gdal.GCI_RedBand,gdal.GCI_GreenBand,gdal.GCI_BlueBand),1):
        band = ds.GetRasterBand(index)
        band.SetColorInterpretation(color)
        band.WriteArray(rgb[:,:,index-1])
    band = None
    if fit["gt"] is not None:
        ds.SetGeoTransform(fit["gt"])
        ds.SetSpatialRef(fit["srs"])
    else:
        ds.SetGCPs(fit["gcps"], fit["srs"].ExportToWkt())
    # Rectify to a north-up raster; geospatial PDF can then keep its map frame.
    args = {"format":"VRT","dstSRS":fit["srs"].ExportToWkt(),"resampleAlg":"bilinear",
            "dstAlpha":True,"errorThreshold":0}
    if fit["gt"] is None:
        if fit["order"] is None:
            args["tps"] = True
        else:
            args["polynomialOrder"] = fit["order"]
    virtual = gdal.Warp("",ds,**args)
    if virtual is None:
        raise RuntimeError("Трансформація не визначена.")
    expected = virtual.GetGeoTransform()
    xmax, ymax = gdal.ApplyGeoTransform(expected,virtual.RasterXSize,virtual.RasterYSize)
    if not (-180.1 <= expected[0] < xmax <= 180.1 and
            -90.1 <= ymax < expected[3] <= 90.1):
        raise ValueError("Краї карти після трансформації вийшли за межі допустимих координат.")
    with tempfile.TemporaryDirectory(dir=output.parent) as directory:
        tmp = Path(directory) / output.name
        options = (["TILED=YES","COMPRESS=DEFLATE","BIGTIFF=IF_SAFER","NUM_THREADS=ALL_CPUS"] if driver_name=="GTiff"
                   else ["GEO_ENCODING=ISO32000","DPI=72","COMPRESS=DEFLATE"])
        result = driver.CreateCopy(str(tmp),virtual,options=options)
        if result is None:
            raise RuntimeError("GDAL не створив файл.")
        if driver_name=="GTiff":
            result.SetMetadataItem("TIFFTAG_SOFTWARE",export_software())
        result = None
        check = gdal.Open(str(tmp))
        if check is None:
            raise RuntimeError("Не вдалося повторно відкрити експортований файл.")
        actual_srs = check.GetSpatialRef()
        gt = check.GetGeoTransform(can_return_null=True)
        if actual_srs is None or gt is None:
            raise RuntimeError("Експортований файл не містить системи координат або прив’язки.")
        actual_srs.SetAxisMappingStrategy(fit["srs"].GetAxisMappingStrategy())
        equivalent = bool(actual_srs.IsSame(fit["srs"]))
        if not equivalent:
            equivalent = actual_srs.GetAuthorityName(None) == fit["srs"].GetAuthorityName(None) and actual_srs.GetAuthorityCode(None) is not None and actual_srs.GetAuthorityCode(None) == fit["srs"].GetAuthorityCode(None)
        px, py = gdal.ApplyGeoTransform(gt,check.RasterXSize,check.RasterYSize)
        tol = max(abs(expected[1]),abs(expected[5]))*2
        if not equivalent or not np.allclose((gt[0],gt[3],px,py),(expected[0],expected[3],xmax,ymax),rtol=0,atol=tol):
            raise RuntimeError("Перевірка координат і країв експортованого файлу не пройшла.")
        check = None
        tmp.replace(output)
    return fit


def suggested_map_crop(detected):
    """Offer a crop only for a plausible inset rectangle, pending visual approval."""
    w,h=detected["width"],detected["height"]
    frame=detected.get("frame")
    if not frame or len(frame)!=4:
        return None
    l,t,r,b=frame
    if (not all(math.isfinite(x) for x in frame) or not (0<=l<r<=w and 0<=t<b<=h)
            or min((r-l)/w,(b-t)/h)<.55 or max(l,t,w-r,h-b)<3):
        return None
    return tuple(frame)


def rectangle_union_area(boxes):
    """Area of axis-aligned rectangles, counting overlaps just once."""
    boxes=[(left,top,right,bottom) for left,top,right,bottom in boxes if left<right and top<bottom]
    edges=sorted({x for left,_,right,_ in boxes for x in (left,right)})
    area=0
    for a,b in zip(edges,edges[1:]):
        end=None
        span=0
        for t,bot in sorted((top,bottom) for left,top,right,bottom in boxes if left<b and right>a):
            span+=bot-t if end is None else max(0,bot-max(t,end))
            end=bot if end is None else max(end,bot)
        area+=(b-a)*span
    return area


def export_full_tiff(pdf, output, page_points, epsg, gcp_order=None, *,crop_box=None,legend_box=None,legend_boxes=()):
    """Write full resolution pixels with an affine transform or internal GCPs."""
    from . import pdf_backend as fitz
    from osgeo import gdal
    import numpy as np

    gdal.UseExceptions()
    out = Path(output)
    if out.suffix.lower() not in (".tif", ".tiff") or out.resolve() == Path(pdf).resolve():
        raise ValueError("Оберіть окремий файл GeoTIFF (.tif).")
    driver = gdal.GetDriverByName("GTiff")
    if driver is None:
        raise RuntimeError("У збірці GDAL немає GeoTIFF.")
    with fitz.open(str(pdf)) as doc:
        if not len(doc):
            raise ValueError("PDF не має сторінок.")
        page = doc[0]
        rect = page.rect
        dpi = 144 if fitz.NATIVE else 200
        dpi=max(dpi,math.ceil(72*raster_density(page)-1e-4))
        s=dpi/72
        matrix=fitz.Matrix(s,s)
        full=(rect * matrix).irect
        pixels=full
        if crop_box is not None:
            box=fitz.Rect(crop_box)
            if box.is_empty or not rect.contains(box):
                raise ValueError("Межі обрізання виходять за сторінку PDF.")
            scaled=box*matrix
            pixels=fitz.IRect(math.ceil(scaled.x0-1e-6),math.ceil(scaled.y0-1e-6),
                             math.floor(scaled.x1+1e-6),math.floor(scaled.y1+1e-6))
            if pixels.is_empty:
                raise ValueError("Ділянка обрізання замала.")
        ox,oy=pixels.x0-full.x0,pixels.y0-full.y0
        w,h=pixels.width,pixels.height
        legend_masks=[]
        all_boxes=tuple(legend_boxes)+((legend_box,) if legend_box is not None else ())
        for box in all_boxes:
            if len(box)!=4 or not all(math.isfinite(v) for v in box):
                raise ValueError("Некоректні межі легенди.")
            legend=fitz.Rect(box)
            if legend.is_empty or not rect.contains(legend):
                raise ValueError("Межі легенди виходять за сторінку PDF.")
            overlap=(legend*matrix).irect & pixels
            if not overlap.is_empty:
                legend_masks.append(overlap)
        if rectangle_union_area((m.x0,m.y0,m.x1,m.y1) for m in legend_masks)>=.9*w*h:
            raise ValueError("Виділені ділянки перекривають майже всю карту.")
        points=[(x*s-full.x0,y*s-full.y0,lon,lat) for x,y,lon,lat in page_points]
        if gcp_order not in (None,2):
            raise ValueError("Непідтримуваний порядок моделі.")
        if gcp_order:
            fit=fit_points(points,full.width,full.height,epsg,"Polynomial 2")
            gcps=fit["gcps"]
            for point in gcps:
                point.GCPPixel-=ox
                point.GCPLine-=oy
            gt=None
        else:
            fit=fit_points(points,full.width,full.height,epsg,"Affine")
            gt=list(fit["gt"])
            # Numerical roundoff in a truly north-up PDF should not make GIS
            # software treat the dataset as rotated and resample it on loading.
            if abs(gt[2]) <= abs(gt[1])*1e-10:
                gt[2]=0.0
            if abs(gt[4]) <= abs(gt[5])*1e-10:
                gt[4]=0.0
            gt[0],gt[3]=gdal.ApplyGeoTransform(gt,ox,oy)
            gt=tuple(gt)
            # An affine GeoTIFF directly stores georeferencing. No warp/interpolation.
            bounds=[gdal.ApplyGeoTransform(gt,x,y) for x in (0,w) for y in (0,h)]
            if fit["srs"].IsProjected():
                _,unproject=projection_functions(fit["srs"])
                bounds=unproject(bounds)
            if not all(math.isfinite(x) and math.isfinite(y) and -180.1<=x<=180.1 and -90.1<=y<=90.1
                       for x,y in bounds):
                raise ValueError("Краї карти після трансформації вийшли за межі допустимих координат.")
            gcps=None
        with tempfile.TemporaryDirectory(dir=out.parent) as directory:
            tmp=Path(directory)/out.name
            channels=4 if legend_masks else 3
            options=["TILED=YES","BLOCKXSIZE=512","BLOCKYSIZE=512","COMPRESS=DEFLATE",
                     "PREDICTOR=2","BIGTIFF=IF_SAFER","PHOTOMETRIC=RGB","NUM_THREADS=ALL_CPUS"]
            if legend_masks:
                options.append("ALPHA=NON-PREMULTIPLIED")
            ds=driver.Create(str(tmp),w,h,channels,gdal.GDT_Byte,options=options)
            software=export_software()
            try:
                ds.SetMetadataItem("TIFFTAG_SOFTWARE",software)
                if gcps:
                    ds.SetGCPs(gcps,fit["srs"].ExportToWkt())
                    ds.SetMetadataItem("GEOPDF_MODEL","GCP_POLYNOMIAL_2")
                else:
                    ds.SetGeoTransform(gt)
                    ds.SetSpatialRef(fit["srs"])
                    ds.SetMetadataItem("GEOPDF_MODEL","AFFINE")
                ds.SetMetadataItem("TIFFTAG_XRESOLUTION",str(dpi))
                ds.SetMetadataItem("TIFFTAG_YRESOLUTION",str(dpi))
                ds.SetMetadataItem("TIFFTAG_RESOLUTIONUNIT","2")
                tile=1024
                # Render a small bleed to preserve anti-aliasing at block boundaries.
                for y in range(0,h,tile):
                    for x in range(0,w,tile):
                        bw,bh=min(tile,w-x),min(tile,h-y)
                        xx,yy=x+pixels.x0,y+pixels.y0
                        clip=fitz.Rect((xx-4)/s,(yy-4)/s,(xx+bw+4)/s,(yy+bh+4)/s) & rect
                        pix=page.get_pixmap(matrix=matrix,clip=clip,colorspace=fitz.csRGB,alpha=False)
                        dx,dy=xx-pix.x,yy-pix.y
                        if dx<0 or dy<0 or dx+bw>pix.width or dy+bh>pix.height:
                            raise RuntimeError("Не вдалося отримати блок PDF без обрізання.")
                        rgb=rgb_from_pixmap(pix)[dy:dy+bh,dx:dx+bw,:]
                        if legend_masks:
                            block=np.empty((4,bh,bw),dtype=np.uint8)
                            block[:3]=rgb.transpose(2,0,1)
                            block[3].fill(255)
                            for mask in legend_masks:
                                x0,y0=max(xx,mask.x0),max(yy,mask.y0)
                                x1,y1=min(xx+bw,mask.x1),min(yy+bh,mask.y1)
                                if x1>x0 and y1>y0:
                                    # Remove rendered pixels too, not just their visibility.
                                    block[:,y0-yy:y1-yy,x0-xx:x1-xx]=0
                        else:
                            block=np.ascontiguousarray(rgb.transpose(2,0,1))
                        ds.WriteArray(block,xoff=x,yoff=y)
                ds.FlushCache()
            finally:
                ds=None
            check=gdal.Open(str(tmp))
            try:
                if (check.RasterXSize,check.RasterYSize)!=(w,h):
                    raise RuntimeError("Перевірка розміру GeoTIFF не пройшла.")
                if check.RasterCount!=channels or (legend_masks and
                        check.GetRasterBand(4).GetColorInterpretation()!=gdal.GCI_AlphaBand):
                    raise RuntimeError("Перевірка прозорості GeoTIFF не пройшла.")
                if check.GetMetadataItem("TIFFTAG_SOFTWARE")!=software:
                    raise RuntimeError("Не вдалося записати назву програми в метадані GeoTIFF.")
                if gcps:
                    actual=check.GetGCPs()
                    if len(actual)!=len(gcps) or not np.allclose(
                            [(p.GCPPixel,p.GCPLine,p.GCPX,p.GCPY) for p in actual],
                            [(p.GCPPixel,p.GCPLine,p.GCPX,p.GCPY) for p in gcps],rtol=0,atol=1e-7):
                        raise RuntimeError("Перевірка контрольних точок GeoTIFF не пройшла.")
                    transform=gdal.Transformer(check,None,["METHOD=GCP_POLYNOMIAL","MAX_GCP_ORDER=2"])
                    if transform is None:
                        raise RuntimeError("GDAL не розпізнав модель контрольних точок.")
                    crs=check.GetGCPSpatialRef()
                else:
                    if not np.allclose(check.GetGeoTransform(),gt,rtol=0,atol=1e-9):
                        raise RuntimeError("Перевірка афінної прив’язки GeoTIFF не пройшла.")
                    crs=check.GetSpatialRef()
                if crs is None:
                    raise RuntimeError("GeoTIFF не містить системи координат.")
                crs.SetAxisMappingStrategy(fit["srs"].GetAxisMappingStrategy())
                if not crs.IsSame(fit["srs"]):
                    raise RuntimeError("Система координат GeoTIFF не збігається з вибраною.")
            finally:
                check=None
            tmp.replace(out)
    return {"dpi":dpi,"width":w,"height":h}
