"""Select plugin-local runtimes without modifying the user's installation."""
from pathlib import Path
import os
import shutil
import subprocess
import sys


ROOT=Path(__file__).resolve().parent
OCR_MODELS=ROOT/"tessdata"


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
    return shutil.which("tesseract")


def ocr_command(exe,lang,*,psm=11,tsv=False):
    args=[exe,"stdin","stdout","--tessdata-dir",".","-l",lang,"--psm",str(psm)]
    if tsv:
        args.append("tsv")
    return args


def available_ocr_languages(exe):
    proc=subprocess.run([exe,"--tessdata-dir",".","--list-langs"],
                        cwd=OCR_MODELS,capture_output=True,timeout=4,
                        creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
    if proc.returncode:
        raise OSError("Не вдалося запустити локальний Tesseract.")
    return set(proc.stdout.decode("utf-8",errors="replace").splitlines())
