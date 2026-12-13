"""Detect a labelled, upright geographic graticule on a civilian PDF."""
from bisect import bisect_left
import csv
import io
import math
import os
import logging
import logging
import signal
import sys
import time
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from .grid_worker_result import read_result, write_result
from .grid_worker_result import read_result, write_result
from .georef_export import (bounded_scale, render_page, rgb_from_pixmap, export_full_tiff,
                           LAMBERT_31, LAMBERT_LABEL, spatial_reference, projection_functions, crs_label)

_NUM = r"[0-9]{1,3}(?:[.,][0-9]+)?"
_LABEL = re.compile(
    rf"(?<![\w.,+-])({_NUM})\s*(?:[°º˚]\s*(?:({_NUM})\s*['′’]\s*(?:({_NUM})\s*[\"″”]\s*)?)?)?([NSEW])(?![A-Z0-9])",
    re.IGNORECASE)
_COMPACT = re.compile(r"^([0-9]{6,7})([NSEW])$",re.IGNORECASE)


def read_label(text,axis_hint=None):
    text=text.strip().replace("˚","°").replace("º","°")
    text=re.sub(r"(?<=°)[oO](?=\s*[′’'])","0",text,flags=re.I)
    if re.match(r"^\s*[EN]:",text,re.I):
        text=text[2:].strip()
    marks={"ПН":"N","ПД":"S","СХ":"E","ЗХ":"W"}
    text=re.sub(r"(Пн|Пд|Сх|Зх)\.?$",lambda m:marks[m[1].upper()],text,flags=re.I)
    prefix=re.fullmatch(r"([NSEW])\s*([0-9].*)",text,re.I)
    if prefix:
        text=prefix[2]+prefix[1]
    unsigned=False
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
        result.append((min(low) if low else (min(axis) if axis else 0),
                     max(high) if high else (max(axis) if axis else size)))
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
from .local_runtime import OCR_MODELS,ocr_runtime,ocr_command,available_ocr_languages,worker_environment,map_ocr_languages,worker_python,windows_taskkill


def ocr_words(page,frame,exe=None,requested=4,deadline=None,issues=None,outside=False,flip=False,rotate_sides=False):
    from . import pdf_backend as fitz
    import numpy as np
    if exe is None:
        exe=ocr_runtime()
    if not exe:
        raise ValueError("OCR недоступне. Перевірте tesserocr у QPIP або наявність Tesseract.")
    issues=issues if issues is not None else []
    budget=deadline if deadline is not None else time.monotonic()+60
    from .ocr_parallel import run_ocr_windows

    def render(job,filename):
        i,(clip,side)=job
        axis_hint="x" if side%2==0 else "y"
        scale=bounded_scale(clip.width,clip.height,requested,max_pixels=960_000 if outside else 1_650_000,max_side=2800)
        pix=page.get_pixmap(matrix=fitz.Matrix(scale,scale),clip=clip,colorspace=fitz.csGRAY,alpha=False)
        rotation=0 if axis_hint=="x" or not rotate_sides else (1 if side==3 else -1)
        if flip:
            rotation=-rotation
        if rotation:
            gray=np.frombuffer(pix.samples,dtype=np.uint8).reshape(pix.height,pix.width)
            rotated=np.ascontiguousarray(np.rot90(gray,rotation))
            fitz.Pixmap(fitz.csGRAY,rotated.shape[1],rotated.shape[0],rotated.tobytes(),False).save(filename)
            view_width,view_height=rotated.shape[1],rotated.shape[0]
        else:
            pix.save(filename)
            view_width,view_height=pix.width,pix.height
        return i,scale,pix.x,pix.y,pix.width,pix.height,rotation,view_width,view_height,axis_hint

    def command(filename):
        return ocr_command(exe,"eng",tsv=True,image=filename)

    jobs=enumerate(edge_jobs(page,frame,requested,outside))
    for info,run in run_ocr_windows(jobs,render,command,budget,issues,image_stdin=not isinstance(exe,tuple),cwd=OCR_MODELS):
        i,scale,px,py,pw,ph,rotation,view_width,view_height,axis_hint=info
        if run.returncode:
            raw=run.stderr.decode("utf-8",errors="replace").casefold()
            if "traineddata" in raw or "language" in raw:
                raise RuntimeError("Tesseract не може завантажити англійську модель eng.")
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
            if rotation==1:
                l,t,r,bot=pw-bot,l,pw-t,r
            elif rotation==-1:
                l,t,r,bot=t,ph-r,bot,ph-l
            line=(i,item["block_num"],item["par_num"],item["line_num"],axis_hint)
            yield (l+px)/scale,(t+py)/scale,(r+px)/scale,(bot+py)/scale,text,line,int(item["word_num"])


