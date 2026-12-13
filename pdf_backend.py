"""Use optional MuPDF if present, otherwise QGIS's GDAL PDF driver."""
import math
_pymupdf=None
try:
    from .local_runtime import import_pymupdf
    _pymupdf=import_pymupdf()
    Matrix,Rect,IRect,Point,Pixmap=(_pymupdf.Matrix,_pymupdf.Rect,_pymupdf.IRect,
                                   _pymupdf.Point,_pymupdf.Pixmap)
    csRGB,csGRAY=_pymupdf.csRGB,_pymupdf.csGRAY
    open=_pymupdf.open
    NATIVE=True
except (ImportError,OSError):
    NATIVE = False
    import numpy as np
    from osgeo import gdal
    csRGB, csGRAY = 3, 1
    class Matrix:
        def __init__(self,x,y): self.x,self.y=x,y
    class Rect:
        def __init__(self,*args):
            if len(args)==1:
                a=args[0]; args=(a.x0,a.y0,a.x1,a.y1) if isinstance(a,Rect) else tuple(a)
            self.x0,self.y0,self.x1,self.y1=args
        width=property(lambda s:s.x1-s.x0)
        height=property(lambda s:s.y1-s.y0)
        is_empty=property(lambda s:s.width<=0 or s.height<=0)
        def get_area(self): return max(0,self.width)*max(0,self.height)
        def contains(self,b): return self.x0<=b.x0<=b.x1<=self.x1 and self.y0<=b.y0<=b.y1<=self.y1
        def __and__(self,b): return Rect(max(self.x0,b.x0),max(self.y0,b.y0),min(self.x1,b.x1),min(self.y1,b.y1))
        def __mul__(self,m): return Rect(self.x0*m.x,self.y0*m.y,self.x1*m.x,self.y1*m.y)
        @property
        def irect(self): return IRect(math.floor(self.x0),math.floor(self.y0),math.ceil(self.x1),math.ceil(self.y1))
    IRect=Rect
    class Pixmap:
        def __init__(self,colorspace,w,h,samples,alpha=False,x=0,y=0):
            self.width,self.height,self.samples,self.x,self.y=w,h,samples,x,y
            self.stride=w*colorspace; self.n=colorspace
        def save(self,path):
            ds=gdal.GetDriverByName('MEM').Create('',self.width,self.height,self.n,gdal.GDT_Byte)
            a=np.frombuffer(self.samples,np.uint8).reshape(self.height,self.width,self.n)
            for i in range(self.n): ds.GetRasterBand(i+1).WriteArray(a[:,:,i])
            out=gdal.GetDriverByName('PNG').CreateCopy(str(path),ds); out=None
    class Page:
        def __init__(self,path):
            self.path=path; self.ds=None; self.scale=None
            ds=self._open(72)
            self.rect=Rect(0,0,ds.RasterXSize,ds.RasterYSize)
        def _open(self,dpi):
            ds=gdal.OpenEx(self.path,gdal.OF_RASTER,allowed_drivers=['PDF'],open_options=['DPI='+str(dpi),'BANDS=3'])
            if ds is None: raise RuntimeError('GDAL у цій збірці QGIS не може відкрити PDF.')
            return ds
        def get_drawings(self): return []
        def get_text(self,*args,**kwargs): return [] if args[0]=='words' else ''
        def get_image_info(self): return []
        def get_pixmap(self,matrix,colorspace=csRGB,alpha=False,clip=None):
            s=matrix.x
            if self.scale!=s:
                self.ds=self._open(s*72); self.scale=s
            ds=self.ds
            full=(self.rect*matrix).irect
            box=((clip or self.rect)*matrix).irect & full
            x,y,w,h=map(int,(box.x0,box.y0,box.width,box.height))
            # GDAL and PDF page dimensions can round differently. Map to the actual raster.
            x0=round(x*ds.RasterXSize/full.width); y0=round(y*ds.RasterYSize/full.height)
            x1=round((x+w)*ds.RasterXSize/full.width); y1=round((y+h)*ds.RasterYSize/full.height)
            a=ds.ReadAsArray(x0,y0,max(1,x1-x0),max(1,y1-y0),buf_xsize=w,buf_ysize=h)
            if a is None: raise RuntimeError('Не вдалося прочитати растр PDF.')
            if a.ndim==2: a=np.repeat(a[None,:,:],3,axis=0)
            a=a[:3].astype(np.uint8)
            if colorspace==csGRAY: a=np.mean(a,axis=0).astype(np.uint8)
            else: a=a.transpose(1,2,0)
            return Pixmap(colorspace,w,h,np.ascontiguousarray(a).tobytes(),x=x,y=y)
    class Document:
        def __init__(self,path): self.page=Page(str(path))
        def __len__(self): return 1
        def __getitem__(self,i):
            if i!=0: raise IndexError(i)
            return self.page
        def __enter__(self): return self
        def __exit__(self,*args): self.page.ds=None
    def open(path): return Document(path)
