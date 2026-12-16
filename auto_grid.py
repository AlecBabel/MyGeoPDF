"""Detect a labelled, upright geographic graticule on a civilian PDF."""
from bisect import bisect_left
import csv
import io
import math
import os
import signal
import sys
import time
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from .diagnostics import log_error
from .grid_worker_result import read_result, write_result
from .grid_refs import (complete_suffix,map_mgrs_context,mgrs_point,mgrs_square,mgrs_tick,short_tick)
from .georef_export import (bounded_scale, render_page, rgb_from_pixmap, export_full_tiff,
                           LAMBERT_31, LAMBERT_LABEL, spatial_reference, projection_functions, crs_label)

_NUM = r"[0-9]{1,3}(?:[.,][0-9]+)?"
_LABEL = re.compile(
    rf"(?<![\w.,+-])({_NUM})\s*(?:[°º˚]\s*(?:({_NUM})\s*['′’]\s*(?:({_NUM})\s*[\"″”]\s*)?)?)?([NSEW])(?![A-Z0-9])",
    re.IGNORECASE)
_COMPACT = re.compile(r"^([0-9]{6,7})([NSEW])$",re.IGNORECASE)


# Apply only unambiguous names. Single letters whose meaning varies by
# language (such as O for east or west) must not be silently reinterpreted.
_HEMISPHERE_NAMES={
    "N": "north nord norden nördlich nördliche північ північна północ północna settentrionale",
    "S": "south sud süden süd südlich südliche південь південна południe południowa meridionale",
    "E": "east est osten ost östlich östliche схід східна wschód wschodnia orientale",
    "W": "west ouest ovest westen westlich westliche захід західна zachód zachodnia occidentale",
}
_HEMISPHERES={word:code for code,names in _HEMISPHERE_NAMES.items() for word in names.split()}
_HEMISPHERE_WORD="|".join(sorted(_HEMISPHERES,key=len,reverse=True))
_HEMISPHERE_END=re.compile(rf"(?<![^\W\d])({_HEMISPHERE_WORD})\.?$",re.I)
_HEMISPHERE_START=re.compile(rf"^({_HEMISPHERE_WORD})\.?\s*(?=\d)",re.I)


def read_label(text,axis_hint=None):
    text=text.strip().replace("˚","°").replace("º","°")
    # At small scan sizes the trailing minute mark can disappear. Accept
    # this only with a visible degree sign and an axis or explicit direction.
    missing_minute=re.fullmatch(r"([0-9]{1,3}°\s*[0-9]{1,2})(?:\s*([NSEW]))?",text,re.I)
    if missing_minute and (axis_hint or missing_minute[2]):
        text=missing_minute[1]+"′"+(missing_minute[2] or "")
    text=re.sub(r"(?<=°)[oO](?=\s*[′’'])","0",text,flags=re.I)
    if re.match(r"^\s*[EN]:",text,re.I):
        text=text[2:].strip()
    marks={"ПН":"N","ПД":"S","СХ":"E","ЗХ":"W"}
    text=re.sub(r"(Пн|Пд|Сх|Зх)\.?$",lambda m:marks[m[1].upper()],text,flags=re.I)
    def canonical(match):
        return _HEMISPHERES[match[1].casefold()]
    text=_HEMISPHERE_START.sub(canonical,_HEMISPHERE_END.sub(canonical,text))
    prefix=re.fullmatch(r"([NSEW])\s*([0-9].*)",text,re.I)
    if prefix:
        text=prefix[2]+prefix[1]
    unsigned=False
    if axis_hint=="x" and "°" in text:
        text=re.sub(r"^O\.?\s*(?=\d)|\s*O\.?$", "", text,flags=re.I)
    if axis_hint and ("°" in text or "º" in text) and not re.search(r"[NSEW]$",text,re.I):
        text+= "E" if axis_hint=="x" else "N"
        unsigned=True
    match = _LABEL.fullmatch(text)
    if match:
        deg, minute, second, hemisphere = match.groups()
    else:
        compact = _COMPACT.fullmatch(text)
        if not compact:
            return None
        digits, hemisphere = compact.groups()
        if len(digits) != (6 if hemisphere.upper() in "NS" else 7):
            return None
        deg, minute, second = digits[:-4],digits[-4:-2],digits[-2:]
    nums = [float((value or "0").replace(",",".")) for value in (deg,minute,second)]
    d,m,s = nums
    if m >= 60 or s >= 60 or (minute and d % 1) or (second and m % 1):
        return None
    hemisphere = hemisphere.upper()
    value = d+m/60+s/3600
    axis = "x" if hemisphere in "EW" else "y"
    if value > (180 if axis=="x" else 90):
        return None
    return ("u"+axis if unsigned else axis), (-value if hemisphere in "WS" else value)


_METRIC_NUMBER=r"[+−-]?(?:[0-9]{1,3}(?:[ \u00a0\u202f][0-9]{3})+|[0-9]{1,10})(?:[.,][0-9]{1,3})?"
_METRIC_AXIS=r"EASTING|NORTHING|EST|NORD|OSTWERT|NORDWERT|E|N"
_METRIC=re.compile(rf"\s*(?:(?P<head>{_METRIC_AXIS})\s*[:=]?\s*)?(?P<value>{_METRIC_NUMBER})"
                   rf"\s*(?P<unit>[mм])?\s*(?P<tail>{_METRIC_AXIS})?\s*",re.I)
_METRIC_Y={"NORTHING","NORD","NORDWERT","N"}


def projected_label(text,hint=None,*,interior=False):
    match=_METRIC.fullmatch(text)
    if not match:
        return None
    head,tail=((match[k] or "").upper() for k in ("head","tail"))
    if head and tail and (head in _METRIC_Y)!=(tail in _METRIC_Y):
        return None
    value=float(re.sub(r"\s","",match["value"]).replace("−","-").replace(",","."))
    if not math.isfinite(value) or abs(value)>1e9:
        return None
    if head or tail:
        axis="y" if (head or tail) in _METRIC_Y else "x"
        if hint and hint!=axis:
            return None
        return (axis,value) if match["unit"] or abs(value)>=1000 else None
    if hint and (match["unit"] or abs(value)>=1000):
        return hint,value
    # Bare full-length coordinates inside the sheet still need geometry and
    # sequence checks, and a projected metric CRS before export.
    if (match["unit"] and abs(value)>=1000) or (interior and abs(value)>=10000):
        return "?",value
    return None


def metric_grid_reference(crs):
    srs=spatial_reference(crs)
    if not srs.IsProjected() or not math.isclose(srs.GetLinearUnits(),1.,rel_tol=1e-8):
        raise ValueError("Для сітки в метрах оберіть проєктовану CRS з одиницями в метрах.")
    return srs


def collapse(values, maximum_gap):
    groups = []
    for x in sorted(values):
        if groups and x - groups[-1][-1] <= maximum_gap:
            groups[-1].append(x)
        else:
            groups.append([x])
    return [sum(g)/len(g) for g in groups]


def vector_segments(page):
    from . import pdf_backend
    if not pdf_backend.NATIVE:
        return
    from .pdf_backend import Point,Rect
    matrix=page.rotation_matrix
    # The compact API returns tuples instead of allocating Point/Rect objects
    # for every curve on a dense page. Materialize only plausible grid lines.
    compact=getattr(page,"get_cdrawings",None)
    for drawing in (compact() if compact else page.get_drawings()):
        for segment in drawing["items"]:
            if segment[0]=="l":
                pairs=[segment[1:3]]
            elif segment[0]=="re":
                rect=Rect(segment[1])
                pairs=[(rect.tl,rect.tr),(rect.tr,rect.br),(rect.br,rect.bl),(rect.bl,rect.tl)]
            else:
                continue
            for a,b in pairs:
                dx,dy=abs(a[0]-b[0]),abs(a[1]-b[1])
                if max(dx,dy)>=1.6 and min(dx,dy)<=max(.8,.18*max(dx,dy)):
                    yield Point(a)*matrix,Point(b)*matrix


def vector_lines(page,segments):
    out=[[],[]]
    for a,b in segments:
        dx,dy=abs(a.x-b.x),abs(a.y-b.y)
        if dx<=.8 and dy>=page.rect.height*.23:
            out[0].append((a.x+b.x)/2)
        if dy<=.8 and dx>=page.rect.width*.23:
            out[1].append((a.y+b.y)/2)
    return [collapse(axis,.9) for axis in out]


def map_frame(lines,width,height):
    result=[]
    for axis,size in zip(lines,(width,height)):
        trim=max(1.2,size*.001)
        low=[v for v in axis if trim<v<=size*.18]
        high=[v for v in axis if size*.82<=v<size-trim]
        # An isolated frame edge does not also define its opposite edge.
        # Skewed or cropped sheets often expose just one axis-aligned border.
        result.append((min(low) if low else 0.,
                       max(high) if high else size))
    (left,right),(top,bottom)=result
    return left,top,right,bottom


def vector_ticks(segments,frame):
    left,top,right,bottom=frame
    out=[[],[]]
    limit=min(150,max(22,min(right-left,bottom-top)*.085))
    gap=min(7,max(2,limit*.12))
    for a,b in segments:
        dx,dy=abs(a.x-b.x),abs(a.y-b.y)
        x,y=(a.x+b.x)/2,(a.y+b.y)/2
        if dx<=.8 and 2<=dy<=limit and left-1<=x<=right+1 and any(
              min(a.y,b.y)-gap<=edge<=max(a.y,b.y)+gap for edge in (top,bottom)):
            out[0].append(x)
        if dy<=.8 and 2<=dx<=limit and top-1<=y<=bottom+1 and any(
              min(a.x,b.x)-gap<=edge<=max(a.x,b.x)+gap for edge in (left,right)):
            out[1].append(y)
    return out


def raster_ticks(rgb,scale,frame):
    import numpy as np
    l,t,r,b=[round(v*scale) for v in frame]
    h,w=rgb.shape[:2]
    depth=max(4,round(19*scale))
    gap=max(2,round(1.6*scale))
    minimum=max(3,round(3*scale))
    sides=((rgb[max(0,t-depth):max(0,t-gap),max(0,l):min(r,w)],False,l,0),
           (rgb[min(h,b+gap):min(h,b+depth),max(0,l):min(r,w)],False,l,0),
           (rgb[max(0,t):min(b,h),max(0,l-depth):max(0,l-gap)],True,t,1),
           (rgb[max(0,t):min(b,h),min(w,r+gap):min(w,r+depth)],True,t,1))
    out=[[],[]]
    for part,vertical,offset,axis in sides:
        if min(part.shape[:2])<minimum:
            continue
        dark=(part.max(axis=2)<150) & (np.ptp(part,axis=2)<48)
        profiles=dark if vertical else dark.T
        ids=np.flatnonzero(profiles.sum(axis=1)>=minimum)
        picks=[int(i) for i in ids if longest_run(profiles[i])>=minimum]
        # A ruler tick is narrow across its direction; discard dark blocks.
        groups=[]
        for pos in picks:
            if groups and pos-groups[-1][-1]<=1:
                groups[-1].append(pos)
            else:
                groups.append([pos])
        positions=[(sum(g)/len(g)+offset)/scale for g in groups if len(g)<=max(3,3*scale)]
        if len(positions)<=160:
            out[axis].extend(positions)
    return out


def longest_run(mask):
    import numpy as np
    prior = np.maximum.accumulate(np.where(mask,-1,np.arange(len(mask))))
    return (np.arange(len(mask))-prior).max(initial=0)


def raster_lines(rgb, sx, sy):
    import numpy as np
    # Dark, nearly neutral continuous lines, not short letters or thin map strokes.
    dark = (rgb.max(axis=2) < 195) & (np.ptp(rgb,axis=2) < 54)
    result = []
    for img,scale in ((dark.T,sx),(dark,sy)):
        thresh = int(img.shape[1]*.24)
        ids = np.flatnonzero(img.sum(axis=1)>=thresh)
        picks = [int(i) for i in ids if longest_run(img[i])>=thresh]
        result.append([p/scale for p in collapse(picks, max(2.0,scale))])
    return result


def word_records(page,frame=None):
    from . import pdf_backend
    if not pdf_backend.NATIVE:
        return
    from .pdf_backend import Rect
    for x0,y0,x1,y1,t,block,line,num in page.get_text("words"):
        b = Rect(x0,y0,x1,y1)*page.rotation_matrix
        group=(block,line)
        if frame is not None:
            left,top,right,bottom=frame
            cx,cy=(b.x0+b.x1)/2,(b.y0+b.y1)/2
            mx,my=max(8,min(130,page.rect.width*.04)),max(8,min(130,page.rect.height*.04))
            dx,dy=min(abs(cx-left),abs(cx-right)),min(abs(cy-top),abs(cy-bottom))
            if min(dx/mx,dy/my)<=1:
                group=("pdf",block,line,0,"x" if dy/my<dx/mx else "y")
        yield b.x0,b.y0,b.x1,b.y1,t,group,num


def edge_jobs(page, frame, requested, outside=False):
    from .pdf_backend import Rect
    left,top,right,bottom=frame
    w,h=page.rect.width,page.rect.height
    mx,my=min(250,max(18,w*.085)),min(250,max(18,h*.085))
    inside_y=6 if outside else max(10,my*.35)
    inside_x=6 if outside else max(10,mx*.35)
    strips=[(Rect(0,max(0,top-max(my,min(top,h*.18))),w,min(h,top+inside_y)),True),
            (Rect(max(0,left-max(mx,min(left,w*.18))),0,min(w,left+inside_x),h),False),
            (Rect(0,max(0,bottom-inside_y),w,min(h,bottom+max(my,min(h-bottom,h*.18)))),True),
            (Rect(max(0,right-inside_x),0,min(w,right+max(mx,min(w-right,w*.18))),h),False)]
    def windows(strip,horizontal):
        extent=strip.width if horizontal else strip.height
        count=max(1,math.ceil(extent*requested/(2400 if outside else 1850)))
        for j in range(count):
            a=max(0,extent*j/count-min(100,extent*.10))
            b=min(extent,extent*(j+1)/count+min(100,extent*.10))
            if horizontal:
                yield Rect(strip.x0+a,strip.y0,strip.x0+b,strip.y1)
            else:
                yield Rect(strip.x0,strip.y0+a,strip.x1,strip.y0+b)
    # Alternate top/left/bottom/right so slow runs still process both axes.
    batches=[list(windows(*job)) for job in strips]
    for j in range(max(map(len,batches))):
        for side,batch in enumerate(batches):
            if j<len(batch):
                yield batch[j],side


from .crs_autodetect import legend_reference,printed_crs_codes
from .local_runtime import OCR_MODELS,ocr_runtime,ocr_command,available_ocr_languages,worker_environment,map_ocr_languages,worker_python,windows_taskkill


def interior_tiles(frame,requested):
    from .pdf_backend import Rect
    left,top,right,bottom=frame
    width,height=right-left,bottom-top
    if min(width,height)<30:
        return
    cols=min(4,max(1,math.ceil(width*requested/1200)))
    rows=min(4,max(1,math.ceil(height*requested/1200)))
    dx,dy=width/cols,height/rows
    overlap=min(45,max(14,min(dx,dy)*.12))
    # Spread early results across the sheet rather than reading only one corner.
    order=sorted(((row,col) for row in range(rows) for col in range(cols)),
                 key=lambda cell:((cell[0]+cell[1])%2,cell))
    for row,col in order:
        yield Rect(max(left,left+col*dx-overlap),max(top,top+row*dy-overlap),
                   min(right,left+(col+1)*dx+overlap),min(bottom,top+(row+1)*dy+overlap))


def mask_grid_ink(gray,pix,scale,pool):
    """Remove long, thin grid strokes from an OCR tile, not from the source."""
    import numpy as np
    cleaned=gray.copy()
    for axis,positions in pool.items():
        original=gray.T if axis=="x" else gray
        target=cleaned.T if axis=="x" else cleaned
        offset=pix.x if axis=="x" else pix.y
        radius=max(2,round(1.5*scale))
        for pos in positions:
            approx=round(pos*scale-offset)
            if not 1<=approx<original.shape[0]-1:
                continue
            begin,end=max(1,approx-radius),min(original.shape[0]-1,approx+radius+1)
            dark=(original[begin:end]<165).mean(axis=1)>.63
            indices=np.flatnonzero(dark)
            if not len(indices):
                continue
            start,stop=begin+int(indices[0]),begin+int(indices[-1])+1
            if stop-start>max(3,round(2*scale)):
                continue
            # Keep transverse strokes that visibly continue on both sides.
            transverse=(original[start-1]<175)&(original[stop]<175)
            target[start:stop,~transverse]=255
    return cleaned