def label_boxes(records):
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
                if count>1 and any(right[0]-left[2]>max(14,1.6*(left[3]-left[1]))
                                   for left,right in zip(part,part[1:])):
                    break
                hint=group[-1] if len(group)==5 else None
                coord=read_label(" ".join(p[4] for p in part),hint)
                if coord and (hint is None or hint==coord[0][-1] or (group[0]=="pdf" and len(coord[0])==1)):
                    matches.append((count,coord,part))
            if not matches:
                i += 1
                continue
            count,(axis,value),part = matches[-1]
            yield axis,value,(min(p[0] for p in part),min(p[1] for p in part),
                              max(p[2] for p in part),max(p[3] for p in part))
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
            raise ValueError("Надто мала відстань між підписами. Перевірте підписи на краях карти.")
        slope=float(np.polyfit(p,c,1)[0])
        if len(set(c))<len(c):
            name="Довготи" if axis=="x" else "Широти"
            from collections import Counter
            repeated=", ".join(f"{v:g}°" for v,n in Counter(c).items() if n>1)
            raise ValueError(f"{name} {repeated} повторюються. Залиште по одному рядку для кожної координати.")
        if not ((np.diff(c)>0).all() if axis=="x" else (np.diff(c)<0).all()):
            raise ValueError("Координати повторюються або не впорядковані. "
                             "Перевірте порядок підписів на краях.")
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


def reconcile_axis(values):
    """Keep a position per value, using only an independently consistent sequence."""
    import numpy as np
    from itertools import combinations
    if not duplicated_labels(values):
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


def trace_raster_line(dark,axis,seed,near,far,scale):
    """Fit a visibly continuous straight grid line seeded at a labelled edge."""
    import numpy as np
    img=dark if axis=="x" else dark.T
    pixels=(np.linspace(near,far,94)*scale).astype(int)[3:-3]
    if min(pixels)<0 or max(pixels)>=img.shape[0] or np.ptp(pixels)<45:
        return None
    frac=(pixels/scale-near)/(far-near)
    narrow=max(4,min(26,round(20*scale)))
    span=max(5,int(abs(far-near)*scale*.16))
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
        indexes=np.rint(seed*scale+ss[:,None]+ds[:,None]*frac[None,:]).astype(int)
        valid=(indexes>=1)&(indexes<img.shape[1]-1)
        t=np.clip(indexes,1,img.shape[1]-2)
        exact=img[pixels[None,:],t]
        dark_near=img[pixels[None,:],t-1] | img[pixels[None,:],t+1] | exact
        dark_near &= valid
        # Short streets, or strokes in only half the map, do not make grid lines.
        parts=np.column_stack([q.mean(axis=1) for q in np.array_split(dark_near,4,axis=1)])
        mean=parts.mean(axis=1)
        best=int(np.argmax(mean+.10*(exact&valid).mean(axis=1)-.0015*np.abs(ss)))
        choice=(int(ss[best]),int(ds[best]),float(mean[best]),float(parts[best].min()))
    dx,change,confidence,weakest=choice
    if confidence<.70 or weakest<.47:
        return None
    slope=change/scale/(far-near)
    at_edge=seed+dx/scale
    return slope,at_edge-slope*near


def traced_grid(page,frame,labels,segments):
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
    if min(map(len,axes.values()))<3:
        return None
    # Lines must appear in the same order at both edges, without crossings
    # between members of a single family.
    for axis,rows in axes.items():
        if len(rows)<3:
            return None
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


