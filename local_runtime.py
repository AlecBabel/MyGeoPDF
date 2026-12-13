"""Select plugin-local runtimes without modifying the user's installation."""
from functools import lru_cache
from importlib.util import find_spec
from pathlib import Path
import os
import shutil
import subprocess
import sys


ROOT=Path(__file__).resolve().parent
OCR_MODELS=ROOT/"tessdata"
MAP_OCR_LANGUAGES=("eng","ukr","fra","deu","ita","pol")


def map_ocr_languages(available):
    """Map text is independent of the interface language."""
    return tuple(code for code in MAP_OCR_LANGUAGES if code in available)


def import_pymupdf():
    """Prefer an already available PyMuPDF; let Windows x64 use the bundled wheel files."""
    try:
        import pymupdf
        return pymupdf
    except ModuleNotFoundError as exc:
        if exc.name!="pymupdf":
            raise
    path=ROOT/"vendor"/"win-amd64"
    if os.name!="nt" or sys.maxsize<=2**32 or not (path/"pymupdf"/"__init__.py").is_file():
        raise ImportError("No compatible plugin-local PyMuPDF")
    sys.path.insert(0,str(path))
    try:
        import pymupdf
        return pymupdf
    finally:
        sys.path.remove(str(path))


def tesseract_executable():
    bundled=ROOT/"Tesseract-OCR"/"tesseract.exe"
    if os.name=="nt" and bundled.is_file():
        return str(bundled)
    installed=shutil.which("tesseract")
    if installed or os.name!="nt":
        return installed
    # An externally installed engine is often not added to PATH on Windows.
    for key in ("ProgramW6432","ProgramFiles","ProgramFiles(x86)"):
        if directory:=os.environ.get(key):
            candidate=Path(directory)/"Tesseract-OCR"/"tesseract.exe"
            if candidate.is_file():
                return str(candidate)
    return None


@lru_cache(maxsize=1)
def ocr_runtime():
    """Use the offline Windows engine or an independently installed OCR backend."""
    bundled=ROOT/"Tesseract-OCR"/"tesseract.exe"
    if os.name=="nt" and bundled.is_file():
        return str(bundled)
    if find_spec("tesserocr") is not None:
        python=os.environ.get("GEOPDF_WORKER_PYTHON",sys.executable)
        adapter=(python,str(ROOT/"ocr_adapter.py"))
        try:
            if "eng" in available_ocr_languages(adapter):
                return adapter
        except (OSError,subprocess.TimeoutExpired):
            pass
    return tesseract_executable()


def worker_environment(env, pymupdf):
    """Expose profile-installed native packages to the separate Python process."""
    env=env.copy()
    roots=[]
    spec=find_spec("tesserocr")
    for name,filename in (("pymupdf",getattr(pymupdf,"__file__",None)),
                          ("tesserocr",getattr(spec,"origin",None))):
        if filename:
            package=Path(filename).resolve().parent
            if package.name==name and str(package.parent) not in roots:
                roots.append(str(package.parent))
    if roots:
        if env.get("PYTHONPATH"):
            roots.append(env["PYTHONPATH"])
        env["PYTHONPATH"]=os.pathsep.join(roots)
    return env


def ocr_command(exe,lang,*,psm=11,tsv=False,image=None):
    if isinstance(exe,tuple):
        args=[*exe,"--tessdata-dir",str(OCR_MODELS),"--image",str(image),
              "--lang",lang,"--psm",str(psm)]
        return args+["--tsv"] if tsv else args
    args=[exe,"stdin","stdout","--tessdata-dir",".","-l",lang,"--psm",str(psm)]
    if tsv:
        args.append("tsv")
    return args


def available_ocr_languages(exe):
    command=[*exe,"--tessdata-dir",str(OCR_MODELS),"--list-langs"] if isinstance(exe,tuple) else [
        exe,"--tessdata-dir",".","--list-langs"]
    proc=subprocess.run(command,cwd=OCR_MODELS,capture_output=True,timeout=4,
                        creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
    if proc.returncode:
        raise OSError("Не вдалося запустити локальний Tesseract.")
    return set(proc.stdout.decode("utf-8",errors="replace").splitlines())
