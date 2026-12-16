"""Bounded JSON exchange between the grid worker and its supervisor."""
import json
import math
from numbers import Real

_MAX_BYTES = 16 * 1024 * 1024
_AXES = {"x", "y"}
_TEXT = {"mode", "warning"}
_AXIAL = {"pairs", "unsigned", "geometry", "anchors"}
_FIELDS = _TEXT | _AXIAL | {"width", "height", "frame", "legend_crs", "measured_points"}


def _number(value):
    if isinstance(value, bool) or not isinstance(value, Real):
        raise ValueError("Expected a real number")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError("Non-finite coordinate")
    return result


def _numbers(items, length=None):
    if not isinstance(items, (tuple, list)) or (length is not None and len(items) != length):
        raise ValueError("Invalid coordinate array")
    return tuple(_number(value) for value in items)


def _records(items, key, value):
    if not isinstance(items, (tuple, list)):
        raise ValueError("Expected a list of records")
    result = {}
    for row in items:
        if not isinstance(row, (tuple, list)) or len(row) != 2:
            raise ValueError("Invalid worker record")
        position = key(row[0])
        if position in result:
            raise ValueError("Duplicate position")
        result[position] = value(row[1])
    return result


def _decode_grid(data):
    if not isinstance(data, dict) or set(data)-{"coordinate_mode","mgrs_epsg","edge_captions","paired_edge_offsets"} != _FIELDS:
        raise ValueError("Invalid grid schema")
    result = {}
    if "coordinate_mode" in data:
        if data["coordinate_mode"] not in ("degrees","metres"):
            raise ValueError("Invalid grid coordinate mode")
        result["coordinate_mode"]=data["coordinate_mode"]
    if "mgrs_epsg" in data:
        epsg=data["mgrs_epsg"]
        if type(epsg) is not int or not (32601<=epsg<=32660 or 32701<=epsg<=32760):
            raise ValueError("Invalid MGRS zone")
        if result.get("coordinate_mode")!="metres":
            raise ValueError("MGRS requires the metric mode")
        result["mgrs_epsg"]=epsg
    if "edge_captions" in data:
        rows=data["edge_captions"]
        if not isinstance(rows,list) or len(rows)>2048:
            raise ValueError("Invalid edge captions")
        result["edge_captions"]=[]
        for row in rows:
            if (not isinstance(row,(list,tuple)) or len(row)!=4 or row[0] not in ("x","y")
                    or type(row[2]) is not int or row[2] not in (0,1)
                    or type(row[3]) is not str or not 0<len(row[3])<=96
                    or not row[3].isprintable()):
                raise ValueError("Invalid edge caption record")
            result["edge_captions"].append((row[0],_number(row[1]),row[2],row[3]))
    for field in _TEXT:
        if not isinstance(data[field], str):
            raise ValueError("Invalid text field")
        result[field] = data[field]
    for field in ("width", "height"):
        result[field] = _number(data[field])
        if result[field] <= 0:
            raise ValueError("Invalid page size")
    result["frame"] = _numbers(data["frame"], 4)
    legend = data["legend_crs"]
    if (not isinstance(legend, (tuple, list)) or len(legend) != 3
            or (legend[0] is not None and type(legend[0]) not in (int, str))
            or not all(isinstance(s, str) for s in legend[1:])):
        raise ValueError("Invalid legend reference")
    result["legend_crs"] = tuple(legend)
    result["measured_points"] = _records(data["measured_points"],
                                         lambda position: _numbers(position, 2),
                                         lambda position: _numbers(position, 2))
    for field in _AXIAL | ({"paired_edge_offsets"} & data.keys()):
        axes = data[field]
        if field == "geometry" and axes is None:
            result[field] = None
            continue
        if not isinstance(axes, dict) or set(axes) != _AXES:
            raise ValueError("Invalid coordinate axes")
        convert = (lambda values: list(_numbers(values))) if field in {"pairs", "unsigned"} else (
            lambda values: _numbers(values, 2))
        result[field] = {axis: _records(records, _number, convert) for axis, records in axes.items()}
    return result


def _encode_grid(data):
    result = dict(data)
    for field in ("width", "height"):
        result[field] = _number(data[field])
    result["frame"] = _numbers(data["frame"], 4)
    result["measured_points"] = [(_numbers(key, 2), _numbers(value, 2))
                                 for key, value in data["measured_points"].items()]
    for field in _AXIAL | ({"paired_edge_offsets"} & data.keys()):
        axes = data[field]
        if axes is not None:
            result[field] = {axis: [(_number(key), _numbers(value)) for key, value in records.items()]
                             for axis, records in axes.items()}
    return result


def write_result(path, value, *, grid=False):
    payload = json.dumps(_encode_grid(value) if grid else value,
                         ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    if len(payload) > _MAX_BYTES:
        raise ValueError("Grid worker result exceeds the size limit.")
    temporary = path.with_suffix(".tmp")
    temporary.write_bytes(payload)
    temporary.replace(path)


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON field")
    return result


def read_result(path, *, grid=False):
    try:
        with path.open("rb") as stream:
            payload = stream.read(_MAX_BYTES + 1)
        if len(payload) > _MAX_BYTES:
            raise ValueError("Oversized result")
        value = json.loads(payload.decode("utf-8"), object_pairs_hook=_unique_object)
        if grid:
            return _decode_grid(value)
        if not isinstance(value, str):
            raise ValueError("Invalid error message")
        return value
    except (ValueError, OSError, RecursionError, OverflowError) as error:
        raise ValueError("Invalid or unreadable grid worker result.") from error