def paired_geometry(banks,frame,w,h):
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
            for value in sorted(first.keys()&last.keys()):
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
    if not substantial or min(map(len,lines.values()))<3:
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
    if min(len(xs),len(ys))<3:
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
            if l+.08*(r-l)<x<r-.08*(r-l) and t+.08*(b-t)<y<b-.08*(b-t):
                valid.append((x,y,px,py,(px,py) in measured))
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


def _evaluate_model(points,groups,width,height,degree,projection=None):
    import numpy as np
    px,py=points[:,:2].T
    lonlat=points[:,2:]
    project,unproject=projection or (lambda xy:xy,lambda xy:xy)
    targets=project(lonlat)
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
    residuals=[]
    worst=(0.,None)
    groups=np.asarray(groups)
    for axis in (0,1):
        for line in np.unique(groups[:,axis]):
            outside=groups[:,axis]==line
            local=fit(X[~outside],targets[~outside])
            errors=_geo_error(unproject(X[outside]@local),lonlat[outside])
            residuals.extend(errors)
            maximum=float(np.max(errors))
            if maximum>worst[0]:
                worst=(maximum,("xy"[axis],float(line)))
    allerr=np.asarray(residuals)
    train=_geo_error(unproject(X@coeff),lonlat)
    return {"degree":degree,"rmse_m":float(np.sqrt(np.mean(allerr**2))),
            "max_error_m":float(max(np.max(allerr),np.max(train))),"worst_line":worst[1]}


def _lambert_frame_fit(detected,pairs,initial,projection,threshold):
    """Fit degree-labelled ticks as partial observations, without invented crossings."""
    import numpy as np
    project,unproject=projection
    width,height=detected["width"],detected["height"]
    anchors=detected.get("anchors",{})
    manual=detected.get("manual_anchors",{})
    rows=[]
    for axis,name in enumerate(("x","y")):
        for key,value in pairs[name].items():
            where=manual.get((name,key),anchors.get(name,{}).get(key))
            if where is not None:
                rows.append((*where,axis,value,(name,key)))
    frame_ticks=len(rows)
    # Reviewed interior points can support (and veto) a fit, never OCR estimates.
    for (px,py),(x,y) in detected.get("manual_points",{}).items():
        if px in pairs["x"] and py in pairs["y"]:
            rows.extend(((x,y,0,pairs["x"][px],("x",px)),
                         (x,y,1,pairs["y"][py],("y",py))))
    if min(len({r[-1] for r in rows if r[2]==a}) for a in (0,1))<4:
        return None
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

    coeff,train=fit(np.ones(len(data),dtype=bool),seed)
    matrix=coeff.reshape(3,2)[1:]
    if np.linalg.det(matrix)>=0 or np.linalg.cond(matrix)>12:
        return None
    checks=[]
    worst=(0.,None)
    for line in dict.fromkeys(groups):
        outside=np.asarray([near==line for near in groups])
        trial,_=fit(~outside,coeff)
        xy=unproject(design[outside]@trial.reshape(3,2))
        err=np.abs((xy[np.arange(sum(outside)),chosen[outside]]-values[outside])*weights[outside])
        checks.extend(err)
        peak=float(np.max(err))
        if peak>worst[0]:
            worst=(peak,line)
    maximum=float(max(worst[0],np.max(np.abs(train))))
    if maximum>threshold:
        return None
    # Export points generated by the vetted affine model; they are not observations.
    px,py=np.meshgrid([0.,width/2,width],[0.,height/2,height])
    px,py=px.ravel(),py.ravel()
    sample=_basis(2*px/width-1,2*py/height-1,1)
    native=unproject(sample@coeff.reshape(3,2))
    return {"degree":1,"model":"Афінна у проєкції Ламберта","reference_source":"frame_ticks",
            "frame_ticks":frame_ticks,"manual_crossings":(len(rows)-frame_ticks)//2,
            "rmse_m":float(np.sqrt(np.mean(np.square(checks)))),
            "max_error_m":maximum,"worst_line":worst[1],"points":list(zip(px,py,*native.T)),
            "threshold_m":threshold,"measured_count":len(rows)}


