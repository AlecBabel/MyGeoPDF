import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parent.parent))
from mygeopdf.auto_grid import _grid_worker
if __name__ == "__main__":
    if len(sys.argv) not in (4,5,6) or sys.argv[1] != "--read-worker":
        raise SystemExit(2)
    options=sys.argv[4:]
    modes=[arg for arg in options if arg in ("--raster","--alternative")]
    contexts=[arg.split("=",1)[1] for arg in options if arg.startswith("--mgrs-square=")]
    if len(modes)>1 or len(contexts)>1 or len(options)!=len(modes)+len(contexts):
        raise SystemExit(2)
    _grid_worker(sys.argv[2],sys.argv[3],raster_only="--raster" in modes,
                 alternative="--alternative" in modes,
                 mgrs_context=contexts[0] if contexts else None)
