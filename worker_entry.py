import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parent.parent))
from mygeopdf.auto_grid import _grid_worker
if __name__ == "__main__":
    if len(sys.argv) not in (4,5) or sys.argv[1] != "--read-worker":
        raise SystemExit(2)
    _grid_worker(sys.argv[2],sys.argv[3],raster_only=len(sys.argv)==5 and sys.argv[4]=="--raster")