def analyze_review(detected,pairs,crs=4326):
    import numpy as np
    width,height=detected["width"],detected["height"]
    geometry,moved=adjusted_grid(detected,pairs)
    has_edits=any(moved.values())
    srs=spatial_reference(crs)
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
                    if k[0] in pairs["x"] and k[1] in pairs["y"]}
    if len(valid_measured)>=16 and min(len({p[a] for p in valid_measured}) for a in (0,1))>=4:
        active=valid_measured
    else:
        active={(px,py):cross_grid(geometry,px,py) for px in pairs["x"] for py in pairs["y"]}
        active.update({k:v for k,v in manual.items() if k in active})
    # Resample only the changed lines; manual interior points take precedence
    # over projected grid crossings. Untouched lines retain existing samples.
    if has_edits:
        active=dict(active)
        for px in pairs["x"]:
            for py in pairs["y"]:
                if px in moved["x"] or py in moved["y"]:
                    active[px,py]=manual.get((px,py),cross_grid(geometry,px,py))
    groups=list(active)
    points=[(x,y,pairs["x"][px],pairs["y"][py]) for (px,py),(x,y) in active.items()]
    arr=np.asarray(points,dtype=float)
    if not np.isfinite(arr).all() or ((arr[:,0]<0)|(arr[:,0]>width)|(arr[:,1]<0)|(arr[:,1]>height)).any():
        raise ValueError("Деякі контрольні точки опинилися за межами сторінки.")
    if np.ptp(arr[:,0])<width*.34 or np.ptp(arr[:,1])<height*.34:
        raise ValueError("Контрольні точки мають охоплювати більшу частину карти.")
    shortest=min(float(np.min(np.diff(sorted(v.values())))) for v in pairs.values())
    threshold=max(40,111195*shortest*.028)
    # A nonlinear fit must have independently swappable lines on both axes.
    degrees=(1,2) if min(len({p[a] for p in groups}) for a in (0,1))>=4 else (1,)
    evaluated={}
    for degree in degrees:
        try:
            evaluated[degree]=_evaluate_model(arr,groups,width,height,degree,projection)
        except (ValueError,np.linalg.LinAlgError):
            continue
    good={d:r for d,r in evaluated.items() if r["max_error_m"]<=threshold}
    if not good:
        if crs==LAMBERT_31 and projection:
            try:
                frame_fit=_lambert_frame_fit(detected,pairs,arr,projection,threshold)
            except (ValueError,np.linalg.LinAlgError):
                frame_fit=None
            if frame_fit is not None:
                return frame_fit
        best=min(evaluated.values(),key=lambda r:r["max_error_m"],default=None)
        detail=(f" Найменша максимальна нев’язка: {best['max_error_m']:.0f} м (допуск: {threshold:.0f} м)."
                if best is not None else "")
        raise ModelMismatch("Жодна модель не пройшла перевірку на відкладених лініях."+detail+
                            " Перевірте підписи й положення перетинів.",
                            best["worst_line"] if best is not None else None,
                            best_m=best["max_error_m"] if best is not None else None,
                            limit_m=threshold)
    chosen=good.get(1)
    curved=good.get(2)
    if curved and (chosen is None or chosen["rmse_m"]-curved["rmse_m"]>max(15,.25*chosen["rmse_m"])):
        chosen=curved
    model="Афінна" if chosen["degree"]==1 else "Поліном 2-го порядку"
    if projection:
        model+=" у проєкції Ламберта" if crs==LAMBERT_31 else " у вибраній проєкції"
    return {**chosen,"model":model,"reference_source":"grid_crossings",
            "points":points,"threshold_m":threshold,"measured_count":len(valid_measured)}


def reference_description(report):
    if report.get("reference_source")=="frame_ticks":
        detail="Координатні поділки на рамці карти"
        if report.get("manual_crossings"):
            detail+=" і контрольні перетини, скориговані вручну"
        return detail
    return "Перетини ліній координатної сітки"


def error_description(value):
    return "менше 0,01 м" if value<.01 else "≈ "+f"{value:.2f}".replace(".",",")+" м"


