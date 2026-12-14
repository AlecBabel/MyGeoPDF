"""Recognize only well-supported CRS evidence in a map legend."""
from functools import lru_cache
import math
import re
import unicodedata

from .georef_export import LAMBERT_31, spatial_reference


_LEGEND_TERMS = (
    (r"SYST[ÈE]ME\s+DE\s+COORDONN[ÉE]ES|KOORDINATEN(?:BEZUGS)?SYSTEM|"
     r"SISTEMA\s+DI\s+(?:RIFERIMENTO\s+(?:DELLE|DI)\s+)?COORDINATE|UK[ŁL]AD\s+WSP[ÓO][ŁL]RZ[ĘE]DNYCH",
     "COORDINATE SYSTEM"),
    (r"PROJECTION\s+CARTOGRAPHIQUE|KARTENPROJEKTION|PROIEZIONE\s+CARTOGRAFICA|"
     r"PROIEZIONE|ODWZOROWANIE\s+KARTOGRAFICZNE|ODWZOROWANIE", "MAP PROJECTION"),
    (r"M[ÉE]RIDIEN\s+(?:CENTRAL|AXIAL)|MITTELMERIDIAN|ZENTRALMERIDIAN|"
     r"MERIDIANO\s+CENTRALE|PO[ŁL]UDNIK\s+(?:CENTRALNY|OSIOWY)", "CENTRAL MERIDIAN"),
    (r"PARALL[ÈE]LES?\s+(?:STANDARDS?|DE\s+R[ÉE]F[ÉE]RENCE)|STANDARDPARALLELEN|"
     r"PARALLELI\s+STANDARD|R[ÓO]WNOLE[ŻZ]NIKI\s+(?:STANDARDOWE|SIECZNE)", "STANDARD PARALLELS"),
    (r"FUSO|STREFA", "ZONE"),
)
_TRANSLATED = [(re.compile(r"(?<!\w)(?:"+pattern+r")(?!\w)"), value)
               for pattern,value in _LEGEND_TERMS]


def _norm(text):
    value=re.sub(r"\s+"," ",unicodedata.normalize("NFKC",text.replace("º","°")).upper()
                 .translate(str.maketrans("‐‑‒–—−º′″’", "------°'\"'"))).strip()
    for term,replacement in _TRANSLATED:
        value=term.sub(replacement,value)
    return value


@lru_cache(maxsize=1)
def _by_name():
    from osgeo import osr
    result={}
    for authority in ("EPSG","ESRI"):
        for info in osr.GetCRSInfoListFromDatabase(authority) or ():
            if info.deprecated or info.type not in (osr.OSR_CRS_TYPE_PROJECTED,osr.OSR_CRS_TYPE_GEOGRAPHIC_2D):
                continue
            key=_norm(info.name).replace("_"," ")
            value=int(info.code) if authority=="EPSG" else f"{authority}:{info.code}"
            result.setdefault(key,set()).add(value)
    return result


_PREFIX=r"(?:MAP[ -]+PROJECTION|PROJECTION|CRS|COORDINATE\s+(?:REFERENCE\s+)?SYSTEM|SYSTEME?\s+DE\s+COORDONNEES|КАРТОГРАФІЧНА\s+ПРО[ЄЕ]КЦІЯ|ПРОЄКЦІЯ|ПРОЕКЦІЯ|СИСТЕМА\s+КООРДИНАТ)"


# Unambiguous published short names only; no generic datum or projection
# name is allowed to select a zone.
_PROJECTED_ALIASES={
    "LAMBERT-93":2154,"LAMBERT 93":2154,
    "PUWG 1992":2180,"PUWG 92":2180,"PL-1992":2180,"UKŁAD 1992":2180,
    "CH1903+ / LV95":2056,"LV95":2056,"CH1903 / LV03":21781,"LV03":21781,
    "BRITISH NATIONAL GRID":27700,"OSGB NATIONAL GRID":27700,
    "NZTM2000":2193,"NZTM 2000":2193,"SWEREF 99 TM":3006,
}


def _named(lines):
    registry=_by_name()
    out=set()
    for original in lines:
        row=re.sub(r"^"+_PREFIX+r"\s*[:=]\s*","",original).replace("_"," ").strip(" .;:")
        if len(row)>180:
            continue
        # A full published name is strong evidence; words like "Mercator"
        # and "Gauss–Krüger" alone do not select a zone or datum.
        if row in _PROJECTED_ALIASES:
            out.add(_PROJECTED_ALIASES[row])
        elif row in registry:
            out.update(registry[row])
    return out


def _base(srs):
    return srs.CloneGeogCS() if srs.IsProjected() else srs