def ocr_words(page,frame,exe=None,requested=4,deadline=None,issues=None,outside=False,
              turns=(0,0,0,0),languages=None,tiles=None,interior_turn=0,grid_ink=None):
    from . import pdf_backend as fitz
    import numpy as np
    if exe is None:
        exe=ocr_runtime()
    if not exe:
        raise ValueError("OCR недоступне. Перевірте tesserocr у QPIP або наявність Tesseract.")
    if languages is None:
        languages=map_ocr_languages(available_ocr_languages(exe))
    if not languages:
        raise ValueError("Немає доступних моделей OCR.")
    issues=issues if issues is not None else []
    budget=deadline if deadline is not None else time.monotonic()+60
    from .ocr_parallel import run_ocr_windows

    def render(job,filename):
        i,(clip,side)=job
        axis_hint=None if side is None else "x" if side%2==0 else "y"
        scale=bounded_scale(clip.width,clip.height,requested,max_pixels=960_000 if outside else 1_650_000,max_side=2800)
        pix=page.get_pixmap(matrix=fitz.Matrix(scale,scale),clip=clip,colorspace=fitz.csGRAY,alpha=False)
        rotation=interior_turn if side is None else turns[side]
        if rotation or grid_ink:
            gray=np.frombuffer(pix.samples,dtype=np.uint8).reshape(pix.height,pix.stride)[:,:pix.width]
            if grid_ink:
                gray=mask_grid_ink(gray,pix,scale,grid_ink)
            rotated=np.ascontiguousarray(np.rot90(gray,rotation))
            fitz.Pixmap(fitz.csGRAY,rotated.shape[1],rotated.shape[0],rotated.tobytes(),False).save(filename)
            view_width,view_height=rotated.shape[1],rotated.shape[0]
        else:
            pix.save(filename)
            view_width,view_height=pix.width,pix.height
        return i,scale,pix.x,pix.y,pix.width,pix.height,rotation,view_width,view_height,axis_hint

    def command(filename):
        return ocr_command(exe,"+".join(languages),tsv=True,image=filename)

    jobs=(enumerate((clip,None) for clip in tiles) if tiles is not None else
          ((i,job) for i,job in enumerate(edge_jobs(page,frame,requested,outside))
           if turns[job[1]] is not None))
    for info,run in run_ocr_windows(jobs,render,command,budget,issues,image_stdin=not isinstance(exe,tuple),cwd=OCR_MODELS):
        i,scale,px,py,pw,ph,rotation,view_width,view_height,axis_hint=info
        if run.returncode:
            raw=run.stderr.decode("utf-8",errors="replace").casefold()
            if "traineddata" in raw or "language" in raw:
                raise RuntimeError("Tesseract не може завантажити потрібні моделі OCR.")
            issues.append("Tesseract не прочитав один із фрагментів")
            continue
        for item in csv.DictReader(io.StringIO(run.stdout.decode("utf-8",errors="replace")),delimiter="\t"):
            text=item.get("text","").strip()
            if not text or float(item["conf"])<64:
                continue
            x,y,a,b=(int(item[k]) for k in ("left","top","width","height"))
            if min(x,y,view_width-x-a,view_height-y-b)<2:
                continue
            l,t,r,bot=x,y,x+a,y+b
            l,t,r,bot=unrotate_ocr_box((l,t,r,bot),pw,ph,rotation)
            line=(i,item["block_num"],item["par_num"],item["line_num"],axis_hint)
            yield (l+px)/scale,(t+py)/scale,(r+px)/scale,(bot+py)/scale,text,line,int(item["word_num"])


def unrotate_ocr_box(box,width,height,turn):
    left,top,right,bottom=box
    if turn==1:
        return width-bottom,left,width-top,right
    if turn==-1:
        return top,height-right,bottom,height-left
    if turn==2:
        return width-right,height-bottom,width-left,height-top
    return box


def ocr_words_too_far(a,b):
    # Word order comes from OCR; page-space boxes may run in any direction.
    gap=max(0,b[0]-a[2],a[0]-b[2],b[1]-a[3],a[1]-b[3])
    line_height=max(min(a[2]-a[0],a[3]-a[1]),min(b[2]-b[0],b[3]-b[1]))
    return gap>max(14,1.6*line_height)


def label_boxes(records,*,interior=False,projected=False,special=None,captions=None):
    grouped = {}
    for x,y,r,b,text,line,word in records:
        grouped.setdefault(line,[]).append((x,y,r,b,text,word))
    for group,words in grouped.items():
        words.sort(key=lambda k:k[-1])
        i=0
        while i<len(words):
            matches = []
            for count in range(1,min(6,len(words)-i)+1):
                part = words[i:i+count]
                if count>1 and any(ocr_words_too_far(first,next_word)
                                   for first,next_word in zip(part,part[1:])):
                    break
                hint=group[-1] if len(group)==5 else None
                text=" ".join(p[4] for p in part)
                if special=="short":
                    tick=short_tick(text,hint)
                    coord=(hint,tick) if tick is not None else None
                elif special=="mgrs":
                    point=mgrs_point(text) if re.search(r"\d[A-Za-z ]",text) else None
                    coord=("mgrs",point) if point is not None else None
                elif special=="context":
                    found=map_mgrs_context(text)
                    coord=("context",next(iter(found))) if len(found)==1 else None
                elif projected:
                    coord=projected_label(text,hint if not interior else None,interior=interior)
                elif interior:
                    if not any(mark in text for mark in "°º˚"):
                        continue
                    coord=read_label(text)
                    if not coord:
                        candidate=read_label(text,"x")
                        coord=("u?",candidate[1]) if candidate and candidate[0]=="ux" else None
                else:
                    coord=read_label(text,hint)
                if coord and (special or interior or hint is None or hint==coord[0][-1] or
                              (group[0]=="pdf" and len(coord[0])==1)):
                    matches.append((count,coord,part))
            if not matches:
                i += 1
                continue
            count,(axis,value),part = matches[-1]
            box=(min(p[0] for p in part),min(p[1] for p in part),
                 max(p[2] for p in part),max(p[3] for p in part))
            if captions is not None:
                captions.append((axis,value,box," ".join(p[4] for p in part),projected))
            yield axis,value,box
            i += count


class InsufficientGrid(ValueError):
    pass


def collect_candidates(lines,labels,width,height,frame=None):
    xs,ys = lines
    pairs = {"x":{x:[] for x in xs},"y":{y:[] for y in ys}}
    left,top,right,bottom=frame or (0,0,width,height)
    for axis,value,(l,t,r,b) in labels:
        along,across,mid,border = (xs,ys,(l+r)/2,(t+b)/2) if axis=="x" else (ys,xs,(t+b)/2,(l+r)/2)
        if not along:
            continue
        margin = max(12.0,(height if axis=="x" else width)*.035)
        low,high=(top,bottom) if axis=="x" else (left,right)
        if low+margin < border < high-margin:
            continue
        j=min(range(len(along)),key=lambda k:abs(along[k]-mid))
        spacing=min((abs(along[j]-v) for v in along if abs(along[j]-v)>12),default=150)
        label_size=(r-l) if axis=="x" else (b-t)
        if abs(along[j]-mid)>min(.29*spacing,max(21,.60*label_size)):
            continue
        values = pairs[axis][along[j]]
        if all(abs(current-value)>1e-7 for current in values):
            values.append(value)
    return pairs


def interior_line_pool(lines,frame):
    l,t,r,b=frame
    # Only continuous detected lines, not isolated ticks or the frame itself.
    return {a:tuple(p for p in positions if lo+3<p<hi-3)
            for a,positions,lo,hi in (("x",lines[0],l,r),("y",lines[1],t,b))}


def interior_observations(labels,pool,frame,*,projected=False):
    left,top,right,bottom=frame
    result={"x":{},"y":{}}
    for spec,value,box in labels:
        x0,y0,x1,y1=box
        cx,cy=(x0+x1)/2,(y0+y1)/2
        if not (left+8<cx<right-8 and top+8<cy<bottom-8):
            continue
        matches=[]
        for axis in (("x","y") if spec in ("u?","?") else (spec[-1],)):
            if not projected and axis=="y" and abs(value)>90:
                continue
            start,end=(x0,x1) if axis=="x" else (y0,y1)
            center=(start+end)/2
            positions=pool[axis]
            j=bisect_left(positions,center)
            candidates=[]
            for k in (j-1,j):
                if not 0<=k<len(positions):
                    continue
                p=positions[k]
                spacing=min(p-positions[k-1] if k else math.inf,
                            positions[k+1]-p if k+1<len(positions) else math.inf)
                gap=max(0,start-p,p-end)
                distance=abs(p-center)
                if gap<=min(8,.12*spacing) and distance<=min(30,.26*spacing,max(8,(end-start)*.66)):
                    candidates.append((gap+.3*distance,axis,p,(p,cy) if axis=="x" else (cx,p)))
            matches.extend(candidates)
        matches.sort()
        if not matches or (len(matches)>1 and matches[1][0]-matches[0][0]<2):
            continue
        score,axis,pos,anchor=matches[0]
        options=result[axis].setdefault(pos,{})
        key=(len(spec)>1,round(value,7))
        if key not in options or score<options[key][0]:
            options[key]=(score,anchor)
    return result


def add_interior_observations(choices,unsigned,anchors,observed,w,h,*,rescue=False):
    """Fill missing lines only when the readings form a coherent axis."""
    import numpy as np
    count=0
    for axis,extent in (("x",w),("y",h)):
        existing=set(choices[axis])|set(unsigned[axis])
        fixed={p:v[0] for p,v in choices[axis].items() if len(v)==1}
        magnitudes={p:v[0] for p,v in unsigned[axis].items() if len(v)==1 and p not in fixed}
        proposed={}
        for pos,options in observed[axis].items():
            if pos in existing:
                continue
            signed=[key for key in options if not key[0]]
            if len(signed)==1 and all(abs(signed[0][1])==v for flag,v in options if flag):
                key=signed[0]
            elif len(options)==1:
                key=next(iter(options))
            else:
                continue
            unknown,value=key
            proposed[pos]=(unknown,value,options[key][1])
        if not proposed:
            continue
        acceptable=[]
        signs=(1,-1) if magnitudes or any(row[0] for row in proposed.values()) else (1,)
        for sign in signs:
            base={**{p:sign*v for p,v in magnitudes.items()},**fixed}
            points={p:(sign*v if unknown else v) for p,(unknown,v,_) in proposed.items()}
            if len(base)>=2:
                px,vals=np.array(sorted(base.items())).T
                slope,offset=np.polyfit(px,vals,1)
                if abs(slope)<1e-12:
                    continue
                tol=min(3.5,.09*min(np.diff(px)))
                points={p:v for p,v in points.items() if abs((slope*p+offset-v)/slope)<=tol}
            combined={p:[v] for p,v in {**base,**points}.items()}
            if rescue and not base and len(points)>=4 and not coherent_axis(combined,extent):
                combined,_=reconcile_axis(combined,force=True)
                points={p:v for p,v in points.items() if p in combined}
            increasing=axis=="x"
            expected=sorted(next(iter(v)) for v in combined.values())
            if not increasing:
                expected=expected[::-1]
            ordered=[combined[p][0] for p in sorted(combined)]
            if points and ordered==expected and coherent_axis(combined,extent):
                acceptable.append(set(points))
        keep=set.intersection(*acceptable) if acceptable else set()
        for p in sorted(keep):
            unknown,value,anchor=proposed[p]
            (unsigned if unknown else choices)[axis][p]=[value]
            anchors[axis][p]=anchor
            count+=1
    return count


def resolve_ocr_overlap(choices):
    """Use independent neighbouring ticks only to break uniquely supported ties."""
    import numpy as np
    resolved={axis:dict(vals) for axis,vals in choices.items()}
    for axis,vals in choices.items():
        anchors=sorted((position,values[0]) for position,values in vals.items() if len(values)==1)
        if len(anchors)<3:
            continue
        pixels,degrees=np.array(anchors).T
        slope,offset=np.polyfit(pixels,degrees,1)
        if (axis=="x" and slope<=0) or (axis=="y" and slope>=0):
            continue
        tolerance=abs(slope)*min(2.2,.04*np.min(np.diff(pixels)))
        if abs(slope)<1e-12 or not all(
            abs(np.polyval(np.polyfit(np.delete(pixels,i),np.delete(degrees,i),1),
                           pixels[i])-degrees[i])<=tolerance for i in range(len(pixels))):
            continue
        for position,values in vals.items():
            spacing=1.05*np.max(np.diff(pixels))
            if len(values)>1 and pixels[0]-spacing<position<pixels[-1]+spacing:
                compatible=[v for v in values if abs(v-(slope*position+offset))<=tolerance]
                if len(compatible)==1:
                    resolved[axis][position]=compatible
    return resolved


def resolve_candidates(candidates):
    if any(len(values)>1 for axis in candidates.values() for values in axis.values()):
        raise ValueError("Одна лінія має суперечливі координати.")
    return {name:{pos:values[0] for pos,values in axis.items() if len(values)==1}
            for name,axis in candidates.items()}


def validate_pairs(pairs,width,height,*,check_linearity=True):
    import numpy as np
    holdouts=[]
    for axis in ("x","y"):
        choice = sorted(pairs[axis].items())
        if len(choice)<3:
            raise InsufficientGrid(f"Однозначні підписи {'довготи' if axis=='x' else 'широти'}: {len(choice)}. Потрібно ≥3.")
        p,c=np.array(choice).T
        if np.ptp(p)<.22*(width if axis=="x" else height):
            raise ValueError("Надто мала відстань між підписами сітки.")
        slope=float(np.polyfit(p,c,1)[0])
        if len(set(c))<len(c):
            name="Довготи" if axis=="x" else "Широти"
            from collections import Counter
            repeated=", ".join(f"{v:g}°" for v,n in Counter(c).items() if n>1)
            raise ValueError(f"{name} {repeated} повторюються. Залиште по одному рядку для кожної координати.")
        if not ((np.diff(c)>0).all() if axis=="x" else (np.diff(c)<0).all()):
            raise ValueError("Координати повторюються або не впорядковані. "
                             "Перевірте порядок підписів сітки.")
        if not check_linearity:
            continue
        for i in range(len(p)):
            fit=np.polyfit(np.delete(p,i),np.delete(c,i),1)
            delta=float(np.polyval(fit,p[i])-c[i])
            if abs(delta/slope)>min(3.5,.09*np.min(np.diff(p))):
                raise ValueError("Підписи сітки не узгоджуються. GeoTIFF не створено.")
            holdouts.append((axis,delta))
    center_lat=float(np.mean(list(pairs["y"].values())))
    dm=[delta*111195*(np.cos(np.radians(center_lat)) if axis=="x" else 1)
        for axis,delta in holdouts]
    return (pairs,float(np.sqrt(np.mean(np.square(dm)))),float(max(abs(v) for v in dm))) if dm else (pairs,0.,0.)


def duplicated_labels(values):
    from collections import Counter
    ids=Counter(round(v,7) for options in values.values() for v in options)
    return any(n>1 for n in ids.values()) or any(len(options)>1 for options in values.values())


def reconcile_axis(values,*,force=False):
    """Keep a position per value, using only an independently consistent sequence."""
    import numpy as np
    from itertools import combinations
    if not force and not duplicated_labels(values):
        return values,0
    rows=sorted((float(p),round(float(v),7)) for p,options in values.items() for v in options)
    levels=sorted(set(v for _,v in rows))
    if len(levels)<3 or len(rows)>210:
        return values,0
    pos,coord=np.asarray(rows).T
    grouped={v:np.flatnonzero(coord==v) for v in levels}
    required=max(3,math.ceil(len(levels)*.60))
    span=max(pos)-min(pos)
    min_gap=min(float(v-u) for u,v in zip(levels,levels[1:]))
    best={}
    for j,k in combinations(range(len(rows)),2):
        if abs(pos[k]-pos[j])<max(30,span*.24) or coord[k]==coord[j]:
            continue
        step=(pos[k]-pos[j])/(coord[k]-coord[j])
        tolerance=min(6,max(2.8,abs(step)*min_gap*.034))
        err=np.abs(pos-(pos[j]+step*(coord-coord[j])))
        prelim=[]
        used=set()
        for v,indices in grouped.items():
            n=int(indices[np.argmin(err[indices])])
            if err[n]<=tolerance and pos[n] not in used:
                prelim.append(n)
                used.add(pos[n])
        if len(prelim)<required:
            continue
        # Refine then enforce strictly one location for each latitude/longitude.
        if np.ptp(pos[prelim])<span*.37:
            continue
        for _ in range(2):
            m,c=np.polyfit(coord[prelim],pos[prelim],1)
            err=np.abs(pos-(m*coord+c))
            keep={}
            for v,indices in grouped.items():
                n=int(indices[np.argmin(err[indices])])
                if err[n]<=tolerance and pos[n] not in keep:
                    keep[pos[n]]=n
            prelim=list(keep.values())
            if len(prelim)<required:
                break
        if len(prelim)<required:
            continue
        sorted_idx=sorted(prelim,key=lambda n:pos[n])
        taken=coord[sorted_idx]
        if not (np.all(np.diff(taken)>0) or np.all(np.diff(taken)<0)):
            continue
        # Use the same leave-one-out gate as the regular editor.
        while len(sorted_idx)>=required:
            x,y=pos[sorted_idx],coord[sorted_idx]
            m,c=np.polyfit(x,y,1)
            threshold=min(3.5,.09*np.min(np.diff(x)))
            loo=np.asarray([abs(np.polyval(np.polyfit(np.delete(x,j),np.delete(y,j),1),x[j])-y[j])
                            /abs(m) for j in range(len(x))])
            if max(loo)<=threshold:
                break
            sorted_idx.pop(int(np.argmax(loo)))
        if len(sorted_idx)<required:
            continue
        key=tuple(sorted_idx)
        best[key]=(len(key),float(np.ptp(pos[sorted_idx])),float(np.sqrt(np.mean(loo**2))))
    if not best:
        return values,0
    ranking=sorted(best,key=lambda k:(-best[k][0],-best[k][1],best[k][2]))
    primary=ranking[0]
    # Do not decide between equally supported but genuinely different readings.
    for alternative in ranking[1:]:
        if len(alternative)<len(primary):
            break
        if abs(best[alternative][1]-best[primary][1])>max(8,span*.075):
            continue
        other={coord[n]:pos[n] for n in alternative}
        main={coord[n]:pos[n] for n in primary}
        if set(main)!=set(other) and best[alternative][2]<=best[primary][2]+.8:
            return values,0
        shared=set(main)&set(other)
        if any(abs(main[v]-other[v])>max(9,span*.018) for v in shared) and best[alternative][2]<=best[primary][2]+.8:
            return values,0
    found={float(pos[n]):[float(coord[n])] for n in primary}
    return found,len(rows)-len(found)


