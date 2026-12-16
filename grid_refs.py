"""WGS 84 UTM grid references and unambiguous shortened metre labels."""
from functools import lru_cache
import math
import re

from .georef_export import projection_functions, spatial_reference

_BANDS="CDEFGHJKLMNPQRSTUVWX"
_COLUMNS=("ABCDEFGH","JKLMNPQR","STUVWXYZ")
_ROWS="ABCDEFGHJKLMNPQRSTUV"
_HEAD=r"([1-9]|0[1-9]|[1-5][0-9]|60)\s*([C-HJ-NP-X])\s*([A-HJ-NP-Z])\s*([A-HJ-NP-V])"
_CONTEXT=re.compile(r"^"+_HEAD+r"$",re.I)
_CONTEXT_ON_MAP=re.compile(r"\bMGRS\s*[:=]?\s*("+_HEAD+r")(?![A-Z0-9]|[ \t]+[0-9])",re.I)
_ADDRESS=re.compile(r"^"+_HEAD+r"\s*(\d{1,10})(?:\s+(\d{1,5}))?$",re.I)


def mgrs_zone_for_crs(crs):
    """Return the matching WGS 84 UTM EPSG code, or None."""
    if crs is None:
        return None
    try:
        ref=spatial_reference(crs)
        if not ref.IsProjected():
            return None
        zone=ref.GetUTMZone()
        if not 1<=abs(zone)<=60:
            return None
        epsg=(32600 if zone>0 else 32700)+abs(zone)
        return epsg if ref.IsSame(spatial_reference(epsg)) else None
    except (ValueError,RuntimeError):
        return None


@lru_cache(maxsize=120)
def _utm_inverse(epsg):
    return projection_functions(spatial_reference(epsg))[1]


@lru_cache(maxsize=256)
def mgrs_square(context):
    """Return (EPSG, southwest easting, southwest northing, latitude band)."""
    match=_CONTEXT.fullmatch(context.strip().upper())
    if match is None:
        raise ValueError("Потрібні зона й квадрат MGRS, наприклад 31U DQ.")
    zone,band,col,row=match.groups()
    zone=int(zone)
    if band=="X" and zone in (32,34,36):
        raise ValueError("Неприпустима зона MGRS.")
    column_bank=_COLUMNS[(zone-1)%3]
    if col not in column_bank or row not in _ROWS:
        raise ValueError("Літери квадрата не відповідають зоні MGRS.")
    x=100000*(1+column_bank.index(col))
    y0=100000*((_ROWS.index(row)-(5 if zone%2==0 else 0))%20)
    band_south=-80+8*_BANDS.index(band)
    band_north=84 if band=="X" else band_south+8
    epsg=(32600 if band_south>=0 else 32700)+zone
    inverse=_utm_inverse(epsg)
    candidates=[]
    for y in range(y0,10000000,2000000):
        corners=inverse(((x,y),(x+100000,y),(x,y+100000),(x+100000,y+100000)))
        lo,hi=min(corners[:,1]),max(corners[:,1])
        if lo<band_north and hi>band_south:
            candidates.append(y)
    if len(candidates)!=1:
        raise ValueError("Квадрат MGRS не відповідає широтній смузі.")
    return epsg,x,candidates[0],band


def mgrs_point(text):
    """Decode one full UTM MGRS cell, keeping its southwest convention."""
    match=_ADDRESS.fullmatch(text.strip().upper())
    if match is None:
        return None
    zone,band,col,row,e,n=match.groups()
    if n is None:
        size=len(e)//2
        if len(e)%2:
            return None
        e,n=e[:size],e[size:]
    if len(e)!=len(n) or not 1<=len(e)<=5:
        return None
    try:
        epsg,x,y,_=mgrs_square(zone+band+col+row)
        resolution=10**(5-len(e))
        xx,yy=x+int(e)*resolution,y+int(n)*resolution
        lat=_utm_inverse(epsg)(((xx,yy),(xx+resolution,yy+resolution)))[:,1]
    except (ValueError,RuntimeError):
        return None
    south=-80+8*_BANDS.index(band)
    north=84 if band=="X" else south+8
    if min(lat)>=north or max(lat)<=south:
        return None
    return epsg,xx,yy,resolution


def map_mgrs_context(text):
    return {"".join(m.groups()[1:]).upper().lstrip("0") for m in _CONTEXT_ON_MAP.finditer(text)}


_SHORT=re.compile(r"(\d{2,5})\s*(?:(km|км)\s*)?(E|N)?",re.I)


def short_tick(text,hint):
    """Keep the printed digits separate from metre or kilometre scaling."""
    match=_SHORT.fullmatch(text.strip())
    if not match or not hint:
        return None
    digits,km,axis=match.groups()
    if axis and ("x" if axis.upper()=="E" else "y")!=hint:
        return None
    return int(digits),len(digits),bool(km)


def mgrs_tick(square,tick,axis):
    offset=square[1 if axis=="x" else 2]
    number,digits,km=tick
    metres=number*(1000 if km else 10**(5-digits))
    if metres>=100000:
        return None
    value=offset+metres
    if axis=="y":
        # The entire tick lies on this northing; require at least one part of
        # its square-width line to be inside the latitude band.
        geographic=_utm_inverse(square[0])(((square[1],value),(square[1]+100000,value)))
        south=-80+8*_BANDS.index(square[3])
        north=84 if square[3]=="X" else south+8
        if min(geographic[:,1])>=north or max(geographic[:,1])<south:
            return None
    return value


def complete_suffix(tick,estimated,tolerance):
    number,digits,km=tick
    candidates=set()
    # Two-digit labels use the kilometre convention; longer bare values
    # are metre suffixes. The anchored fit must agree before accepting them.
    for multiplier in ((1000,) if km or digits==2 else (1,)):
        period=10**digits*multiplier
        suffix=number*multiplier
        point=round((estimated-suffix)/period)*period+suffix
        if math.isfinite(point) and abs(point-estimated)<=tolerance:
            candidates.add(point)
    return next(iter(candidates)) if len(candidates)==1 else None