def _compatible_datum(output,datum):
    if datum is None:
        return True
    base=_base(output)
    wanted=spatial_reference(datum)
    # Compare datum definitions independently of lat/lon storage axis order.
    return bool(base.IsSameGeogCS(wanted))


def _projected_lcc(datum,lon,first,second,lat0=0.,east=0.,north=0.):
    from osgeo import osr
    if (not all(math.isfinite(x) for x in (lon,first,second,lat0,east,north))
            or not -180<=lon<=180 or max(abs(x) for x in (first,second,lat0))>=90
            or abs(first+second)<1e-7):
        return None
    if (datum==4326 and abs(lon-31)<1e-7 and {first,second}=={45.,50.}
            and lat0==east==north==0):
        return LAMBERT_31
    base=spatial_reference(datum)
    srs=osr.SpatialReference()
    srs.SetProjCS(f"{base.GetName()} / Lambert Conformal Conic ({lon:g}; {first:g}, {second:g})")
    srs.CopyGeogCSFrom(base)
    srs.SetLCC(first,second,lat0,lon,east,north)
    srs.SetLinearUnits("metre",1.)
    candidate=srs.ExportToWkt()
    spatial_reference(candidate)
    return candidate


_NUM=r"([-+]?\d{1,10}(?:[.,]\d+)?)"
_DEGREES=r"[-+]?\d{1,3}(?:[.,]\d+)?"
_ANGLE=(r"("+_DEGREES+r"""(?:\s*°(?:\s*\d{1,2}(?:[.,]\d+)?\s*'(?:\s*\d{1,2}(?:[.,]\d+)?\s*")?)?)?)"""
        r"""(?:\s*([NSEWНСЕЗП]))?(?![\w°'"]|[.,]\d)""")


def _number(match,index=1):
    return float(match.group(index).replace(",","."))


def _angle_value(text,hemisphere,axis):
    fields=re.findall(r"[-+]?\d+(?:[.,]\d+)?",text)
    v=float(fields[0].replace(",","."))
    parts=[float(n.replace(",",".")) for n in fields[1:]]
    if (any(x>=60 for x in parts) or (parts and not v.is_integer())
            or (len(parts)>1 and not parts[0].is_integer())):
        raise ValueError("Invalid DMS")
    allowed=("E","W","Е","З") if axis=="lon" else ("N","S","Н","С","П")
    if hemisphere and hemisphere not in allowed:
        raise ValueError("Invalid hemisphere")
    # Cyrillic П is ambiguous between Пн and Пд, so don't infer a sign.
    if hemisphere=="П" or (text.startswith("-") and hemisphere in ("N","Н","С","E","Е")):
        raise ValueError("Conflicting or ambiguous sign")
    negative=text.startswith("-") or hemisphere in ("S","W","З")
    value=abs(v)+sum(x/(60**i) for i,x in enumerate(parts,1))
    return -value if negative else value


def _angle(match,index=1,axis="lat"):
    return _angle_value(match.group(index),match.group(index+1),axis)


def _lambert(local,datum):
    if datum is None:
        return None
    if re.search(r"AZIMUTH|АЗИМУТ|EQUAL[ -]AREA|РІВНОВЕЛИК|\bLAEA\b",local):
        return None
    lons={_angle(m,axis="lon") for m in re.finditer(r"(?:CENTRAL\s+MERIDIAN|LONGITUDE\s+OF\s+(?:NATURAL\s+|FALSE\s+)?ORIGIN|ОСЬОВИЙ\s+МЕРИДІАН|ЦЕНТРАЛЬНИЙ\s+МЕРИДІАН)\s*[:=]?\s*"+_ANGLE,local)}
    known_profile=not lons
    if known_profile:
        lons={31.} if re.search(r"(?<![\d.,+-])31\s*°\s*[EЕ](?!\w)",local) else set()
    pairs={tuple(sorted((_angle(m),_angle(m,3)))) for m in re.finditer(
        r"(?:STANDARD\s+PARALLELS|СТАНДАРТНІ\s+ПАРАЛЕЛІ|ГОЛОВНІ\s+ПАРАЛЕЛІ)\s*[:=]?\s*"+
        _ANGLE+r"(?:\s*[,;/]\s*|\s+(?:AND|І|ТА)\s+)"+_ANGLE,local)}
    if len(pairs)>1:
        return None
    ps=None
    if not pairs:
        ps=re.search(r"(?<![\d.,+-])(45|50)\s*°\s*([NН])\s*[,;/ ]+\s*(50|45)\s*°\s*([NН])(?!\w)",local)
    a1=re.search(r"(?:FIRST\s+STANDARD\s+PARALLEL|ПЕРША\s+СТАНДАРТНА\s+ПАРАЛЕЛЬ)\s*[:=]?\s*"+_ANGLE,local)
    a2=re.search(r"(?:SECOND\s+STANDARD\s+PARALLEL|ДРУГА\s+СТАНДАРТНА\s+ПАРАЛЕЛЬ)\s*[:=]?\s*"+_ANGLE,local)
    if len(lons)!=1 or not (pairs or ps or (a1 and a2)):
        return None
    lon=next(iter(lons))
    first,second=(next(iter(pairs)) if pairs else
                  (_angle(ps),_angle(ps,3)) if ps else (_angle(a1),_angle(a2)))
    if a1 and a2 and {first,second}!={_angle(a1),_angle(a2)}:
        return None
    if known_profile and not (datum==4326 and {first,second}=={45.,50.}):
        return None
    lat0=re.search(r"(?:LATITUDE\s+OF\s+(?:NATURAL\s+|FALSE\s+)?ORIGIN|ШИРОТА\s+ПОЧАТКУ)\s*[:=]?\s*"+_ANGLE,local)
    east=re.search(r"(?:FALSE\s+EASTING|УМОВНИЙ\s+ЗСУВ\s+НА\s+СХІД)\s*[:=]?\s*"+_NUM,local)
    north=re.search(r"(?:FALSE\s+NORTHING|УМОВНИЙ\s+ЗСУВ\s+НА\s+ПІВНІЧ)\s*[:=]?\s*"+_NUM,local)
    return _projected_lcc(datum,lon,first,second,_angle(lat0) if lat0 else 0.,
                          _number(east) if east else 0.,_number(north) if north else 0.)