def filter_alignment(signed,unsigned):
    changes=0
    for family in (unsigned,signed):
        for axis,values in family.items():
            clean,count=reconcile_axis(values)
            family[axis]=clean
            changes+=count
    return changes


def unlabelled_grid_geometry(page,frame):
    """Find probable line families without inventing coordinate values."""
    import numpy as np
    l,t,r,b=frame
    if min(r-l,b-t)<90:
        return None
    pix,scale=render_page(page,min(1.7,1550/max(page.rect.width,page.rect.height)))
    rgb=rgb_from_pixmap(pix)
    left,top,right,bottom=(round(v*scale) for v in frame)
    left,top=max(0,left),max(0,top)
    rgb=rgb[top:bottom,left:right]
    if min(rgb.shape[:2])<90:
        return None
    intensity=rgb.max(axis=2)
    neutral=np.ptp(rgb,axis=2)
    del rgb,pix

    def family(ink):
        length,breadth=ink.shape
        sample=np.linspace(length*.07,length*.93,min(108,length),dtype=int)
        row,col=np.nonzero(ink[sample])
        y=sample[row]
        padding=round(length*.23)+4
        buckets=breadth+2*padding
        possible=[]
        increment=1/max(220,int(length*.76))
        for slope in np.linspace(-.18,.18,math.ceil(.36/increment)+1):
            pos=col-np.rint((y-length/2)*slope).astype(int)+padding
            votes=np.bincount(pos,minlength=buckets)
            remaining=np.flatnonzero(votes>=len(sample)*.49)
            if not len(remaining):
                continue
            for key in remaining[np.argsort(votes[remaining])[-9:]]:
                midpoint=int(key-padding)
                if not .075*breadth<midpoint<.925*breadth:
                    continue
                predicted=np.rint(midpoint+(sample-length/2)*slope).astype(int)
                inside=(predicted>=2)&(predicted<breadth-2)
                hit=np.zeros(len(sample),dtype=bool)
                for dx in (-1,0,1):
                    hit[inside] |= ink[sample[inside],predicted[inside]+dx]
                quarters=[float(part.mean()) for part in np.array_split(hit,4)]
                if min(quarters)>=.50 and hit.mean()>=.74:
                    possible.append((float(hit.mean())+.15*min(quarters),float(slope),midpoint))
        strong=[]
        for score,slope,mid in sorted(possible,reverse=True):
            if all(abs(mid-other[2])>max(12,.028*breadth) for other in strong):
                strong.append((score,slope,mid))
        groups=[]
        for _,slope,_ in strong:
            group=sorted((p for p in strong if abs(p[1]-slope)<.019),key=lambda p:p[2])
            if len(group)<2 or group[-1][2]-group[0][2]<.18*breadth:
                continue
            if len(group)>2:
                gaps=np.diff([p[2] for p in group])
                gap=min(gaps)
                if any(abs(d/gap-round(d/gap))*gap>max(5.,gap*.12) for d in gaps):
                    continue
            groups.append(group)
        return max(groups,key=lambda g:(len(g),sum(p[0] for p in g)),default=[])

    for cutoff,chroma,min_lines in ((145,45,4),(209,26,5)):
        crop=(intensity<cutoff)&(neutral<chroma)
        vertical=family(crop)
        horizontal=family(crop.T)
        if (vertical and horizontal and len(vertical)+len(horizontal)>=min_lines
                and abs(float(np.median([v[1] for v in vertical]))+
                        float(np.median([v[1] for v in horizontal])))<=.065):
            break
    else:
        return None
    lines={"x":{},"y":{}}
    for axis,rows in (("x",vertical),("y",horizontal)):
        for _,slope,midpoint in rows[:12]:
            if axis=="x":
                reference=t
                intercept=(left+midpoint)/scale-slope*(top+crop.shape[0]/2)/scale
            else:
                reference=r
                intercept=(top+midpoint)/scale-slope*(left+crop.shape[1]/2)/scale
            lines[axis][round(slope*reference+intercept,3)]=(slope,intercept)
    return lines


def read_probable_edge_labels(page,frame,geometry,choices,unsigned,anchors,issues,*,captions=None):
    """Read a single small label at each intersection with a visible margin."""
    import numpy as np
    from . import pdf_backend as fitz
    from .ocr_parallel import run_ocr_windows

    runtime=ocr_runtime()
    if not runtime:
        return 0
    available=available_ocr_languages(runtime)
    languages=map_ocr_languages(available)
    if not languages:
        return 0
    # A single numeric label is normally clearer with one model. Keep the
    # configured language when it is available to read local hemisphere letters.
    lang=languages[0]
    w,h=page.rect.width,page.rect.height
    left,top,right,bottom=frame
    depth=min(28.,max(16.,min(w,h)*.023))
    jobs=[]
    for axis in ("x","y"):
        size=h if axis=="x" else w
        extent=w if axis=="x" else h
        edges=(top,bottom) if axis=="x" else (left,right)
        for side,edge in enumerate(edges):
            outside=(size-edge) if side else edge
            if outside<8:
                continue
            lo,hi=(edge+1,min(size,edge+depth)) if side else (max(0,edge-depth),edge-1)
            positions=sorted((slope*edge+offset,key) for key,(slope,offset) in geometry[axis].items())
            for i,(pos,key) in enumerate(positions):
                if choices[axis].get(key) or unsigned[axis].get(key):
                    continue
                adjacent=[abs(pos-positions[j][0]) for j in (i-1,i+1) if 0<=j<len(positions)]
                radius=min(36.,max(23.,extent*.026),min(adjacent,default=180)*.38)
                a,b=max(0,pos-radius),min(extent,pos+radius)
                if b-a<20:
                    continue
                clip=fitz.Rect(a,lo,b,hi) if axis=="x" else fitz.Rect(lo,a,hi,b)
                turns=(0,2) if axis=="x" else (1,-1)
                for turn in turns:
                    jobs.append((axis,key,side,turn,clip,(pos,edge) if axis=="x" else (edge,pos)))

    def render(job,filename):
        axis,key,side,turn,clip,point,scale=job
        pix=page.get_pixmap(matrix=fitz.Matrix(scale,scale),clip=clip,colorspace=fitz.csGRAY,alpha=False)
        gray=np.frombuffer(pix.samples,dtype=np.uint8).reshape(pix.height,pix.stride)[:,:pix.width]
        padded=np.ascontiguousarray(np.pad(np.rot90(gray,turn),12,constant_values=255))
        fitz.Pixmap(fitz.csGRAY,padded.shape[1],padded.shape[0],padded.tobytes(),False).save(filename)
        return axis,key,side,point

    def command(filename):
        return ocr_command(runtime,lang,psm=7,image=filename)

    found={}
    deadline=time.monotonic()+12

    def collect(batch):
        for (axis,key,side,point),run in run_ocr_windows(
                batch,render,command,deadline,issues,
                image_stdin=not isinstance(runtime,tuple),cwd=OCR_MODELS):
            if run.returncode:
                continue
            raw=run.stdout.decode("utf-8",errors="replace").strip()
            original=raw
            # A minute mark is often read as ! at low resolution. Correct it
            # only when both the degree sign and minute digits are present.
            raw=re.sub(r"(°\s*\d{1,2})!$",r"\1′",raw)
            if not re.search(r"[°º˚]",raw):
                continue
            label=read_label(raw,axis)
            if label and label[0][-1]==axis:
                found.setdefault((axis,key),{})[(label[0],round(label[1],8))]=(point,original)

    collect([(*job,4) for job in jobs[:40]])
    pending=[job for job in jobs if job[:2] not in found]
    collect([(*job,6) for job in pending[:24]])
    count=0
    for (axis,key),options in found.items():
        if len(options)!=1:
            continue
        (kind,value),(point,original)=next(iter(options.items()))
        if captions is not None:
            captions.append((kind,value,(*point,*point),original,False))
        if len(kind)>1:
            unsigned[axis][key]=[value]
        else:
            choices[axis][key]=[value]
        anchors[axis][key]=point
        count+=1
    return count


def fill_probable_grid(likely,choices,unsigned,anchors,labels,frame):
    """Preserve recognized labels; attach blanks only to plausible physical lines."""
    if not likely:
        return None
    known={a:dict(anchors[a]) for a in ("x","y")}
    review_anchors(known,choices,unsigned,None,labels,frame)
    output={"x":{},"y":{}}
    lines={"x":{},"y":{}}
    for axis in ("x","y"):
        used=set()
        for pos,values in choices[axis].items():
            x,y=known[axis].get(pos,((pos,frame[1]) if axis=="x" else (frame[2],pos)))
            width_coord=x if axis=="x" else y
            cross=y if axis=="x" else x
            matches=[(abs(m*cross+b-width_coord),k) for k,(m,b) in likely[axis].items() if k not in used]
            if not matches:
                return None
            distance,key=min(matches)
            if distance>12:
                return None
            used.add(key)
            m,b=likely[axis][key]
            known[axis][pos]=(m*cross+b,cross) if axis=="x" else (cross,m*cross+b)
            output[axis][pos]=values
            lines[axis][pos]=(m,b)
        for key,line in likely[axis].items():
            if key not in used and all(abs(key-existing)>8 for existing in output[axis]):
                output[axis][key]=[]
                lines[axis][key]=line
    return output,lines,known


def trace_raster_line(dark,axis,seed,near,far,scale,*,expected_far=None,corridor=8.):
    """Fit a visibly continuous straight grid line seeded at a labelled edge."""
    import numpy as np
    img=dark if axis=="x" else dark.T
    pixels=(np.linspace(near,far,94)*scale).astype(int)[3:-3]
    if min(pixels)<0 or max(pixels)>=img.shape[0] or np.ptp(pixels)<45:
        return None
    frac=(pixels/scale-near)/(far-near)
    guided=expected_far is not None
    narrow=max(3,round(corridor*scale)) if guided else max(4,min(26,round(20*scale)))
    base_drift=(expected_far-seed)*scale if guided else 0.
    span=2*narrow if guided else max(5,int(abs(far-near)*scale*.16))
    choice=None
    for d0,steps in ((None,2),(0,1)):
        if d0 is None:
            start=np.arange(-narrow,narrow+1,2)
            drift=np.arange(-span,span+1,2)
        else:
            start=np.arange(choice[0]-2,choice[0]+3)
            drift=np.arange(choice[1]-3,choice[1]+4)
        ss,ds=np.meshgrid(start,drift,indexing="ij")
        ss,ds=ss.ravel(),ds.ravel()
        if guided:
            inside=(abs(ss)<=narrow)&(abs(ss+ds)<=narrow)
            ss,ds=ss[inside],ds[inside]
            if not len(ss):
                return None
        indexes=np.rint(seed*scale+ss[:,None]+(base_drift+ds[:,None])*frac[None,:]).astype(int)
        valid=(indexes>=1)&(indexes<img.shape[1]-1)
        t=np.clip(indexes,1,img.shape[1]-2)
        exact=img[pixels[None,:],t]
        dark_near=img[pixels[None,:],t-1] | img[pixels[None,:],t+1] | exact
        dark_near &= valid
        # Short streets, or strokes in only half the map, do not make grid lines.
        parts=np.column_stack([q.mean(axis=1) for q in np.array_split(dark_near,4,axis=1)])
        mean=parts.mean(axis=1)
        penalty=(np.abs(ss)+np.abs(ss+ds))*.003 if guided else .0015*np.abs(ss)
        best=int(np.argmax(mean+.10*(exact&valid).mean(axis=1)-penalty))
        choice=(int(ss[best]),int(ds[best]),float(mean[best]),float(parts[best].min()))
    dx,change,confidence,weakest=choice
    if confidence<.70 or weakest<.47:
        return None
    slope=(base_drift+change)/scale/(far-near)
    at_edge=seed+dx/scale
    return slope,at_edge-slope*near


def refine_paired_strokes(page,frame,geometry):
    """Trace only within a corridor around each paired label projection."""
    import numpy as np
    pix,scale=render_page(page,min(2.,2000/max(page.rect.width,page.rect.height)))
    rgb=rgb_from_pixmap(pix)
    ink=(rgb.max(axis=2)<198)&(np.ptp(rgb,axis=2)<39)
    del pix,rgb
    left,top,right,bottom=frame
    corrected={a:dict(lines) for a,lines in geometry.items()}
    confirmed={"x":set(),"y":set()}
    for axis,near,far in (("x",top,bottom),("y",left,right)):
        keys=sorted(geometry[axis])
        for i,key in enumerate(keys):
            m,k=geometry[axis][key]
            neighbors=keys[max(0,i-1):i]+keys[i+1:i+2]
            spacing=min((abs((m-geometry[axis][j][0])*edge+k-geometry[axis][j][1])
                         for j in neighbors for edge in (near,far)),default=100.)
            width=min(10.,spacing*.22)
            if width<2 or i>=32:
                continue
            actual=trace_raster_line(ink,axis,m*near+k,near,far,scale,
                                     expected_far=m*far+k,corridor=width)
            if actual is None:
                continue
            corrected[axis][key]=actual
            confirmed[axis].add(key)
        for edge in (near,far):
            offsets=[corrected[axis][key][0]*edge+corrected[axis][key][1] for key in keys]
            if any(b<=a for a,b in zip(offsets,offsets[1:])):
                corrected[axis]=dict(geometry[axis])
                confirmed[axis].clear()
                break
    return corrected,confirmed