def _map_inscription_windows(w,h,frame):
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
    for a,b,c,d in ((.64,0,1,.34),(0,.62,.43,1),(.57,.62,1,1),(0,0,.42,.34),
                    (.29,.64,.73,1),(.29,0,.73,.32),(0,.30,.33,.73),(.67,.29,1,.73)):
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
    patches=_map_inscription_windows(w,h,frame)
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
        primary=tuple(lang for lang in ("ukr","eng") if lang in langs)
        passes=[primary] if primary else []
        if not primary or set(primary)!=set(chosen):
            passes.append(chosen)
        for group in passes:
            def command(filename):
                return ocr_command(exe,"+".join(group),image=filename)
            for _,result in run_ocr_windows(patches,render,command,time.monotonic()+12,[],image_stdin=not isinstance(exe,tuple),cwd=OCR_MODELS):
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


VECTOR_STAGE="Аналіз векторної сітки…"
RASTER_STAGE="Пошук сітки на зображенні…"


def detect_grid(pdf,*,read_legend=True,progress=None,raster_only=False):
    from . import pdf_backend as fitz
    stage=progress or (lambda _:None)
    stage("Відкриття сторінки PDF…")
    with fitz.open(str(pdf)) as doc:
        if not len(doc):
            raise ValueError("PDF не має сторінок.")
        page=doc[0]
        w,h=page.rect.width,page.rect.height
        if raster_only:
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
        all_labels=list(label_boxes(word_records(page,frame)))
        choices=collect_candidates(candidates,[(a,v,r) for a,v,r in all_labels if len(a)==1],w,h,frame)
        unsigned={"x":{},"y":{}}
        mode="текст і лінії PDF" if vector else "растрові лінії й текст PDF"
        warning=""
        issues=[]
        unsigned_candidates=collect_candidates(candidates,
                    [(a[-1],v,r) for a,v,r in all_labels if len(a)>1],w,h,frame)
        if min(sum(bool(choices[axis][p]) or bool(unsigned_candidates[axis][p])
                   for p in choices[axis]) for axis in choices)<3:
            try:
                stage("OCR підписів на краях…")
                overview=min(4.,2600/max(w,h))
                second=min(4.,max(overview*1.9,1.8))
                deadline=time.monotonic()+70
                for requested,outside,rotate,flip in dict.fromkeys(
                     ((overview,True,False,False),(overview,True,True,False),
                      (second,False,True,False),(second,False,True,True),(second,False,False,False))):
                    labels=list(label_boxes(ocr_words(page,frame,requested=requested,
                        outside=outside,deadline=deadline,issues=issues,rotate_sides=rotate,flip=flip)))
                    all_labels.extend(labels)
                    optical=collect_candidates(candidates,[(a,v,r) for a,v,r in labels if len(a)==1],w,h,frame)
                    optical=resolve_ocr_overlap(optical)
                    for axis in choices:
                        for pos,values in optical[axis].items():
                            if not choices[axis][pos]:
                                choices[axis][pos]=values
                    available=collect_candidates(candidates,[(a[-1],v,r) for a,v,r in all_labels if len(a)>1],w,h,frame)
                    if min(sum(len(choices[axis][p])==1 or len(available[axis][p])==1
                               for p in choices[axis]) for axis in choices)>=3:
                        break
                    if deadline-time.monotonic()<2:
                        break
                mode="OCR підписів"
                unsigned=visible_candidates(collect_candidates(candidates,
                    [(a[-1],v,r) for a,v,r in all_labels if len(a)>1],w,h,frame))
                if issues:
                    warning="OCR може бути неповним: "+"; ".join(dict.fromkeys(issues))+"."
            except (ValueError,RuntimeError,OSError) as error:
                warning=f"OCR не завершився: {error}"
        unsigned=visible_candidates(collect_candidates(candidates,
                    [(a[-1],v,r) for a,v,r in all_labels if len(a)>1],w,h,frame))
        choices=visible_candidates(choices)
        duplicates=any(duplicated_labels(v) for v in (*choices.values(),*unsigned.values()))
        mixed_count=sum(len(v) for v in (*choices.values(),*unsigned.values()))
        geometry=None
        filtered=filter_alignment(choices,unsigned)
        anchors={"x":{},"y":{}}
        if (duplicates or min(len(set(choices[a])|set(unsigned[a])) for a in choices)<3) and all_labels:
            banks=edge_families(candidates,all_labels,frame,w,h)
            separated=selected_banks(banks)
            differing=distinct_anchor_offsets(banks)
            paired=paired_geometry(banks,frame,w,h)
            traced=None if paired else traced_grid(page,frame,all_labels,segments)
            if paired:
                geometry,choices,unsigned=paired
                mode+="; зіставлено протилежні краї"
            elif traced and consistent_geometry(traced[1],traced[2],w,h):
                geometry,choices,unsigned,removed=traced
                filtered=max(filtered,removed)
                mode+="; перетини простежених ліній"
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
        if filtered:
            warning=(f"Відхилено підписів або дублікатів OCR: {filtered}. "+warning).strip()
        for axis,labels in unsigned.items():
            choices[axis].update({p:[] for p in labels if p not in choices[axis]})
        if not any(choices.values()):
            if all_labels:
                warning=("Не вдалося зіставити підписи з поділками сітки. "
                         +warning).strip()
            else:
                warning=("Не знайдено підписів у градусах. Сітки в метрах не підтримуються. "+warning).strip()
        if not fitz.NATIVE:
            for axis, positions in zip(("x","y"), candidates):
                if len(choices[axis]) < 3:
                    for pos in positions:
                        choices[axis].setdefault(pos, [])
            warning += " Режим GDAL: перевірте координати OCR і CRS."
        stage("Зіставлення перетинів сітки…")
        measured=locate_crossings(page,geometry,choices,frame)
        if read_legend:
            stage("Визначення CRS за написами карти…")
        legend=detect_legend_reference(page,frame) if read_legend else (None,"не визначено","")
    anchors=review_anchors(anchors,choices,unsigned,geometry,all_labels,frame)
    return {"pairs":choices,"geometry":geometry,"measured_points":measured,"frame":frame,"anchors":anchors,"unsigned":unsigned,"mode":mode,"width":w,"height":h,"warning":warning,"legend_crs":legend}