_UTM=r"(?:UTM|УТМ|UNIVERSAL\s+TRANSVERSE\s+MERCATOR)"
_UTM_ZONE=r"(?:ZONE|ЗОНА|ЗОНУ)"
_UTM_HEMISPHERE=r"(NORTH(?:ERN)?|SOUTH(?:ERN)?|NORD|S[ÜU]D|P[ÓO][ŁL]NOC(?:NA)?|PO[ŁL]UDNIE|PO[ŁL]UDNIOWA|ПІВНІЧН\w*|ПІВДЕНН\w*|[NS])"
_LAMBERT=r"\b(?:LAMB[EЕ]RT|ЛАМБ[ЕE]РТ\w*|LAM[B6][EЕ][PRР][TТ]|LCC)\b"
_WEB=r"\bWEB[\s-]+MERCATOR\b|ВЕБ[\s-]*МЕРКАТОР"
_GK=r"\b(?:GAUSS[ -]+KR[ÜU]GER|ГАУССА[ -]+КРЮГЕРА)\b"


def _utm(legend,datum):
    # N/S explicitly qualifies the zone. Do not interpret latitude bands
    # (e.g. 36U) as hemispheres or guess the datum from the zone.
    zones=set()
    for zone,hemi in re.findall(
            rf"\b{_UTM}[\s:;,.=/()-]*(?:{_UTM_ZONE}[\s:=-]*)?(\d{{1,2}})[\s,(-]*{_UTM_HEMISPHERE}(?!\w)",legend):
        zones.add((int(zone),hemi.startswith(("N","ПІВНІЧ","PÓŁNOC","POLNOC"))))
    for zone,hemi in re.findall(
            rf"\b{_UTM_ZONE}[\s:=-]*(\d{{1,2}})[\s,-]*{_UTM_HEMISPHERE}\s*[,;/-]?\s*{_UTM}\b",legend):
        zones.add((int(zone),hemi.startswith(("N","ПІВНІЧ","PÓŁNOC","POLNOC"))))
    if len(zones)!=1:
        return None
    zone,north=next(iter(zones))
    base=({4326:32600,4258:25800,4269:26900,4267:26700,4230:23000}.get(datum)
          if north else 32700 if datum==4326 else None)
    if base is not None and 1<=zone<=60:
        value=base+zone
        ref=spatial_reference(value)
        if ref.IsProjected() and _compatible_datum(ref,datum):
            return value
    return None


_AUTHORITY_CODE=(r"\b(E\s*P\s*S\s*G|E\s*S\s*R\s*I|O\s*G\s*C)\s*"
                 r"(?:(?:CODE|КОД)\b\s*)?[:=#-]*\s*(\d{3,7}|CRS\s*84)\b")


def printed_crs_codes(text):
    """Require a printed authority, never treat a free-standing number as a code."""
    values=set()
    for auth,code in re.findall(_AUTHORITY_CODE,_norm(text)):
        auth,code=auth.replace(" ",""),code.replace(" ","")
        values.add(int(code) if auth=="EPSG" and code.isdigit() else f"{auth}:{code}")
    return values


