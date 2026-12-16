"""Compact CRS choices based on document evidence and local export history."""
import json

from qgis.PyQt.QtCore import QSettings

from .georef_export import LAMBERT_31


KEY="MyGeoPDF/crs/exportHistory"
BASIC=(4326,5561,4258,LAMBERT_31)
METRIC_BASIC=(32635,32636,32637,5563,5564,LAMBERT_31)
HISTORY_SIZE=20
DISPLAY_HISTORY=4


def _valid_key(value):
    return ((type(value) is int and 0<value<10**7)
            or (type(value) is str and 0<len(value)<100000))


def _history(settings):
    try:
        data=json.loads(settings.value(KEY,"[]",type=str))
    except (ValueError,TypeError):
        return []
    if not isinstance(data,list):
        return []
    return [(row[0],row[1]) for row in data[:HISTORY_SIZE]
            if isinstance(row,list) and len(row)==2 and _valid_key(row[0])
            and type(row[1]) is int and row[1]>0]


def ranked_crs(detected=None,*,settings=None,metric=False):
    """Document candidate first; actual export frequency, then recency; defaults last."""
    settings=QSettings() if settings is None else settings
    ranking=[]
    def add(code,origin):
        if _valid_key(code) and not any(code==old for old,_ in ranking):
            ranking.append((code,origin))
            return True
        return False
    add(detected,"За написами карти")
    recent=0
    for code,_ in sorted(_history(settings),key=lambda row:-row[1]):
        if add(code,"Збережено в історії експортів"):
            recent+=1
            if recent>=DISPLAY_HISTORY:
                break
    for code in METRIC_BASIC if metric else BASIC:
        add(code,"Базові варіанти")
    return ranking


def remember_crs(code,*,settings=None):
    if not _valid_key(code):
        return
    settings=QSettings() if settings is None else settings
    history=_history(settings)
    count=next((n for previous,n in history if previous==code),0)
    updated=[(code,count+1)]+[(other,n) for other,n in history if other!=code]
    settings.setValue(KEY,json.dumps(updated[:HISTORY_SIZE],ensure_ascii=False))