class GridReadingCancelled(InterruptedError):
    pass


def _log_legend_failure(reason):
    message=f"Optional CRS detection failed ({reason}). Grid coordinates were retained."
    try:
        from qgis.core import QgsMessageLog, Qgis
    except ImportError:
        logging.getLogger(__name__).warning("%s",message)
    else:
        QgsMessageLog.logMessage(message,"MyGeoPDF",Qgis.MessageLevel.Warning)
def _log_legend_failure(reason):
    message=f"Optional CRS detection failed ({reason}). Grid coordinates were retained."
    try:
        from qgis.core import QgsMessageLog, Qgis
    except ImportError:
        logging.getLogger(__name__).warning("%s",message)
    else:
        QgsMessageLog.logMessage(message,"MyGeoPDF",Qgis.MessageLevel.Warning)


def _grid_worker(pdf,folder,raster_only=False):
    root=Path(folder)
    def report(text):
        try:
            tmp=root/"stage-next.txt"
            tmp.write_text(text,encoding="utf-8")
            tmp.replace(root/"stage.txt")
        except OSError:
            pass
    try:
        result=detect_grid(pdf,read_legend=False,progress=report,raster_only=raster_only)
        write_result(root/"grid.json",result,grid=True)
        write_result(root/"grid.json",result,grid=True)
    except Exception as error:
        write_result(root/"error.json",str(error))
        write_result(root/"error.json",str(error))
        return
    report("Визначення CRS за написами карти…")
    try:
        from . import pdf_backend as fitz
        with fitz.open(pdf) as doc:
            result["legend_crs"]=detect_legend_reference(doc[0],result["frame"])
        write_result(root/"final.json",result,grid=True)
    except Exception as error:
        # Keep the already-published grid and tell the supervisor to log the failure.
        write_result(root/"legend-error.json",type(error).__name__)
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
                      vector_timeout=14,worker_script=None):
    """Supervise native PDF rendering and OCR with separate wall-clock budgets."""
    from . import pdf_backend
    with tempfile.TemporaryDirectory(prefix="geopdf-") as folder:
        root=Path(folder)
        script=Path(worker_script or Path(__file__).with_name("worker_entry.py")).resolve(strict=True)
        python=worker_python()
        script=Path(worker_script or Path(__file__).with_name("worker_entry.py")).resolve(strict=True)
        python=worker_python()
        opts={"creationflags":getattr(subprocess,"CREATE_NO_WINDOW",0)} if os.name=="nt" else {"start_new_session":True}
        env=worker_environment({**os.environ,"TESSDATA_PREFIX":str(OCR_MODELS),"TMP":folder,"TEMP":folder,"TMPDIR":folder},
                               pdf_backend._pymupdf if pdf_backend.NATIVE else None)
        def launch(raster=False):
            args=[python,str(script),"--read-worker",str(pdf),folder]
            args=[python,str(script),"--read-worker",str(pdf),folder]
            if raster:
                args.append("--raster")
            # The verified Python path runs the plugin worker; the PDF is only a data argument.
            return subprocess.Popen(args,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,  # nosec B603
                                    stderr=subprocess.DEVNULL,env=env,**opts)
        process=launch()
        now=time.monotonic()
        deadline=now+grid_timeout
        grid_ready=None
        stage="Підготовка PDF…"
        stage_started=now
        raster=False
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
                        and not (root/"grid.json").is_file()
                        and (time.monotonic()-stage_started>=vector_timeout or process.poll() is not None)):
                    _stop_worker(process)
                    for name in ("stage.txt","stage-next.txt","grid.json","final.json","error.json","legend-error.json"):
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
                    raise ValueError(read_result(root/"error.json"))
                if grid_ready is None and (root/"grid.json").is_file():
                if (root/"final.json").is_file():
                    return read_result(root/"final.json",grid=True)
                if (root/"error.json").is_file():
                    raise ValueError(read_result(root/"error.json"))
                if grid_ready is None and (root/"grid.json").is_file():
                    grid_ready=time.monotonic()
                current=time.monotonic()
                legend_error=root/"legend-error.json"
                if grid_ready is not None and (legend_error.is_file() or current-grid_ready>=legend_timeout or process.poll() is not None):
                    # The worker may have finished since the initial final-file check.
                    if (root/"final.json").is_file():
                        return read_result(root/"final.json",grid=True)
                    _log_legend_failure(read_result(legend_error) if legend_error.is_file()
                                        else "timed out or ended without a result")
                    data=read_result(root/"grid.json",grid=True)
                legend_error=root/"legend-error.json"
                if grid_ready is not None and (legend_error.is_file() or current-grid_ready>=legend_timeout or process.poll() is not None):
                    # The worker may have finished since the initial final-file check.
                    if (root/"final.json").is_file():
                        return read_result(root/"final.json",grid=True)
                    _log_legend_failure(read_result(legend_error) if legend_error.is_file()
                                        else "timed out or ended without a result")
                    data=read_result(root/"grid.json",grid=True)
                    data["legend_crs"]=(None,"потрібно підтвердити","")
                    data["warning"]=(data.get("warning","")+" CRS не підтверджено. Виберіть його вручну.").strip()
                    return data
                if current>=deadline and grid_ready is None:
                    raise TimeoutError(f"Час зчитування вичерпано. Етап: {stage} PDF не змінено.")
                if process.poll() is not None:
                    # A result can be published between the file check and process exit.
                    if any((root/name).is_file() for name in ("grid.json","final.json","error.json")):
                    if any((root/name).is_file() for name in ("grid.json","final.json","error.json")):
                        continue
                    raise RuntimeError(f"Зчитування перервано. Етап: {stage}")
                cancel.wait(.06)
        finally:
            _stop_worker(process)


def export_reviewed(pdf,output,detected,pairs,epsg=4326,*,crop_box=None,legend_box=None,legend_boxes=()):
    analysis=analyze_review(detected,pairs,epsg)
    full=export_full_tiff(pdf,output,analysis["points"],epsg,
                         gcp_order=2 if analysis["degree"]==2 else None,crop_box=crop_box,
                         legend_box=legend_box,legend_boxes=legend_boxes)
    return {"mode":detected["mode"],"longitude":len(pairs["x"]),"latitude":len(pairs["y"]),
            "model":analysis["model"],"rmse_m":analysis["rmse_m"],"max_error_m":analysis["max_error_m"],
            "reference_description":reference_description(analysis),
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