def legend_reference(text, fallback_datum=None):
    lines=[v for line in text.splitlines() if (v:=_norm(line))]
    legend=" ".join(lines)
    uncertain=(None,"потрібно підтвердити")
    if not legend:
        return None,"не визначено"
    datums=set()
    for pattern,authority in (
        (r"\bWGS[\s_-]*(?:84|1984)\b|\bWORLD GEODETIC SYSTEM[\s_-]*(?:84|1984)\b",4326),(r"\bETRS[\s–‑-]*89\b",4258),
        (r"\bСК[\s_-]*(?:42|1942)\b|\bPULKOVO[\s_-]*1942\b|\bПУЛКОВО[\s_-]*1942\b",4284),
        (r"\bУСК[\s_-]*2000\b|\b(?:UCS|USK)[\s_-]*2000\b",5561),
        (r"\bNAD[\s–‑-]*83\b",4269),(r"\bNAD[\s–‑-]*27\b",4267),
        (r"\bED[\s–‑-]*50\b",4230),
    ):
        if re.search(pattern,legend):
            datums.add(authority)
    found=printed_crs_codes(legend)
    explicit_code=bool(found)
    named=_named(lines)
    if not found:
        found.update(named)
    projected=set()
    geographic=set()
    try:
        for value in found:
            ref=spatial_reference(value)
            if ref.IsProjected():
                projected.add(value)
            else:
                geographic.add(value)
        if len(projected)>1 or len(geographic)>1 or len(datums)>1:
            return uncertain
        datum=next(iter(geographic),None)
        alias=next(iter(datums),None)
        if datum is not None and alias is not None and not _compatible_datum(spatial_reference(datum),alias):
            return uncertain
        datum=datum if datum is not None else alias
        if datum is None:
            datum=fallback_datum
        lambert=re.search(_LAMBERT,legend)
        web=re.search(_WEB,legend)
        utm=re.search(rf"\b{_UTM}\b",legend)
        gauss=re.search(_GK,legend)
        if sum(x is not None for x in (lambert,web,utm,gauss))>1:
            return uncertain
        if projected:
            value=next(iter(projected))
            selected=spatial_reference(value)
            if not _compatible_datum(selected,datum):
                return uncertain
            if found!=named:
                for alt in named:
                    other=spatial_reference(alt)
                    if other.IsProjected() and not selected.IsSame(other):
                        return uncertain
                    if other.IsGeographic() and not selected.CloneGeogCS().IsSameGeogCS(other):
                        return uncertain
            if utm:
                utm_datum=datum
                if utm_datum is None:
                    code=selected.CloneGeogCS().GetAuthorityCode(None)
                    utm_datum=int(code) if code and code.isdigit() else None
                named_zone=_utm(legend,utm_datum)
                if named_zone is not None and not selected.IsSame(spatial_reference(named_zone)):
                    return uncertain
            return value,"визначено"

        if lambert:
            nearby=legend[max(0,lambert.start()-190):lambert.end()+280]
            value=_lambert(nearby,datum)
            return (value,"визначено") if value is not None else uncertain
        if web:
            return (3857,"визначено") if datum in (None,4326) else uncertain
        if utm:
            value=_utm(legend,datum)
            return (value,"визначено") if value is not None else uncertain
        if gauss and datum in (4284,5561):
            zones=re.findall(r"(?:\bZONE|\bЗОНА)\s*[:=]?\s*(\d{1,2})\b",legend)
            if len(set(zones))==1:
                zone=zones[0]
                registry=_by_name()
                names=(f"PULKOVO 1942 / GAUSS-KRUGER ZONE {zone}",f"UCS-2000 / GAUSS-KRUGER ZONE {zone}")
                choices=registry.get(names[int(datum==5561)],set())
                if len(choices)==1:
                    return next(iter(choices)),"визначено"
            return uncertain
    except (RuntimeError,ValueError):
        return uncertain
    if re.search(r"(?:MAP\s+PROJECTION|PROJECTION|ПРОЄКЦІЯ|ПРОЕКЦІЯ)\s*[:=]\s*"
                 r"(?!GEOGRAPHIC\b|ГЕОГРАФІЧНА\b|ДОВГОТА\b|EPSG\b|OGC\b)[\w]",legend):
        return uncertain
    if datum is not None and (geographic or datums):
        declares_geographic=bool(re.search(r"\b(?:PROJECTION|ПРО[ЄЕ]КЦІЯ)\s*[:=]\s*(?:GEOGRAPHIC|ГЕОГРАФІЧНА)\b",legend))
        return datum,"визначено" if geographic and (explicit_code or declares_geographic) else "визначено лише систему підписів"
    return None,"не визначено"