def joined_vector_grid_lines(segments,frame):
    """Recover a straight stroke split into many genuinely collinear PDF paths."""
    from collections import defaultdict
    left,top,right,bottom=frame
    buckets={"x":defaultdict(list),"y":defaultdict(list)}
    limits={"x":(top,bottom,left,right),"y":(left,right,top,bottom)}
    for p,q in segments:
        dx,dy=q.x-p.x,q.y-p.y
        axis="x" if abs(dy)>abs(dx) else "y"
        cross0,cross1,along0,along1=(p.y,q.y,p.x,q.x) if axis=="x" else (p.x,q.x,p.y,q.y)
        start,end,lo,hi=limits[axis]
        extent=end-start
        delta=cross1-cross0
        if not 3<=abs(delta)<.67*extent:
            continue
        slope=(along1-along0)/delta
        if abs(slope)>.17:
            continue
        midpoint=along0+slope*((start+end)*.5-cross0)
        a=max(start,min(cross0,cross1))
        b=min(end,max(cross0,cross1))
        if b-a<3 or not lo<midpoint<hi:
            continue
        # Quantize each fragment at the frame midpoint so distant segments of
        # the same tilted stroke fall into the same group.
        buckets[axis][(round(slope/.008),round(midpoint/2))].append((a,b,slope,midpoint))
    result={"x":[],"y":[]}
    for axis,groups in buckets.items():
        start,end,_,_=limits[axis]
        extent=end-start
        for rows in groups.values():
            if len(rows)<4:
                continue
            rows.sort()
            first,stop=rows[0][:2]
            covered=stop-first
            largest_gap=0.
            for a,b,_,_ in rows[1:]:
                largest_gap=max(largest_gap,a-stop)
                covered+=max(0.,b-max(stop,a))
                stop=max(stop,b)
            if (first-start>.13*extent or end-stop>.13*extent or
                    largest_gap>.14*extent or covered<.62*extent):
                continue
            slope=sorted(row[2] for row in rows)[len(rows)//2]
            midpoint=sorted(row[3] for row in rows)[len(rows)//2]
            result[axis].append((slope,midpoint-slope*(start+end)*.5))
    return result


def traced_grid(page,frame,labels,segments,*,vector_only=False):
    """Recover intersections only if both labelled sets can be followed across the map."""
    import numpy as np
    l,t,r,b=frame
    if r-l<.5*page.rect.width or b-t<.5*page.rect.height:
        return None
    axes={"x":{},"y":{}}
    signed={"x":{},"y":{}}
    unsigned={"x":{},"y":{}}
    vector={"x":[],"y":[]}
    for p,q in segments:
        for axis,delta,long,extent in (("x",q.x-p.x,q.y-p.y,b-t),("y",q.y-p.y,q.x-p.x,r-l)):
            if abs(long)<.67*extent or abs(delta/long)>.17:
                continue
            m=delta/long
            k=p.x-m*p.y if axis=="x" else p.y-m*p.x
            vector[axis].append((m,k))
    if segments:
        for axis,joined in joined_vector_grid_lines(segments,frame).items():
            vector[axis].extend(joined)
    pix=None
    seen={"x":[],"y":[]}
    for spec,value,(x0,y0,x1,y1) in labels:
        axis=spec[-1]
        x,y=(x0+x1)/2,(y0+y1)/2
        low,high=(t,b) if axis=="x" else (l,r)
        across=y if axis=="x" else x
        along=x if axis=="x" else y
        near=min((low,high),key=lambda v:abs(v-across))
        far=high if near==low else low
        ref=t if axis=="x" else r
        # No number from the interior map is allowed to seed a line.
        if abs(near-across)>min(125,max(20,.09*(high-low))):
            continue
        lowalong,highalong=(l,r) if axis=="x" else (t,b)
        if not lowalong-2<=along<=highalong+2:
            continue
        if any(abs(along-p)<3 and abs(value-v)<1e-7 and spec==a for p,v,a in seen[axis]):
            continue
        if len(seen[axis])>=22:
            continue
        seen[axis].append((along,value,spec))
        limit=min(27,max(9,(x1-x0 if axis=="x" else y1-y0)*.66))
        best=min(vector[axis],key=lambda row:abs(row[0]*near+row[1]-along),default=None)
        if best is not None and abs(best[0]*near+best[1]-along)>limit:
            best=None
        if best is None:
            if vector_only:
                continue
            if pix is None:
                pix,scale=render_page(page,min(2,1600/max(page.rect.width,page.rect.height)))
                rgb=rgb_from_pixmap(pix)
                dark=(rgb.max(axis=2)<156) & (np.ptp(rgb,axis=2)<58)
                del rgb
            best=trace_raster_line(dark,axis,along,near,far,scale)
        if best is None:
            continue
        m,k=best
        position=round(m*ref+k,3)
        close=next((p for p in axes[axis] if abs(p-position)<max(2,page.rect.width*.001)),None)
        if close is not None:
            position=close
        else:
            axes[axis][position]=best
        group=signed if len(spec)==1 else unsigned
        vals=group[axis].setdefault(position,[])
        if all(abs(value-v)>1e-7 for v in vals):
            vals.append(value)
    trim=filter_alignment(signed,unsigned)
    for axis in axes:
        keep=set(signed[axis])|set(unsigned[axis])
        axes[axis]={p:line for p,line in axes[axis].items() if p in keep}
    if not all(axes.values()):
        return None
    # Lines must appear in the same order at both edges, without crossings
    # between members of a single family.
    for axis,rows in axes.items():
        opposite=b if axis=="x" else l
        other=[m*opposite+k for p,(m,k) in sorted(rows.items())]
        if not (np.diff(other)>0).all():
            return None
    return axes,signed,unsigned,trim


def visible_candidates(choices):
    # Never display the thousands of unconfirmed strokes a busy map can create.
    return {axis:{pos:v for pos,v in found.items() if v}
            for axis,found in choices.items()}


def consistent_geometry(signed,unsigned,width,height):
    trial={"x":{},"y":{}}
    for axis in trial:
        for pos,values in signed[axis].items():
            if len(values)==1:
                trial[axis][pos]=values[0]
        magnitudes=sorted((p,v[0]) for p,v in unsigned[axis].items() if len(v)==1)
        if magnitudes:
            # Confirm shape only; don't apply this sign to the user's readings.
            ascending=magnitudes[0][1]<magnitudes[-1][1]
            sign=1 if ascending==(axis=="x") else -1
            for pos,value in magnitudes:
                trial[axis].setdefault(pos,sign*value)
    try:
        validate_pairs(trial,width,height)
    except ValueError:
        return False
    return True


def sparse_traced_preview(geometry,signed,unsigned):
    """Accept coherent traced lines for preview below the export minimum."""
    if not (0<min(map(len,geometry.values()))<3):
        return False
    for axis,rows in geometry.items():
        evidence=[]
        for pos in sorted(rows):
            a,b=signed[axis].get(pos,[]),unsigned[axis].get(pos,[])
            if len(a)>1 or len(b)>1 or not (a or b):
                return False
            if a and b and abs(abs(a[0])-b[0])>1e-7:
                return False
            evidence.append((a[0] if a else b[0],bool(a)))
        def coherent(sign):
            values=[v if known else sign*v for v,known in evidence]
            expected=sorted(values,reverse=axis=="y")
            return values==expected and len(set(values))==len(values)
        if not any(coherent(sign) for sign in (1,-1)):
            return False
    return True


def infer_hemispheres(detected):
    """Infer a missing sign only on a consistent, north-up coordinate axis."""
    import numpy as np
    found={}
    for axis,extent in (("x",detected["width"]),("y",detected["height"])):
        source=detected.get("unsigned",{}).get(axis,{})
        unknown={p:opts[0] for p,opts in source.items() if len(opts)==1}
        known={p:opts[0] for p,opts in detected["pairs"][axis].items() if len(opts)==1}
        if len(unknown)<3 or any(len(opts)!=1 for opts in source.values()):
            continue
        accepted=[]
        for sign in (1,-1):
            if any(abs(known[p]-sign*v)>1e-7 for p,v in unknown.items() if p in known):
                continue
            trial={p:sign*v for p,v in unknown.items()}
            trial.update(known)
            px,val=np.asarray(sorted(trial.items())).T
            if np.ptp(px)<.22*extent:
                continue
            diffs=np.diff(val)
            if not (np.all(diffs>0) if axis=="x" else np.all(diffs<0)):
                continue
            m,c=np.polyfit(px,val,1)
            cap=min(3.5,.09*np.min(np.diff(px)))
            if abs(m)>0 and all(abs(np.polyval(np.polyfit(np.delete(px,j),np.delete(val,j),1),
                       px[j])-val[j])/abs(m)<=cap for j in range(len(px))):
                accepted.append(sign)
        if len(accepted)==1:
            found[axis]=accepted[0]
    return found


def side_key(axis,rect,frame):
    l,t,r,b=frame
    x0,y0,x1,y1=rect
    c=(y0+y1)/2 if axis=="x" else (x0+x1)/2
    edges=(t,b) if axis=="x" else (l,r)
    return int(abs(c-edges[1])<abs(c-edges[0]))


def coherent_axis(values,extent):
    import numpy as np
    sample=sorted((p,options[0]) for p,options in values.items() if len(options)==1)
    if len(sample)<3:
        return False
    px,v=np.asarray(sample).T
    if np.ptp(px)<.22*extent or not (np.all(np.diff(v)>0) or np.all(np.diff(v)<0)):
        return False
    m,c=np.polyfit(px,v,1)
    return bool(abs(m)>0 and
                max(abs(np.polyval(np.polyfit(np.delete(px,j),np.delete(v,j),1),px[j])-v[j])/abs(m)
                    for j in range(len(px)))<=min(3.5,.09*np.min(np.diff(px))))


def edge_families(lines,labels,frame,w,h):
    banks={}
    for axis,extent in (("x",w),("y",h)):
        for side in (0,1):
            row={"signed":{},"unsigned":{},"discarded":0}
            for flag,name in ((False,"signed"),(True,"unsigned")):
                pool=[(axis,v,box) for spec,v,box in labels if spec[-1]==axis and
                      (len(spec)>1)==flag and side_key(axis,box,frame)==side]
                matched=visible_candidates(collect_candidates(lines,pool,w,h,frame))[axis]
                clean,trim=reconcile_axis(matched)
                if coherent_axis(clean,extent):
                    row[name]={p:v for p,v in clean.items() if len(v)==1}
                    row["discarded"]+=trim
            banks[axis,side]=row
    return banks


def selected_banks(banks):
    select={}
    for axis,wanted in (("x",0),("y",1)):
        # A valid primary edge is preferred, even when the opposite one has more text.
        for side in (wanted,1-wanted):
            row=banks[axis,side]
            if len(set(row["signed"])|set(row["unsigned"]))>=3:
                select[axis]=(side,row)
                break
    return select


EDGE_LABEL_MODE="Сітка за підписами на протилежних краях"


def opposite_label_geometry(labels,frame,w,h):
    """Infer graticule strokes from matching edge labels, not from map pixels."""
    left,top,right,bottom=frame
    banks={(axis,side):{"signed":{},"unsigned":{}}
           for axis in ("x","y") for side in (0,1)}
    for axis,edges,extent,limits in (
            ("x",(top,bottom),w,(left,right)),("y",(left,right),h,(top,bottom))):
        low,high=limits
        span=edges[1]-edges[0]
        if span<30 or high-low<30:
            return None
        band=min(55.,max(10.,span*.06))
        inset=min(16.,.045*(high-low))
        same_value={}
        for spec,value,box in labels:
            if spec[-1]!=axis:
                continue
            x0,y0,x1,y1=box
            across=(y0+y1)/2 if axis=="x" else (x0+x1)/2
            along=(x0+x1)/2 if axis=="x" else (y0+y1)/2
            if not low+inset<=along<=high-inset:
                continue
            side=side_key(axis,box,frame)
            if abs(across-edges[side])>band:
                continue
            kind="unsigned" if len(spec)>1 else "signed"
            same_value.setdefault((side,kind,round(value,7)),[]).append(along)
        for (side,kind,value),positions in same_value.items():
            if max(positions)-min(positions)>3.:
                continue
            pos=round(sum(positions)/len(positions),3)
            banks[axis,side][kind].setdefault(pos,[]).append(value)
        for side in (0,1):
            for kind,rows in banks[axis,side].items():
                banks[axis,side][kind]={p:v for p,v in rows.items() if len(v)==1}
    return paired_geometry(banks,frame,w,h,require_slant=False)


def paired_geometry(banks,frame,w,h,*,require_slant=True):
    l,t,r,b=frame
    lines={"x":{},"y":{}}
    signed={"x":{},"y":{}}
    unsigned={"x":{},"y":{}}
    substantial=False
    for axis,near,far,reference in (("x",t,b,t),("y",l,r,r)):
        if far-near<30:
            return None
        for kind,output in (("signed",signed),("unsigned",unsigned)):
            first={round(v[0],7):p for p,v in banks[axis,0][kind].items()}
            last={round(v[0],7):p for p,v in banks[axis,1][kind].items()}
            shared=first.keys()&last.keys()
            if not require_slant and shared:
                if not (coherent_axis({first[v]:[v] for v in shared},w if axis=="x" else h)
                        and coherent_axis({last[v]:[v] for v in shared},w if axis=="x" else h)
                        and sorted(shared,key=first.get)==sorted(shared,key=last.get)):
                    continue
            for value in sorted(shared):
                p,q=first[value],last[value]
                slope=(q-p)/(far-near)
                if abs(slope)>.23:
                    continue
                k=p-slope*near
                position=round(slope*reference+k,3)
                if position in lines[axis]:
                    continue
                lines[axis][position]=(slope,k)
                output[axis][position]=[value]
                substantial|=abs(q-p)>5
    if (require_slant and not substantial) or min(map(len,lines.values()))<3:
        return None
    if not consistent_geometry(signed,unsigned,w,h):
        return None
    return lines,signed,unsigned


def distinct_anchor_offsets(banks):
    """Opposite edges can put the same coordinate at very different positions."""
    for axis in ("x","y"):
        for kind in ("signed","unsigned"):
            a={round(v[0],7):p for p,v in banks[axis,0][kind].items()}
            b={round(v[0],7):p for p,v in banks[axis,1][kind].items()}
            common=a.keys()&b.keys()
            if len(common)>=3 and sum(abs(a[v]-b[v])>7 for v in common)>=3:
                return True
    return False


def review_anchors(anchors,choices,unsigned,geometry,labels,frame):
    l,t,r,b=frame
    for axis in ("x","y"):
        edges=(t,b) if axis=="x" else (l,r)
        prefer=0 if axis=="x" else 1
        for pos in set(choices[axis])|set(unsigned[axis]):
            if pos in anchors[axis]:
                continue
            best=None
            slope,offset=geometry[axis][pos] if geometry else (0.,pos)
            for spec,v,box in labels:
                if spec[-1]!=axis:
                    continue
                options=(unsigned if len(spec)>1 else choices)[axis].get(pos,[])
                if not any(abs(v-o)<=1e-7 for o in options):
                    continue
                side=side_key(axis,box,frame)
                edge=edges[side]
                px=slope*edge+offset
                x0,y0,x1,y1=box
                observed=(x0+x1)/2 if axis=="x" else (y0+y1)/2
                distance=abs(px-observed)
                if distance>min(50,max(12,.7*((x1-x0) if axis=="x" else (y1-y0)))):
                    continue
                rank=(distance,side!=prefer)
                xy=(px,edge) if axis=="x" else (edge,px)
                if best is None or rank<best[0]:
                    best=(rank,xy)
            if best is not None:
                anchors[axis][pos]=best[1]
    return anchors


def grid_frame_exits(axis,line,frame):
    """Clip an infinite grid line to the frame; never project invalid exits to corners."""
    left,top,right,bottom=frame
    start,end,low,high=(top,bottom,left,right) if axis=="x" else (left,right,top,bottom)
    slope,offset=line
    if not (start<end and low<high and math.isfinite(slope) and math.isfinite(offset)):
        return ()
    if abs(slope)<1e-12:
        if not low<offset<high:
            return ()  # lines along the frame do not pass through the map
        first,last=start,end
    else:
        p,q=sorted(((low-offset)/slope,(high-offset)/slope))
        first,last=max(start,p),min(end,q)
    if last-first<=1e-7:
        return ()  # touching a corner alone is not an exit pair
    output=[]
    for cross in (first,last):
        # side is None on transverse edges: their printed text was not matched
        # as an axis-specific label and must never be shown as a detection.
        side=0 if abs(cross-start)<1e-7 else 1 if abs(cross-end)<1e-7 else None
        along=slope*cross+offset
        output.append((along,cross,side) if axis=="x" else (cross,along,side))
    return tuple(output)


def grid_edge_captions(choices,unsigned,geometry,frame,captions,metric=False):
    """Keep literal text only when it matches a detected line and its own edge."""
    left,top,right,bottom=frame
    output={}
    for axis,edges,span in (("x",(top,bottom),bottom-top),("y",(left,right),right-left)):
        family=geometry[axis] if geometry else {}
        for spec,value,box,text,projected in captions:
            if metric!=projected or spec[-1]!=axis:
                continue
            text=" ".join(text.split())[:96]
            if not text or not text.isprintable():
                continue
            x0,y0,x1,y1=box
            across,along=((y0+y1)/2,(x0+x1)/2) if axis=="x" else ((x0+x1)/2,(y0+y1)/2)
            side=side_key(axis,box,frame)
            edge=edges[side]
            if abs(across-edge)>min(55.,max(12.,.06*span)):
                continue
            width=x1-x0 if axis=="x" else y1-y0
            matches=[]
            for pos,values in choices[axis].items():
                if len(spec)>1:
                    expected=unsigned[axis].get(pos,[]) + [abs(v) for v in values]
                else:
                    expected=values
                if not any(abs(value-v)<=1e-6 for v in expected):
                    continue
                m,k=family.get(pos,(0.,pos))
                distance=abs(m*edge+k-along)
                if distance<=min(30.,max(10.,width*.8)):
                    matches.append((distance,pos))
            matches.sort()
            if not matches or (len(matches)>1 and matches[1][0]-matches[0][0]<3):
                continue
            distance,pos=matches[0]
            key=(axis,pos,side)
            rank=(distance,abs(across-edge))
            if key not in output or rank<output[key][0]:
                output[key]=(rank,text)
    return [(axis,pos,side,text) for (axis,pos,side),(_,text) in sorted(output.items())[:2048]]


def cross_grid(geometry,px,py):
    if not geometry:
        return px,py
    mx,bx=geometry["x"][px]
    my,by=geometry["y"][py]
    x=(bx+mx*by)/(1-mx*my)
    return x,by+my*x


def adjusted_grid(detected,pairs):
    """Move a graticule line through its corrected edge point, keeping slope."""
    source=detected.get("geometry")
    edits=detected.get("manual_anchors",{})
    moved={a:{p:edits[a,p] for p in pairs[a] if (a,p) in edits} for a in ("x","y")}
    if not any(moved.values()):
        return source,moved
    lines={a:{p:(source or {}).get(a,{}).get(p,(0.,p)) for p in pairs[a]}
           for a in ("x","y")}
    for a in ("x","y"):
        for p,(x,y) in moved[a].items():
            m,_=lines[a][p]
            lines[a][p]=(m,x-m*y if a=="x" else y-m*x)
    return lines,moved


def spaced(values,count):
    ordered=sorted(values)
    if len(ordered)<=count:
        return ordered
    return [ordered[round(i*(len(ordered)-1)/(count-1))] for i in range(count)]


def locate_crossings(page,geometry,choices,frame):
    """Measure locally visible crossings instead of treating all projections as observed."""
    import numpy as np
    xs,ys=[spaced(choices[a],11) for a in ("x","y")]
    if not xs or not ys:
        return {}
    pix,scale=render_page(page,min(2.,2400/max(page.rect.width,page.rect.height)))
    rgb=rgb_from_pixmap(pix)
    ink=(rgb.max(axis=2)<148)&(np.ptp(rgb,axis=2)<58)
    del rgb,pix
    h,w=ink.shape
    l,t,r,b=frame
    radius=18
    offset=np.arange(-12,13)
    oi,oj=np.meshgrid(offset,offset,indexing="ij")
    points={}
    steps=np.r_[np.arange(-radius,-3),np.arange(4,radius+1)]
    for px in xs:
        for py in ys:
            x,y=cross_grid(geometry,px,py)
            if not (l+.04*(r-l)<x<r-.04*(r-l) and t+.04*(b-t)<y<b-.04*(b-t)):
                continue
            cx,cy=round(x*scale),round(y*scale)
            if not (34<cx<w-34 and 34<cy<h-34):
                continue
            a=geometry["x"][px][0] if geometry else 0.
            d=geometry["y"][py][0] if geometry else 0.
            bx=(cx+oi.ravel())[:,None]
            by=(cy+oj.ravel())[:,None]
            vx=bx+np.rint(a*steps).astype(int)
            vy=by+steps
            hx=bx+steps
            hy=by+np.rint(d*steps).astype(int)
            vertical=ink[vy,vx]
            horizontal=ink[hy,hx]
            mid=len(steps)//2
            segments=np.column_stack((vertical[:,:mid].mean(axis=1),vertical[:,mid:].mean(axis=1),
                                       horizontal[:,:mid].mean(axis=1),horizontal[:,mid:].mean(axis=1)))
            exact=(ink[by[:,0],bx[:,0]])
            score=segments.mean(axis=1)-.005*(np.abs(oi.ravel())+np.abs(oj.ravel()))
            score[~exact]=-1
            best=int(np.argmax(score))
            if score[best]<.71 or min(segments[best])<.56:
                continue
            far=np.maximum(np.abs(oi.ravel()-oi.ravel()[best]),np.abs(oj.ravel()-oj.ravel()[best]))>4
            if np.any(far & (score>score[best]-.035) & (segments.min(axis=1)>=.56)):
                continue
            points[px,py]=(float(bx[best,0]/scale),float(by[best,0]/scale))
    return points


def interior_markers(detected):
    pairs=detected["pairs"]
    frame=detected.get("frame",(0.,0.,detected["width"],detected["height"]))
    l,t,r,b=frame
    geometry=detected.get("geometry")
    measured=detected.get("measured_points",{})
    manual=detected.get("manual_points",{})
    valid=[]
    for px in pairs["x"]:
        for py in pairs["y"]:
            calculated=cross_grid(geometry,px,py)
            x,y=measured.get((px,py),calculated)
            verified=(px,py) in measured
            sparse=min(len(pairs["x"]),len(pairs["y"]))<3
            margin=.015 if verified or (sparse and geometry) else .08
            if l+margin*(r-l)<x<r-margin*(r-l) and t+margin*(b-t)<y<b-margin*(b-t):
                valid.append((x,y,px,py,verified))
    shown=[]
    # Pick well-separated on-map points, preferring actually measured crossings.
    wx,hy=max(1,r-l),max(1,b-t)
    for fy in (.24,.5,.76):
        for fx in (.25,.5,.75):
            eligible=[p for p in valid if (p[2],p[3]) not in {(a["x_pos"],a["y_pos"]) for a in shown}]
            if not eligible:
                break
            x,y,px,py,verified=min(eligible,key=lambda a:
                    ((a[0]-l)/wx-fx)**2+((a[1]-t)/hy-fy)**2-(.014 if a[4] else 0))
            key=(px,py)
            x,y=manual.get(key,(x,y))
            shown.append({"x":x,"y":y,"x_pos":px,"y_pos":py,"measured":verified or key in manual,
                          "calculated":cross_grid(geometry,px,py),"adjusted":key in manual})
    return shown


def _basis(x,y,degree):
    import numpy as np
    simple=[np.ones_like(x),x,y]
    return np.column_stack(simple if degree==1 else simple+[x*x,x*y,y*y])


def _geo_error(predicted,target):
    import numpy as np
    lat,tlat=np.radians(predicted[:,1]),np.radians(target[:,1])
    dlat=lat-tlat
    dlon=np.radians(predicted[:,0]-target[:,0])
    q=np.sin(dlat/2)**2+np.cos(lat)*np.cos(tlat)*np.sin(dlon/2)**2
    return 2*6371008.8*np.arcsin(np.sqrt(np.clip(q,0,1)))


class ModelMismatch(ValueError):
    def __init__(self,message,worst_line=None,*,best_m=None,limit_m=None):
        super().__init__(message)
        self.worst_line=worst_line
        self.best_m=best_m
        self.limit_m=limit_m


def _evaluate_model(points,groups,width,height,degree,projection=None,*,native=False,holdout=True):
    import numpy as np
    px,py=points[:,:2].T
    lonlat=points[:,2:]
    project,unproject=projection or (lambda xy:xy,lambda xy:xy)
    targets=lonlat if native else project(lonlat)
    x,y=2*px/width-1,2*py/height-1
    X=_basis(x,y,degree)
    def fit(matrix,targets):
        if matrix.shape[0]<matrix.shape[1] or np.linalg.cond(matrix)>1e5:
            raise ValueError("Недостатньо рівномірно розподілених точок.")
        return np.linalg.lstsq(matrix,targets,rcond=None)[0]
    coeff=fit(X,targets)
    xg,yg=np.meshgrid(np.linspace(-1,1,9),np.linspace(-1,1,9))
    grid=np.column_stack((xg.ravel(),yg.ravel()))
    a,b=grid.T
    result=unproject(_basis(a,b,degree)@coeff)
    if not np.isfinite(result).all() or (abs(result[:,0])>180.1).any() or (abs(result[:,1])>90.1).any():
        raise ValueError("Модель виводить частину карти за межі допустимих координат.")
    if degree==2:
        dx=coeff[1]+2*a[:,None]*coeff[3]+b[:,None]*coeff[4]
        dy=coeff[2]+a[:,None]*coeff[4]+2*b[:,None]*coeff[5]
    else:
        dx=np.broadcast_to(coeff[1],(len(a),2))
        dy=np.broadcast_to(coeff[2],(len(a),2))
    det=dx[:,0]*dy[:,1]-dx[:,1]*dy[:,0]
    if np.any(det>=0) or np.max(np.abs(det))>6*np.min(np.abs(det)):
        raise ValueError("Модель створює перевертання або різкі деформації карти.")
    def residual(predicted,target):
        if native:
            return np.linalg.norm(predicted-target,axis=1)
        return _geo_error(unproject(predicted),target)

    residuals=[]
    worst=(0.,None)
    groups=np.asarray(groups)
    for axis in (range(2) if holdout else ()):
        for line in np.unique(groups[:,axis]):
            outside=groups[:,axis]==line
            local=fit(X[~outside],targets[~outside])
            errors=residual(X[outside]@local,lonlat[outside])
            residuals.extend(errors)
            maximum=float(np.max(errors))
            if maximum>worst[0]:
                worst=(maximum,("xy"[axis],float(line)))
    train=residual(X@coeff,lonlat)
    allerr=np.asarray(residuals) if holdout else train
    if not np.isfinite(allerr).all() or not np.isfinite(train).all():
        raise ValueError("Не вдалося обчислити скінченну нев’язку.")
    return {"degree":degree,"rmse_m":float(np.sqrt(np.mean(allerr**2))),
            "max_error_m":float(max(np.max(allerr),np.max(train))),"worst_line":worst[1]}


def _lambert_frame_fit(detected,pairs,initial,projection,threshold,*,manual_controls=(),active=None):
    """Fit partial grid observations together with full, reviewed control points."""
    import numpy as np
    project,unproject=projection
    width,height=detected["width"],detected["height"]
    anchors=detected.get("anchors",{})
    manual=detected.get("manual_anchors",{})
    paired=detected.get("paired_edge_offsets")
    drawn=detected.get("manual_line_samples",{})
    left,top,right,bottom=detected.get("frame",(0.,0.,width,height))
    rows=[]
    for axis,name in enumerate(("x","y")):
        edges=(top,bottom) if axis==0 else (left,right)
        for key,value in pairs[name].items():
            adjusted=manual.get((name,key))
            offsets=(paired or {}).get(name,{}).get(key)
            if adjusted is not None:
                locations=(adjusted,)
            elif (name,key) in drawn:
                locations=drawn[name,key]
            elif offsets is not None:
                locations=tuple((p,edge) if axis==0 else (edge,p)
                                for p,edge in zip(offsets,edges))
            else:
                where=anchors.get(name,{}).get(key)
                locations=() if where is None else (where,)
            rows.extend((*xy,axis,value,((name,key),)) for xy in locations)
    frame_ticks=sum(row[-1][0] not in drawn for row in rows)
    has_drawn=frame_ticks<len(rows)
    if min(len({r[-1][0] for r in rows if r[2]==a}) for a in (0,1))<(3 if paired or drawn else 4):
        return None

    manual_points=detected.get("manual_points",{})
    overrides=detected.get("grid_point_values",{})
    omitted=detected.get("excluded_crossings",set())
    measured=detected.get("measured_points",{})
    full_pairs=[]
    def add_point(x,y,lon,lat,memberships):
        full_pairs.append((len(rows),len(rows)+1))
        rows.extend(((x,y,0,lon,memberships),(x,y,1,lat,memberships)))

    def xy_key(a,b):
        return (round(a,7),round(b,7))

    manual_places={xy_key(x,y) for x,y,_,_ in manual_controls}
    manual_destinations={xy_key(lon,lat) for _,_,lon,lat in manual_controls}
    explicit_count=0
    # Automatic calculated crossings are never evidence. An explicitly edited
    # crossing is a reviewed constraint using its current position and values.
    keys=dict.fromkeys((*manual_points,*(measured if paired else ()),*overrides))
    for px,py in keys:
        key=(px,py)
        if key in omitted:
            continue
        changed=key in overrides or key in manual_points
        if not changed and (("x",px) in manual or ("y",py) in manual):
            continue
        edits=overrides.get(key,{})
        lon=edits.get(0,pairs["x"].get(px))
        lat=edits.get(1,pairs["y"].get(py))
        where=(active or {}).get(key,manual_points.get(key,measured.get(key)))
        if where is None or lon is None or lat is None:
            continue
        if xy_key(*where) in manual_places or xy_key(lon,lat) in manual_destinations:
            continue  # A directly placed point takes precedence over the same tie.
        add_point(*where,lon,lat,(("x",px),("y",py)))
        explicit_count+=int(changed)

    lon_groups={round(v,7):("x",key) for key,v in pairs["x"].items()}
    lat_groups={round(v,7):("y",key) for key,v in pairs["y"].items()}
    for i,(x,y,lon,lat) in enumerate(manual_controls):
        memberships=[("control",i)]
        for group in (lon_groups.get(round(lon,7)),lat_groups.get(round(lat,7))):
            if group is not None:
                memberships.append(group)
        add_point(x,y,lon,lat,tuple(memberships))

    data=np.asarray([r[:4] for r in rows])
    groups=[r[-1] for r in rows]
    x,y,axis,values=data.T
    if not np.isfinite(data).all() or np.ptp(x)<width*.4 or np.ptp(y)<height*.4:
        return None
    chosen=axis.astype(int)
    lat_guess=float(np.mean(list(pairs["y"].values())))
    weights=np.where(chosen==0,111195*np.cos(np.radians(lat_guess)),111195.)
    design=_basis(2*x/width-1,2*y/height-1,1)
    bootstrap=_basis(2*initial[:,0]/width-1,2*initial[:,1]/height-1,1)
    seed=np.linalg.lstsq(bootstrap,project(initial[:,2:]),rcond=None)[0].ravel()
    if not np.isfinite(seed).all():
        return None

    def fit(mask,start):
        geom=design[mask]
        j=chosen[mask]
        v=values[mask]
        w=weights[mask]
        def residual(c):
            pred=unproject(geom@c.reshape(3,2))
            return (pred[np.arange(len(j)),j]-v)*w
        c=start.copy()
        for _ in range(14):
            current=residual(c)
            J=np.column_stack([(residual(c+step)-current)/5. for step in np.eye(6)*5.])
            if np.linalg.cond(J)>100 or np.linalg.matrix_rank(J)<6:
                raise ValueError("Недостатньо незалежних рисок на різних краях.")
            delta=np.linalg.lstsq(J,-current,rcond=None)[0]
            if np.linalg.norm(delta)<.01:
                break
            for portion in (1.,.5,.25,.125):
                trial=c+delta*portion
                if np.linalg.norm(residual(trial))<np.linalg.norm(current):
                    c=trial
                    break
            else:
                break
        return c,residual(c)

    coeff,_=fit(np.ones(len(data),dtype=bool),seed)
    matrix=coeff.reshape(3,2)[1:]
    if np.linalg.det(matrix)>=0 or np.linalg.cond(matrix)>12:
        return None
    def check_distances(pred,mask):
        indices=np.flatnonzero(mask)
        local={i:j for j,i in enumerate(indices)}
        scalar=np.abs((pred[np.arange(len(indices)),chosen[indices]]-values[indices])*weights[indices])
        combined=[]
        suppressed=set()
        for lon_index,lat_index in full_pairs:
            if lon_index in local and lat_index in local:
                lon_slot,lat_slot=local[lon_index],local[lat_index]
                suppressed.update((lon_slot,lat_slot))
                combined.append(float(_geo_error(pred[lon_slot:lon_slot+1],
                    np.array([[values[lon_index],values[lat_index]]]))[0]))
        return np.asarray([v for i,v in enumerate(scalar) if i not in suppressed]+combined)

    checks=[]
    worst=(0.,None)
    for line in dict.fromkeys(group for memberships in groups for group in memberships):
        outside=np.asarray([line in memberships for memberships in groups])
        trial,_=fit(~outside,coeff)
        xy=unproject(design[outside]@trial.reshape(3,2))
        err=check_distances(xy,outside)
        checks.extend(err)
        peak=float(np.max(err))
        if peak>worst[0]:
            worst=(peak,line)
    all_rows=np.ones(len(data),dtype=bool)
    training=check_distances(unproject(design@coeff.reshape(3,2)),all_rows)
    if not np.isfinite(checks).all() or not np.isfinite(training).all():
        return None
    maximum=float(max(worst[0],np.max(training)))
    # Export points generated by the vetted affine model; they are not observations.
    px,py=np.meshgrid([0.,width/2,width],[0.,height/2,height])
    px,py=px.ravel(),py.ravel()
    sample=_basis(2*px/width-1,2*py/height-1,1)
    native=unproject(sample@coeff.reshape(3,2))
    return {"degree":1,"model":"Афінна у проєкції Ламберта","reference_source":"frame_ticks",
            "frame_ticks":frame_ticks,"uses_drawn_lines":has_drawn,"manual_crossings":explicit_count,
            "manual_controls":len(manual_controls),"high_residual":maximum>threshold,
            "rmse_m":float(np.sqrt(np.mean(np.square(checks)))),
            "max_error_m":maximum,"worst_line":worst[1],"points":list(zip(px,py,*native.T)),
            "threshold_m":threshold,"measured_count":len(rows)}


def manual_coordinates(controls,target):
    """Reproject stored GCPs without changing what was entered in the UI."""
    from osgeo import osr
    converted=[]
    transforms={}
    target.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    for x,y,e,n,crs in controls:
        if crs not in transforms:
            transforms[crs]=osr.CoordinateTransformation(spatial_reference(crs),target)
        try:
            e,n,*_=transforms[crs].TransformPoint(e,n)
        except RuntimeError as error:
            raise ValueError("Не вдалося перетворити координати ручної точки.") from error
        if not all(math.isfinite(v) for v in (x,y,e,n)):
            raise ValueError("Не вдалося перетворити координати ручної точки.")
        converted.append((x,y,e,n))
    return converted


def manual_review(detected,crs):
    import numpy as np
    width,height=detected["width"],detected["height"]
    controls=detected.get("control_points",())
    if len(controls)<3:
        raise InsufficientGrid("Додайте щонайменше три ручні точки, що не лежать на одній лінії.")
    srs=spatial_reference(crs)
    base=srs.CloneGeogCS() if srs.IsProjected() else srs
    points=manual_coordinates(controls,base)
    data=np.asarray(points,dtype=float)
    if np.any((data[:,0]<0)|(data[:,0]>width)|(data[:,1]<0)|(data[:,1]>height)
              |(abs(data[:,2])>180)|(abs(data[:,3])>90)):
        raise ValueError("Ручна точка за межами карти або допустимих координат.")
    if (len({tuple(v[:2]) for v in points})!=len(points) or
            len({tuple(v[2:]) for v in points})!=len(points)):
        raise ValueError("Ручні точки не можуть дублюватися.")
    if np.ptp(data[:,0])<.15*width or np.ptp(data[:,1])<.15*height:
        raise ValueError("Розташуйте ручні точки далі одна від одної.")
    groups=[(-1-i,-1-i) for i in range(len(points))]
    project=projection_functions(srs) if srs.IsProjected() else None
    report=_evaluate_model(data,groups,width,height,1,project,holdout=len(points)>=4)
    return {**report,"model":"Афінна за ручними точками","reference_source":"manual_controls",
            "points":points,"manual_controls":len(points),"has_holdout":len(points)>=4,
            "measured_count":len(points)}


def analyze_review(detected,pairs,crs=4326,*,allow_high_residual=False):
    import numpy as np
    controls=detected.get("control_points",())
    if detected.get("manual_only"):
        return manual_review(detected,crs)
    omitted=detected.get("excluded_crossings",set())
    overrides={k:v for k,v in detected.get("grid_point_values",{}).items() if k not in omitted}
    native=detected.get("coordinate_mode")=="metres"
    if (controls or overrides) and min(map(len,pairs.values()))<3:
        srs=metric_grid_reference(crs) if native and overrides else spatial_reference(crs)
        point_crs=crs if native or not srs.IsProjected() else srs.CloneGeogCS().ExportToWkt()
        edits=detected.get("manual_points",{})
        measured=detected.get("measured_points",{})
        geometry,_=adjusted_grid(detected,detected["pairs"])
        additional=[]
        for k,values in overrides.items():
            e,n=(values.get(i,pairs[a].get(k[i])) for i,a in enumerate(("x","y")))
            if e is not None and n is not None:
                point=edits.get(k,measured.get(k))
                if point is None:
                    point=cross_grid(geometry,*k)
                additional.append((*point,e,n,point_crs))
        return manual_review({**detected,"control_points":[*controls,*additional]},crs)
    width,height=detected["width"],detected["height"]
    geometry,moved=adjusted_grid(detected,pairs)
    has_edits=any(moved.values())
    native=detected.get("coordinate_mode")=="metres"
    srs=metric_grid_reference(crs) if native else spatial_reference(crs)
    mgrs=detected.get("mgrs_epsg")
    if mgrs is not None and not srs.IsSame(spatial_reference(mgrs)):
        raise ValueError("CRS не відповідає зоні MGRS на карті.")
    projection=projection_functions(srs) if srs.IsProjected() else None
    pairs,_,_=validate_pairs(pairs,width,height,check_linearity=not (has_edits or projection))
    if has_edits:
        _,top,right,_=detected.get("frame",(0.,0.,width,height))
        for a,edge in (("x",top),("y",right)):
            ordered=[m*edge+b for p in sorted(pairs[a]) for m,b in [geometry[a][p]]]
            if not np.isfinite(ordered).all() or (np.diff(ordered)<=0).any():
                raise ValueError("Зміщення порушило порядок ліній. Перевірте крайові мітки.")
    manual=detected.get("manual_points",{})
    measured=detected.get("measured_points",{})
    valid_measured={k:v for k,v in {**measured,**manual}.items()
                    if k not in omitted and k[0] in pairs["x"] and k[1] in pairs["y"]}
    if len(valid_measured)>=16 and min(len({p[a] for p in valid_measured}) for a in (0,1))>=4:
        active=valid_measured
    else:
        active={(px,py):cross_grid(geometry,px,py) for px in pairs["x"] for py in pairs["y"]}
        active.update(valid_measured)
    # Resample only the changed lines; manual interior points take precedence
    # over projected grid crossings. Untouched lines retain existing samples.
    if has_edits:
        active=dict(active)
        for px in pairs["x"]:
            for py in pairs["y"]:
                if px in moved["x"] or py in moved["y"]:
                    active[px,py]=manual.get((px,py),cross_grid(geometry,px,py))
    active={k:v for k,v in active.items() if k not in omitted}
    # A corrected point remains active even when dense measured sampling
    # would otherwise leave it out. Preserve the rest of its grid lines.
    for (px,py),values in overrides.items():
        if ((px in pairs["x"] or 0 in values) and (py in pairs["y"] or 1 in values)
                and (px,py) not in active):
            g=geometry if px in (geometry or {}).get("x",{}) and py in (geometry or {}).get("y",{}) else detected.get("geometry")
            active[px,py]=manual.get((px,py),measured.get((px,py),cross_grid(g,px,py)))
    groups=list(active)
    axes=tuple(len({p[a] for p in groups}) for a in (0,1))
    if min(axes)<3:
        raise InsufficientGrid("Потрібно щонайменше по 3 довготи й широти.")
    degrees=(1,2) if min(axes)>=4 else (1,)
    points=[(x,y,overrides.get((px,py),{}).get(0,pairs["x"].get(px)),
                   overrides.get((px,py),{}).get(1,pairs["y"].get(py)))
            for (px,py),(x,y) in active.items()]
    manual_rows=[]
    if controls:
        target=srs.CloneGeogCS() if projection and not native else srs
        manual_rows=manual_coordinates(controls,target)
        places={(x,y):i for i,(x,y,_,_) in enumerate(points)}
        destinations={(e,n):i for i,(_,_,e,n) in enumerate(points)}
        used=set()
        for i,(x,y,e,n) in enumerate(manual_rows):
            by_position=places.get((x,y))
            if by_position is not None and math.dist(points[by_position][2:],(e,n))>(.03 if native else 1e-7):
                raise ValueError("Ручна точка суперечить координатам перетину сітки.")
            match=destinations.get((e,n),by_position)
            if match is not None:
                if match in used:
                    raise ValueError("Ручні точки не можуть дублюватися.")
                used.add(match)
                points[match]=(x,y,e,n)
            else:
                destinations[e,n]=len(points)
                used.add(len(points))
                points.append((x,y,e,n))
                groups.append((-1-i,-1-i))
    arr=np.asarray(points,dtype=float)
    if not np.isfinite(arr).all() or ((arr[:,0]<0)|(arr[:,0]>width)|(arr[:,1]<0)|(arr[:,1]>height)).any():
        raise ValueError("Деякі контрольні точки опинилися за межами сторінки.")
    if np.ptp(arr[:,0])<width*.34 or np.ptp(arr[:,1])<height*.34:
        raise ValueError("Контрольні точки мають охоплювати більшу частину карти.")
    shortest=min(float(np.min(np.diff(sorted(v.values())))) for v in pairs.values())
    threshold=max(2 if native else 40,shortest*.028*(1 if native else 111195))
    evaluated={}
    for degree in degrees:
        try:
            evaluated[degree]=_evaluate_model(arr,groups,width,height,degree,projection,native=native)
        except (ValueError,np.linalg.LinAlgError):
            continue
    good={d:r for d,r in evaluated.items() if r["max_error_m"]<=threshold}
    prefer_frame=bool(detected.get("paired_edge_offsets") and
                      (controls or overrides or omitted or manual or has_edits))
    if (prefer_frame or not good) and not native and crs==LAMBERT_31 and projection:
        try:
            frame_fit=_lambert_frame_fit(detected,pairs,arr,projection,threshold,
                                         manual_controls=manual_rows,active=active)
        except (ValueError,np.linalg.LinAlgError):
            frame_fit=None
        if frame_fit is not None:
            if not frame_fit["high_residual"] or allow_high_residual:
                return frame_fit
            # A failed check against observed ticks and manual points must
            # not be hidden by a model fitted to calculated intersections.
            good={}
            evaluated={1:frame_fit}
    if not good:
        best=min(evaluated.values(),key=lambda r:r["max_error_m"],default=None)
        if best is None or not allow_high_residual:
            detail=(f" Найменша максимальна нев’язка: {best['max_error_m']:.0f} м (допуск: {threshold:.0f} м)."
                    if best is not None else "")
            raise ModelMismatch("Жодна модель не пройшла перевірку на відкладених лініях."+detail+
                                " Перевірте підписи й положення перетинів.",
                                best["worst_line"] if best is not None else None,
                                best_m=best["max_error_m"] if best is not None else None,
                                limit_m=threshold)
        chosen={**best,"high_residual":True}
    else:
        chosen=good.get(1)
        curved=good.get(2)
        if curved and (chosen is None or chosen["rmse_m"]-curved["rmse_m"]>max(15,.25*chosen["rmse_m"])):
            chosen=curved
    model="Афінна" if chosen["degree"]==1 else "Поліном 2-го порядку"
    if projection:
        model+=" у проєкції Ламберта" if crs==LAMBERT_31 else " у вибраній проєкції"
    if native:
        geographic=projection[1](arr[:,2:])
        # The full-resolution exporter accepts decimal degrees in the selected
        # CRS's base datum and projects them once when fitting the GeoTIFF.
        points=list(zip(arr[:,0],arr[:,1],*geographic.T))
    source="opposite_edge_labels" if detected.get("mode")==EDGE_LABEL_MODE else "grid_crossings"
    return {**chosen,"model":model,"reference_source":source,
            "points":points,"threshold_m":threshold,"measured_count":len(valid_measured),
            "manual_controls":len(controls)}


def reference_description(report):
    if report.get("reference_source")=="opposite_edge_labels":
        return "Розрахункові перетини за підписами протилежних країв"
    if report.get("reference_source")=="manual_controls":
        return "Ручні контрольні точки"
    if report.get("reference_source")=="frame_ticks":
        detail=("Спостереження на лініях сітки" if report.get("uses_drawn_lines")
                else "Координатні поділки на рамці карти")
        if report.get("manual_controls"):
            detail+=" і ручні контрольні точки"
        if report.get("manual_crossings"):
            detail+=" і контрольні перетини, скориговані вручну"
        return detail
    if report.get("manual_controls"):
        return "Перетини сітки й ручні контрольні точки"
    return "Перетини ліній координатної сітки"


def error_description(value):
    return "менше 0,01 м" if value<.01 else "≈ "+f"{value:.2f}".replace(".",",")+" м"


def _map_inscription_windows(w,h,frame,*,rotated=False):
    """Prioritize narrow, readable strips along the actual map frame."""
    if frame is None or len(frame)!=4:
        left,top,right,bottom=0,0,w,h
    else:
        left,top,right,bottom=frame
        if not (0<=left<right<=w and 0<=top<bottom<=h):
            left,top,right,bottom=0,0,w,h
    band_x=min(w*.16,max(w*.06,32))
    band_y=min(h*.16,max(h*.06,32))
    def job(a,b,c,d,turn=0):
        return (max(0,a),max(0,b),min(w,c),min(h,d)),turn
    chunks=((0,.58),(.42,1))
    inset_boxes=((.64,0,1,.34),(0,.62,.43,1),(.57,.62,1,1),(0,0,.42,.34),
                 (.29,.64,.73,1),(.29,0,.73,.32),(0,.30,.33,.73),(.67,.29,1,.73))
    if rotated:
        # Cover every orientation near corners early, then use the strips.
        for a,b,c,d in inset_boxes[:4]:
            for turn in (2,1,-1):
                yield job(a*w,b*h,c*w,d*h,turn)
        for u,v in chunks:
            for y in (bottom,top):
                for turn in (2,1,-1):
                    yield job(u*w,y-band_y,v*w,y+band_y,turn)
            yield job(left-band_x,u*h,left+band_x,v*h,2)
            yield job(right-band_x,u*h,right+band_x,v*h,2)
        for a,b,c,d in inset_boxes[4:]:
            for turn in (2,1,-1):
                yield job(a*w,b*h,c*w,d*h,turn)
        return
    # The overlapping pieces include both the frame and a little either side.
    for u,v in chunks:
        for y in (bottom,top):
            yield job(u*w,y-band_y,v*w,y+band_y)
    for direction in (1,-1):
        for u,v in chunks:
            yield job(left-band_x,u*h,left+band_x,v*h,direction)
            yield job(right-band_x,u*h,right+band_x,v*h,-direction)
    if left>band_x or w-right>band_x:
        for direction in (1,-1):
            for u,v in chunks:
                if left>band_x:
                    yield job(0,u*h,band_x,v*h,direction)
                if w-right>band_x:
                    yield job(w-band_x,u*h,w,v*h,-direction)
    # Check ordinary legend boxes and insets too, under the same OCR deadline.
    if max(w,h)<1100:
        yield job(0,0,w,h)
    for a,b,c,d in inset_boxes:
        yield job(a*w,b*h,c*w,d*h)


def detect_legend_reference(page,frame=None):
    import numpy as np
    from . import pdf_backend as fitz
    from .ocr_parallel import run_ocr_windows
    layer=page.get_text("text",sort=False)
    initial=legend_reference(layer)
    if (initial[0] is not None and initial[1]=="визначено") or (
            initial[1]=="потрібно підтвердити" and printed_crs_codes(layer)):
        return (*initial,"текст PDF")
    exe=ocr_runtime()
    if not exe:
        return (*initial,"текст PDF")
    try:
        langs=available_ocr_languages(exe)
    except (OSError,subprocess.TimeoutExpired):
        return (*initial,"текст PDF")
    chosen=map_ocr_languages(langs)
    if not chosen:
        return (*initial,"текст PDF")
    w,h=page.rect.width,page.rect.height
    def render(job,filename):
        bounds,turn=job
        rect=fitz.Rect(*bounds)
        scale=bounded_scale(rect.width,rect.height,4.4,max_pixels=2_200_000,max_side=2850)
        pix=page.get_pixmap(matrix=fitz.Matrix(scale,scale),clip=rect,
                            colorspace=fitz.csGRAY,alpha=False)
        if turn:
            gray=np.frombuffer(pix.samples,dtype=np.uint8).reshape(pix.height,pix.stride)[:,:pix.width]
            gray=np.ascontiguousarray(np.rot90(gray,turn))
            pix=fitz.Pixmap(fitz.csGRAY,gray.shape[1],gray.shape[0],gray.tobytes(),False)
        pix.save(filename)
        return job
    found={}
    ocr_datums=set()
    uncertain=False
    printed_conflict=False
    try:
        def command(filename):
            return ocr_command(exe,"+".join(chosen),image=filename)
        # Restart with a fresh iterator when testing rotated legend tiles.
        for rotated in (False,True):
            patches=_map_inscription_windows(w,h,frame,rotated=rotated)
            for _,result in run_ocr_windows(patches,render,command,time.monotonic()+12,[],
                                            image_stdin=not isinstance(exe,tuple),cwd=OCR_MODELS):
                if result.returncode:
                    continue
                recognized=result.stdout.decode("utf-8",errors="replace")
                candidate,status=legend_reference(recognized)
                source="OCR"
                # On mixed PDFs the datum can be searchable text while the
                # projection parameters exist only in the raster legend.
                if status=="потрібно підтвердити" and initial[1]=="визначено лише систему підписів":
                    mixed,mixed_status=legend_reference(recognized,fallback_datum=initial[0])
                    if mixed_status=="визначено" and spatial_reference(mixed).IsProjected():
                        candidate,status,source=mixed,mixed_status,"текст PDF + OCR"
                elif status=="визначено лише систему підписів":
                    ocr_datums.add(candidate)
                    if initial[1]=="потрібно підтвердити":
                        mixed,mixed_status=legend_reference(layer,fallback_datum=candidate)
                        if mixed_status=="визначено" and spatial_reference(mixed).IsProjected():
                            candidate,status,source=mixed,mixed_status,"текст PDF + OCR"
                if candidate is not None and status=="визначено":
                    ref=spatial_reference(candidate)
                    equivalent=next((old for old in found if ref.IsSame(spatial_reference(old))),None)
                    if equivalent is None:
                        found[candidate]=source
                    elif source=="OCR":
                        found[equivalent]=source
                elif status=="потрібно підтвердити":
                    uncertain=True
                    if printed_crs_codes(recognized):
                        printed_conflict=True
            if found or printed_conflict:
                break
    except (RuntimeError,OSError,ValueError):
        return (*initial,"текст PDF")
    if len(found)==1 and not printed_conflict:
        value=next(iter(found))
        srs=spatial_reference(value)
        base=srs.CloneGeogCS() if srs.IsProjected() else srs
        if any(not base.IsSameGeogCS(spatial_reference(d)) for d in ocr_datums):
            return None,"потрібно підтвердити","OCR"
        if initial[0] is not None and initial[1]=="визначено лише систему підписів":
            if not base.IsSameGeogCS(spatial_reference(initial[0])):
                return None,"потрібно підтвердити","OCR"
        return value,"визначено",found[value]
    if len(found)>1 or uncertain or len(ocr_datums)>1:
        return None,"потрібно підтвердити","OCR"
    if len(ocr_datums)==1 and initial[1]=="не визначено":
        return next(iter(ocr_datums)),"визначено лише систему підписів","OCR"
    return (*initial,"текст PDF")


def read_interior_ocr(page,frame,pool,deadline,issues,*,alternative,metric_labels,mgrs_labels,context_labels):
    engine=ocr_runtime()
    if not engine:
        return []
    languages=map_ocr_languages(available_ocr_languages(engine))
    if not languages or not any(pool.values()):
        return []
    size=max(page.rect.width,page.rect.height)
    requested=min(4.6,max(2.,3500/size))
    tiles=tuple(interior_tiles(frame,requested))
    labels=[]
    turns=(0,1,-1,2)
    for index,turn in enumerate(turns):
        left=deadline-time.monotonic()
        if left<1:
            break
        share=left if index==len(turns)-1 else min(left,max(2.5,left*(.40 if index==0 else .33)))
        records=list(ocr_words(page,frame,exe=engine,requested=requested,
                     deadline=time.monotonic()+share,issues=issues,languages=languages,
                     tiles=tiles,interior_turn=turn,grid_ink=pool))
        labels.extend(label_boxes(records,interior=True))
        metric_labels.extend(label_boxes(records,interior=True,projected=True))
        mgrs_labels.extend(label_boxes(records,special="mgrs"))
        context_labels.update(value for _,value,_ in label_boxes(records,special="context"))
        if not alternative and index==0:
            observations=interior_observations(labels,pool,frame)
            metric_observations=interior_observations(metric_labels,pool,frame,projected=True)
            if any(all(len(rows[a])>=3 for a in ("x","y")) for rows in (observations,metric_observations)):
                break
    return labels


def mgrs_matches(labels,pool,frame):
    """Associate whole references only with a single nearby grid crossing."""
    by_crs={}
    left,top,right,bottom=frame
    for _,(epsg,east,north,precision),(x0,y0,x1,y1) in labels:
        cx,cy=(x0+x1)/2,(y0+y1)/2
        if not (left<=cx<=right and top<=cy<=bottom):
            continue
        candidates=[]
        for axis,lo,hi in (("x",x0,x1),("y",y0,y1)):
            center=(lo+hi)/2
            near=sorted((max(0,lo-p,p-hi)+.18*abs(center-p),p) for p in pool[axis]
                        if max(0,lo-p,p-hi)<=11)
            if not near or (len(near)>1 and near[1][0]-near[0][0]<3):
                break
            candidates.append(near[0][1])
        if len(candidates)!=2:
            continue
        x,y=candidates
        bucket=by_crs.setdefault(epsg,({"x":{},"y":{}},{ "x":{},"y":{}}))
        for axis,pos,value,anchor in (("x",x,east,(x,y)),("y",y,north,(x,y))):
            options=bucket[0][axis].setdefault(pos,[])
            if value not in options:
                options.append(value)
            bucket[1][axis].setdefault(pos,anchor)
    return by_crs


def projected_axis_ready(rows,extent,axis):
    if any(len(v)!=1 for v in rows.values()) or not coherent_axis(rows,extent):
        return False
    values=[v[0] for _,v in sorted(rows.items())]
    return values==sorted(values,reverse=axis=="y")


def add_short_ticks(edge,labels,lines,frame,w,h,*,square=None):
    if not labels:
        return 0
    # Collect the positions using normal frame geometry, retaining each
    # reading's precision and explicit kilometre suffix.
    keyed=collect_candidates(lines,[(axis,index,box) for index,(axis,_,box) in enumerate(labels)],w,h,frame)
    added=0
    for axis in ("x","y"):
        fixed={p:v[0] for p,v in edge[axis].items()
               if len(v)==1 and (square is None or abs(v[0])>=100000)}
        model=None
        if len(fixed)>=2:
            import numpy as np
            x,y=np.asarray(sorted(fixed.items())).T
            slope,offset=np.polyfit(x,y,1)
            tolerance=min(3.5,.09*min(np.diff(x)))*abs(slope)
            if abs(slope)>0 and np.max(abs(x*slope+offset-y))<=tolerance:
                model=(slope,offset,max(.05,tolerance),x[0]-np.max(np.diff(x)),x[-1]+np.max(np.diff(x)))
        rows=dict(edge[axis])
        for pos,indices in keyed[axis].items():
            if pos in fixed or not indices:
                continue
            candidates=set()
            for index in indices:
                _,tick,_=labels[index]
                if square is not None:
                    value=mgrs_tick(square,tick,axis)
                    if model is not None and value is not None and abs(value-(model[0]*pos+model[1]))>model[2]:
                        value=None
                elif model is not None and model[3]<=pos<=model[4]:
                    value=complete_suffix(tick,model[0]*pos+model[1],model[2])
                else:
                    value=None
                if value is not None:
                    candidates.add(value)
            if len(candidates)==1:
                rows[pos]=[next(iter(candidates))]
        if projected_axis_ready(rows,w if axis=="x" else h,axis):
            added+=sum(rows[p]!=edge[axis].get(p) for p in rows)
            edge[axis]=rows
    return added


def projected_readings(metric_edge,metric_inner,lines,pool,frame,w,h,*,short=(),mgrs=(),contexts=()):
    edge=visible_candidates(collect_candidates(lines,[row for row in metric_edge if row[0] in ("x","y")],w,h,frame))
    anchors={"x":{},"y":{}}
    add_interior_observations(edge,{"x":{},"y":{}},anchors,
            interior_observations(metric_inner,pool,frame,projected=True),w,h,rescue=True)
    if len(contexts)==1:
        try:
            square=mgrs_square(next(iter(contexts)))
        except (ValueError,RuntimeError):
            square=None
    else:
        square=None
    if square is not None:
        # A square must actually explain shortened ticks. Do not let a
        # reference printed as a legend example relabel a full metric grid.
        contextual={axis:dict(rows) for axis,rows in edge.items()}
        count=add_short_ticks(contextual,short,lines,frame,w,h,square=square)
        if count and all(projected_axis_ready(contextual[a],extent,a)
                         for a,extent in (("x",w),("y",h))):
            return contextual,anchors,square[0],count
    mgrs_grids=mgrs_matches(mgrs,pool,frame)
    if len(mgrs_grids)==1:
        epsg,(rows,marks)=next(iter(mgrs_grids.items()))
        if (square is None or epsg==square[0]) and all(
                projected_axis_ready(rows[a],extent,a) for a,extent in (("x",w),("y",h))):
            return rows,marks,epsg,0
    count=add_short_ticks(edge,short,lines,frame,w,h)
    if all(projected_axis_ready(edge[a],extent,a) for a,extent in (("x",w),("y",h))):
        return edge,anchors,None,count
    return None


VECTOR_STAGE="Аналіз векторної сітки…"
RASTER_STAGE="Пошук сітки на зображенні…"


def detect_grid(pdf,*,read_legend=True,progress=None,raster_only=False,alternative=False,mgrs_context=None,
                allow_ocr=True):
    from . import pdf_backend as fitz
    stage=progress or (lambda _:None)
    stage("Відкриття сторінки PDF…")
    with fitz.open(str(pdf)) as doc:
        if not len(doc):
            raise ValueError("PDF не має сторінок.")
        page=doc[0]
        w,h=page.rect.width,page.rect.height
        if raster_only or (alternative and not mgrs_context):
            segments=[]
            lines=[[],[]]
        else:
            stage(VECTOR_STAGE)
            segments=list(vector_segments(page))
            lines=vector_lines(page,segments)
        vector=min(map(len,lines))>=3
        thumbnail=None
        if not vector:
            stage(RASTER_STAGE)
            pix,scale=render_page(page,min(2.,4300/max(w,h)))
            thumbnail=rgb_from_pixmap(pix)
            pixels=raster_lines(thumbnail,scale,scale)
            lines=[collapse(a+b,1.15) for a,b in zip(lines,pixels)]
        stage("Пошук поділок на рамці…")
        frame=map_frame(lines,w,h)
        ticks=vector_ticks(segments,frame)
        if min(len(a)+len(b) for a,b in zip(lines,ticks))<6 or not vector:
            if thumbnail is None:
                pix,scale=render_page(page,min(2.,4300/max(w,h)))
                thumbnail=rgb_from_pixmap(pix)
            tiny=raster_ticks(thumbnail,scale,frame)
            ticks=[collapse(a+b,1.2) for a,b in zip(ticks,tiny)]
        if thumbnail is not None:
            del thumbnail,pix
        candidates=[]
        for axis,size in enumerate((w,h)):
            trim=max(1.2,size*.001)
            base=sorted(v for v in lines[axis] if trim < v < size-trim)
            for v in sorted(ticks[axis]):
                if not trim<v<size-trim:
                    continue
                i=bisect_left(base,v)
                if (i==0 or v-base[i-1]>1.6) and (i==len(base) or base[i]-v>1.6):
                    base.insert(i,v)
            candidates.append(base)
        stage("Пошук підписів координат…")
        records=[] if alternative and not mgrs_context else list(word_records(page,frame))
        captions=[]
        all_labels=list(label_boxes(records,captions=captions))
        inner_labels=list(label_boxes(records,interior=True))
        metric_edge=list(label_boxes(records,projected=True,captions=captions))
        metric_inner=[] if alternative and not mgrs_context else list(label_boxes(word_records(page),interior=True,projected=True))
        metric_edge.extend(metric_inner)
        short=list(label_boxes(records,special="short"))
        page_text=page.get_text("text")
        context_labels=map_mgrs_context(page_text)
        if mgrs_context:
            mgrs_square(mgrs_context)
            context_labels.add("".join(mgrs_context.upper().split()).lstrip("0"))
        mgrs_labels=list(label_boxes(records,special="mgrs"))
        long_lines=interior_line_pool(lines,frame)
        ocr_started=None
        choices=collect_candidates(candidates,[(a,v,r) for a,v,r in all_labels if len(a)==1],w,h,frame)
        unsigned={"x":{},"y":{}}
        mode=("Альтернативне OCR" if alternative else
              "текст і лінії PDF" if vector else "растрові лінії й текст PDF")
        warning=""
        issues=[]
        unsigned_candidates=collect_candidates(candidates,
                    [(a[-1],v,r) for a,v,r in all_labels if len(a)>1],w,h,frame)
        provisional_signed=visible_candidates(choices)
        provisional_unsigned=visible_candidates(unsigned_candidates)
        if inner_labels:
            add_interior_observations(provisional_signed,provisional_unsigned,{"x":{},"y":{}},
                    interior_observations(inner_labels,long_lines,frame),w,h)
        readable=min(len({p for bank in (provisional_signed,provisional_unsigned)
                          for p,values in bank[axis].items() if len(values)==1})
                     for axis in ("x","y"))
        def metric_readings():
            return projected_readings(metric_edge,metric_inner,candidates,long_lines,frame,w,h,
                                      short=short,mgrs=mgrs_labels,contexts=context_labels)
        metric=metric_readings() if readable<3 or mgrs_context else None
        pretrace=(traced_grid(page,frame,all_labels,segments,vector_only=True)
                  if segments and all_labels and readable<3 and not mgrs_context else None)
        # Readable embedded text on both traced families needs no second OCR
        # pass merely because the ordinary axis-aligned detector missed them.
        traced_text=bool(pretrace and (consistent_geometry(pretrace[1],pretrace[2],w,h)
                                       or sparse_traced_preview(*pretrace[:3])))
        text_pairs=(opposite_label_geometry(all_labels,frame,w,h)
                    if readable<3 and not traced_text and not mgrs_context and metric is None else None)
        if allow_ocr and ((alternative and not mgrs_context) or (
                (readable<3 or mgrs_context) and metric is None and not traced_text and not text_pairs)):
            try:
                stage("OCR підписів на краях…")
                overview=min(4.,2600/max(w,h))
                second=min(4.,max(overview*1.9,1.8))
                ocr_started=time.monotonic()
                # Reserve time for interior tiles even if edge OCR is slow.
                deadline=ocr_started+(36 if alternative else 42)
                upright=(0,0,0,0)
                facing=(0,-1,0,1)
                opposite=(0,1,0,-1)
                inverted=(2,2,2,2)
                vertical_captions=((1,None,-1,None),(-1,None,1,None))
                standard=((overview,True,upright),(overview,True,facing),
                          (second,False,facing),(second,False,opposite),(second,False,upright),
                          (second,False,inverted),*((second,False,t) for t in vertical_captions))
                # The deeper pass tries horizontal and vertical text in both
                # directions, even if the first orientation saw three labels.
                detailed=min(5.,max(second*1.25,2.5))
                alternate=tuple((detailed,False,t) for t in
                                (facing,opposite,upright,inverted,*vertical_captions))
                engine=ocr_runtime()
                if not engine:
                    raise ValueError("OCR недоступне. Перевірте tesserocr у QPIP або наявність Tesseract.")
                languages=map_ocr_languages(available_ocr_languages(engine))
                for requested,outside,turns in alternate if alternative else standard:
                    optical_records=list(ocr_words(page,frame,exe=engine,requested=requested,
                        outside=outside,deadline=deadline,issues=issues,turns=turns,languages=languages))
                    labels=list(label_boxes(optical_records,captions=captions))
                    all_labels.extend(labels)
                    metric_edge.extend(label_boxes(optical_records,projected=True,captions=captions))
                    metric_inner.extend(label_boxes(optical_records,interior=True,projected=True))
                    short.extend(label_boxes(optical_records,special="short"))
                    mgrs_labels.extend(label_boxes(optical_records,special="mgrs"))
                    context_labels.update(value for _,value,_ in label_boxes(optical_records,special="context"))
                    optical=collect_candidates(candidates,[(a,v,r) for a,v,r in labels if len(a)==1],w,h,frame)
                    optical=resolve_ocr_overlap(optical)
                    for axis in choices:
                        for pos,values in optical[axis].items():
                            if not choices[axis][pos]:
                                choices[axis][pos]=values
                    available=collect_candidates(candidates,[(a[-1],v,r) for a,v,r in all_labels if len(a)>1],w,h,frame)
                    if not alternative and min(sum(len(choices[axis][p])==1 or len(available[axis][p])==1
                                                   for p in choices[axis]) for axis in choices)>=3:
                        break
                    if (not alternative or mgrs_context) and metric_readings():
                        break
                    if deadline-time.monotonic()<2:
                        break
                if not alternative:
                    mode="OCR підписів"
                unsigned=visible_candidates(collect_candidates(candidates,
                    [(a[-1],v,r) for a,v,r in all_labels if len(a)>1],w,h,frame))
                if issues:
                    warning="OCR може бути неповним: "+"; ".join(dict.fromkeys(issues))+"."
            except (ValueError,RuntimeError,OSError,subprocess.TimeoutExpired) as error:
                warning=f"OCR не завершився: {error}"
        unsigned=visible_candidates(collect_candidates(candidates,
                    [(a[-1],v,r) for a,v,r in all_labels if len(a)>1],w,h,frame))
        choices=visible_candidates(choices)
        duplicates=any(duplicated_labels(v) for v in (*choices.values(),*unsigned.values()))
        mixed_count=sum(len(v) for v in (*choices.values(),*unsigned.values()))
        geometry=None
        paired_edge_offsets=None
        def paired_offsets(lines):
            l,t,r,b=frame
            return {axis:{key:(m*near+k,m*far+k) for key,(m,k) in lines[axis].items()}
                    for axis,near,far in (("x",t,b),("y",l,r))}
        filtered=filter_alignment(choices,unsigned)
        anchors={"x":{},"y":{}}
        if (duplicates or min(len(set(choices[a])|set(unsigned[a])) for a in choices)<3) and all_labels:
            banks=edge_families(candidates,all_labels,frame,w,h)
            separated=selected_banks(banks)
            differing=distinct_anchor_offsets(banks)
            paired=paired_geometry(banks,frame,w,h)
            traced=(None if paired else pretrace if pretrace and traced_text
                    else traced_grid(page,frame,all_labels,segments))
            if paired:
                geometry,choices,unsigned=paired
                paired_edge_offsets=paired_offsets(geometry)
                geometry,_=refine_paired_strokes(page,frame,geometry)
                mode+="; зіставлено протилежні краї"
            elif traced and (consistent_geometry(traced[1],traced[2],w,h) or
                             (not differing and sparse_traced_preview(*traced[:3]))):
                geometry,choices,unsigned,removed=traced
                filtered=max(filtered,removed)
                mode+="; перетини простежених ліній"
                if sparse_traced_preview(*traced[:3]):
                    warning=("Часткова сітка: точки показано для перевірки. "
                             "Для експорту доповніть сітку або використайте ручні точки. "+warning).strip()
            elif differing:
                # A top/right pair alone is not a reliable calibration for a skewed map.
                choices={"x":{},"y":{}}
                unsigned={"x":{},"y":{}}
                warning=("Підписи на протилежних краях не узгоджуються. "+warning).strip()
            elif separated:
                l,t,r,b=frame
                for axis,(side,data) in separated.items():
                    choices[axis],unsigned[axis]=data["signed"],data["unsigned"]
                    for position in set(choices[axis])|set(unsigned[axis]):
                        anchors[axis][position]=((position,(t,b)[side]) if axis=="x" else ((l,r)[side],position))
                mode+="; підписи за окремими краями"
            filtered=max(filtered,mixed_count-sum(len(v) for v in (*choices.values(),*unsigned.values()))) if any(choices.values()) or any(unsigned.values()) else filtered
        if geometry is None:
            count=add_interior_observations(choices,unsigned,anchors,
                    interior_observations(inner_labels,long_lines,frame),w,h)
            missing={axis:tuple(p for p in long_lines[axis]
                               if p not in choices[axis] and p not in unsigned[axis])
                     for axis in ("x","y")}
            if mgrs_context and metric is None:
                metric=metric_readings()
            if allow_ocr and any(missing.values()) and ((alternative and not mgrs_context) or metric is None):
                stage("OCR підписів усередині карти…")
                try:
                    inner_issues=[]
                    deadline=(ocr_started+70 if ocr_started is not None else time.monotonic()+28)
                    optical=read_interior_ocr(page,frame,long_lines,deadline,inner_issues,
                                              alternative=alternative,metric_labels=metric_inner,
                                              mgrs_labels=mgrs_labels,context_labels=context_labels)
                    inner_labels.extend(optical)
                    count+=add_interior_observations(choices,unsigned,anchors,
                            interior_observations(inner_labels,long_lines,frame),w,h)
                    if inner_issues and not any(choices.values()) and not any(unsigned.values()):
                        warning=("OCR може бути неповним: "+"; ".join(inner_issues)+". "+warning).strip()
                except (ValueError,RuntimeError,OSError,subprocess.TimeoutExpired) as error:
                    warning=(f"OCR не завершився: {error}. "+warning).strip()
            if count:
                warning=(f"Підписи всередині карти: {count}. "+warning).strip()
        coordinate_mode="degrees"
        mgrs_epsg=None
        if mgrs_context or min(len(set(choices[a])|set(unsigned[a])) for a in choices)<3:
            metric=metric_readings()
            if mgrs_context and (metric is None or metric[2]!=mgrs_square(mgrs_context)[0]
                                 or len(context_labels)>1):
                raise ValueError("Не знайдено узгодженої сітки для вказаного квадрата MGRS.")
            if metric is not None:
                choices,anchors,mgrs_epsg,short_count=metric
                unsigned={"x":{},"y":{}}
                geometry=None
                coordinate_mode="metres"
                mode="Сітка MGRS" if mgrs_epsg is not None else "Координатна сітка в метрах"
                warning=(f"Відновлено скорочених підписів: {short_count}." if short_count else "")
                filtered=0
        if filtered:
            warning=(f"Відхилено підписів або дублікатів OCR: {filtered}. "+warning).strip()
        for axis,labels in unsigned.items():
            choices[axis].update({p:[] for p in labels if p not in choices[axis]})
        likely_only=False
        paired_strokes=None
        if (geometry is None and coordinate_mode=="degrees" and not mgrs_context
                and min(map(len,choices.values()))<3):
            inferred=text_pairs or opposite_label_geometry(all_labels,frame,w,h)
            if inferred:
                geometry,choices,unsigned=inferred
                paired_edge_offsets=paired_offsets(geometry)
                for axis,positions in unsigned.items():
                    for pos in positions:
                        choices[axis].setdefault(pos,[])
                anchors={"x":{},"y":{}}
                mode=EDGE_LABEL_MODE
                likely_only=True
                stage("Зіставлення перетинів сітки…")
                geometry,paired_strokes=refine_paired_strokes(page,frame,geometry)
                warning=("Лінії відновлено за однаковими підписами з протилежних країв. "
                         +("Непідтверджені перетини залишено розрахунковими. "
                           if any(paired_strokes.values())
                           else "Перетини розрахункові, а не виміряні. ")+warning).strip()
        if (geometry is None and coordinate_mode=="degrees"
                and min(map(len,choices.values()))<3):
            stage("Пошук ймовірних ліній сітки…")
            likely=fill_probable_grid(unlabelled_grid_geometry(page,frame),
                                    choices,unsigned,anchors,all_labels,frame)
            if likely is not None:
                choices,geometry,anchors=likely
                likely_only=True
                if alternative and allow_ocr:
                    stage("Зчитування підписів біля знайдених ліній…")
                    try:
                        extra=read_probable_edge_labels(page,frame,geometry,choices,unsigned,anchors,issues,captions=captions)
                        if extra:
                            warning=(f"Додатково зчитано крайових підписів: {extra}. "+warning).strip()
                    except (ValueError,RuntimeError,OSError):
                        warning=("Додаткове зчитування крайових підписів недоступне. "+warning).strip()
                warning=("Не всі підписи зчитано. Показано ймовірні перетини. "
                         "Заповніть пропуски або додайте ручні точки. "+warning).strip()
        if not any(choices.values()):
            if all_labels or inner_labels:
                warning=("Не вдалося зіставити підписи з поділками сітки. "
                         +warning).strip()
            else:
                warning=("Не знайдено узгоджених підписів координатної сітки. "+warning).strip()
        if not fitz.NATIVE and geometry is None:
            for axis, positions in zip(("x","y"), candidates):
                if len(choices[axis]) < 3:
                    for pos in positions:
                        choices[axis].setdefault(pos, [])
            warning += " Режим GDAL: перевірте координати OCR і CRS."
        stage("Зіставлення перетинів сітки…")
        if paired_strokes is not None:
            confirmed={a:{k:choices[a][k] for k in keys} for a,keys in paired_strokes.items()}
            measured=locate_crossings(page,geometry,confirmed,frame) if all(confirmed.values()) else {}
        else:
            measured={} if likely_only else locate_crossings(page,geometry,choices,frame)
        if read_legend:
            stage("Визначення CRS за написами карти…")
        legend=detect_legend_reference(page,frame) if read_legend else (None,"не визначено","")
        legend=merge_mgrs_reference(legend,mgrs_epsg)
    anchors=review_anchors(anchors,choices,unsigned,geometry,all_labels,frame)
    if alternative and not mgrs_context and page_text.strip():
        def quality(values,unmarked):
            return tuple(sum(len(set(options or unmarked[a].get(p,())))==1
                             for p,options in values[a].items()) for a in ("x","y"))

        previous=quality(choices,unsigned)
        if min(previous)<3:
            stage("Перевірка текстового шару PDF…")
            try:
                native=detect_grid(pdf,read_legend=read_legend,allow_ocr=False)
            except (RuntimeError,OSError,ValueError):
                native=None
            if native is not None:
                restored=quality(native["pairs"],native["unsigned"])
                if all(a>=b for a,b in zip(restored,previous)) and restored!=previous:
                    return native
    return {"pairs":choices,"geometry":geometry,"measured_points":measured,"frame":frame,"anchors":anchors,"unsigned":unsigned,"mode":mode,"width":w,"height":h,"warning":warning,"legend_crs":legend,
            "edge_captions":grid_edge_captions(choices,unsigned,geometry,frame,captions,coordinate_mode=="metres"),
            **({"paired_edge_offsets":paired_edge_offsets} if paired_edge_offsets else {}),
            **({"coordinate_mode":coordinate_mode} if coordinate_mode=="metres" else {}),
            **({"mgrs_epsg":mgrs_epsg} if mgrs_epsg is not None else {})}


def merge_mgrs_reference(legend,epsg):
    if epsg is None:
        return legend
    value,status,_=legend
    if status=="потрібно підтвердити":
        return None,status,"MGRS"
    if value is not None:
        try:
            selected=spatial_reference(value)
            expected=spatial_reference(epsg)
            compatible=(expected.IsSame(selected) or
                        (status=="визначено лише систему підписів"
                         and expected.CloneGeogCS().IsSameGeogCS(selected)))
        except (ValueError,RuntimeError):
            compatible=False
        if not compatible:
            return None,"потрібно підтвердити","MGRS"
    return epsg,"визначено","MGRS"


class GridReadingCancelled(InterruptedError):
    pass


class GridWorkerError(ValueError):
    pass


def _grid_worker(pdf,folder,raster_only=False,*,alternative=False,mgrs_context=None):
    root=Path(folder)
    def report(text):
        try:
            tmp=root/"stage-next.txt"
            tmp.write_text(text,encoding="utf-8")
            tmp.replace(root/"stage.txt")
        except OSError:
            pass
    try:
        result=detect_grid(pdf,read_legend=False,progress=report,raster_only=raster_only,
                           alternative=alternative,mgrs_context=mgrs_context)
        write_result(root/"grid.json",result,grid=True)
    except Exception as error:
        write_result(root/"error.json",str(error))
        return
    report("Визначення CRS за написами карти…")
    try:
        from . import pdf_backend as fitz
        with fitz.open(pdf) as doc:
            result["legend_crs"]=merge_mgrs_reference(
                detect_legend_reference(doc[0],result["frame"]),result.get("mgrs_epsg"))
        write_result(root/"final.json",result,grid=True)
    except Exception as error:
        # Keep the already-published grid and tell the supervisor to log the failure.
        write_result(root/"legend-error.json",type(error).__name__)


def _stop_worker(process):
    if process.poll() is not None:
        return
    if os.name=="nt":
        try:
            # Use the OS system directory, a fixed command, and this worker's PID.
            subprocess.run([windows_taskkill(),"/PID",str(process.pid),"/T","/F"],  # nosec B603
                           stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                           creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0),timeout=2)
        except (OSError,subprocess.TimeoutExpired):
            pass
    else:
        try:
            os.killpg(process.pid,signal.SIGKILL)
        except OSError:
            pass
    if process.poll() is None:
        try:
            process.kill()
        except ProcessLookupError:
            pass
    process.wait(timeout=3)


def read_grid_process(pdf,cancel,progress,*,grid_timeout=165,legend_timeout=30,
                      vector_timeout=14,worker_script=None,alternative=False,mgrs_context=None):
    """Supervise native PDF rendering and OCR with separate wall-clock budgets."""
    from . import pdf_backend
    with tempfile.TemporaryDirectory(prefix="geopdf-") as folder:
        root=Path(folder)
        script=Path(worker_script or Path(__file__).with_name("worker_entry.py")).resolve(strict=True)
        python=worker_python()
        opts={"creationflags":getattr(subprocess,"CREATE_NO_WINDOW",0)} if os.name=="nt" else {"start_new_session":True}
        env=worker_environment({**os.environ,"TESSDATA_PREFIX":str(OCR_MODELS),"TMP":folder,"TEMP":folder,"TMPDIR":folder},
                               pdf_backend._pymupdf if pdf_backend.NATIVE else None)
        def launch(raster=False):
            args=[python,str(script),"--read-worker",str(pdf),folder]
            if raster:
                args.append("--raster")
            elif alternative:
                args.append("--alternative")
            if mgrs_context:
                mgrs_square(mgrs_context)
                args.append("--mgrs-square="+"".join(mgrs_context.upper().split()))
            # The verified Python path runs the plugin worker; the PDF is only a data argument.
            return subprocess.Popen(args,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,  # nosec B603
                                    stderr=subprocess.DEVNULL,env=env,**opts)
        process=launch()
        now=time.monotonic()
        deadline=now+grid_timeout
        grid_ready=None
        stage="Підготовка PDF…"
        stage_started=now
        raster=alternative and not mgrs_context
        try:
            while True:
                if cancel.is_set():
                    raise GridReadingCancelled()
                try:
                    observed=(root/"stage.txt").read_text(encoding="utf-8").strip()
                    if observed and observed!=stage:
                        stage=observed
                        stage_started=time.monotonic()
                        progress(stage)
                except OSError:
                    pass
                if (not raster and stage==VECTOR_STAGE and time.monotonic()<deadline
                        and not (root/"grid.json").is_file()
                        and (time.monotonic()-stage_started>=vector_timeout or process.poll() is not None)):
                    _stop_worker(process)
                    for name in ("stage.txt","stage-next.txt","grid.json","final.json","error.json","legend-error.json"):
                        (root/name).unlink(missing_ok=True)
                    stage="Перехід до аналізу зображення…"
                    progress(stage)
                    raster=True
                    process=launch(raster=True)
                    continue
                if (root/"final.json").is_file():
                    return read_result(root/"final.json",grid=True)
                if (root/"error.json").is_file():
                    raise GridWorkerError(read_result(root/"error.json"))
                if grid_ready is None and (root/"grid.json").is_file():
                    grid_ready=time.monotonic()
                current=time.monotonic()
                legend_error=root/"legend-error.json"
                if grid_ready is not None and (legend_error.is_file() or current-grid_ready>=legend_timeout or process.poll() is not None):
                    # The worker may have finished since the initial final-file check.
                    if (root/"final.json").is_file():
                        return read_result(root/"final.json",grid=True)
                    log_error("Optional CRS detection failed in the worker; grid retained"
                              if legend_error.is_file() else
                              "Optional CRS detection timed out or ended without a result; grid retained",
                              warning=True)
                    data=read_result(root/"grid.json",grid=True)
                    data["legend_crs"]=(None,"потрібно підтвердити","")
                    data["warning"]=(data.get("warning","")+" CRS не підтверджено. Виберіть його вручну.").strip()
                    return data
                if current>=deadline and grid_ready is None:
                    raise TimeoutError(f"Час зчитування вичерпано. Етап: {stage} PDF не змінено.")
                if process.poll() is not None:
                    # A result can be published between the file check and process exit.
                    if any((root/name).is_file() for name in ("grid.json","final.json","error.json")):
                        continue
                    raise RuntimeError(f"Зчитування перервано. Етап: {stage}")
                cancel.wait(.06)
        finally:
            _stop_worker(process)


def export_reviewed(pdf,output,detected,pairs,epsg=4326,*,crop_box=None,legend_box=None,legend_boxes=(),
                    allow_high_residual=False):
    analysis=analyze_review(detected,pairs,epsg,allow_high_residual=allow_high_residual)
    full=export_full_tiff(pdf,output,analysis["points"],epsg,
                         gcp_order=2 if analysis["degree"]==2 else None,crop_box=crop_box,
                         legend_box=legend_box,legend_boxes=legend_boxes)
    return {"mode":detected["mode"],"longitude":len(pairs["x"]),"latitude":len(pairs["y"]),
            "model":analysis["model"],"rmse_m":analysis["rmse_m"],"max_error_m":analysis["max_error_m"],
            "reference_description":reference_description(analysis),
            "has_holdout":analysis.get("has_holdout",True),
            "high_residual":analysis.get("high_residual",False),"threshold_m":analysis.get("threshold_m"),
            "epsg":epsg if isinstance(epsg,int) else None,
            "crs_label":crs_label(epsg),"render_dpi":full["dpi"],"width_px":full["width"],"height_px":full["height"]}


def auto_export(pdf, output, epsg=4326):
    detected=detect_grid(pdf)
    pairs=resolve_candidates(detected["pairs"])
    for axis,sign in infer_hemispheres(detected).items():
        for pos,options in detected["unsigned"][axis].items():
            if len(options)==1:
                pairs[axis].setdefault(pos,sign*options[0])
    try:
        return export_reviewed(pdf,output,detected,pairs,epsg)
    except InsufficientGrid as error:
        if detected["warning"]:
            raise InsufficientGrid(str(error)+" "+detected["warning"]) from error
        raise


if __name__ == "__main__":
    if len(sys.argv) in (4,5) and sys.argv[1]=="--read-worker":
        _grid_worker(sys.argv[2],sys.argv[3],raster_only=len(sys.argv)==5 and sys.argv[4]=="--raster")
        sys.exit(0)
    import argparse
    import json
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("pdf")
    p.add_argument("geotiff")
    p.add_argument("--epsg",type=int,choices=(4326,4258),default=4326)
    args=p.parse_args()
    try:
        print(json.dumps(auto_export(args.pdf,args.geotiff,args.epsg),ensure_ascii=False))
    except Exception as exc:
        p.exit(2,f"{exc}\n")
