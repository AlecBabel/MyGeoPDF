"""Select plugin-local runtimes without modifying the user's installation."""
from functools import lru_cache
from importlib.util import find_spec
from pathlib import Path
import os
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


def absolute_executable(value):
    """Return a verified absolute executable path, with no implicit search."""
    if not value or not Path(value).is_absolute():
        raise OSError("An absolute executable path is required.")
    path=Path(value).resolve(strict=True)
    if not path.is_file() or (os.name!="nt" and not os.access(path,os.X_OK)):
        raise OSError("Executable is not available.")
    if os.name=="nt" and path.suffix.lower()!=".exe":
        raise OSError("Expected a Windows executable.")
    return str(Path(value))


def find_on_absolute_path(name):
    """Search only explicit absolute PATH entries, never the working directory."""
    if os.name=="nt":
        name+=".exe"
    for directory in os.environ.get("PATH","").split(os.pathsep):
        candidate=Path(directory.strip('"'))/name
        try:
            return absolute_executable(candidate)
        except (OSError,RuntimeError):
            continue
    return None


def worker_python():
    return absolute_executable(os.environ.get("GEOPDF_WORKER_PYTHON") or sys.executable)


def windows_taskkill():
    import ctypes
    system_dir=ctypes.create_unicode_buffer(32768)
    count=ctypes.windll.kernel32.GetSystemDirectoryW(system_dir,len(system_dir))
    if not 0<count<len(system_dir):
        raise OSError("Could not locate the Windows system directory.")
    return absolute_executable(Path(system_dir.value)/"taskkill.exe")


def absolute_executable(value):
    """Return a verified absolute executable path, with no implicit search."""
    if not value or not Path(value).is_absolute():
        raise OSError("An absolute executable path is required.")
    path=Path(value).resolve(strict=True)
    if not path.is_file() or (os.name!="nt" and not os.access(path,os.X_OK)):
        raise OSError("Executable is not available.")
    if os.name=="nt" and path.suffix.lower()!=".exe":
        raise OSError("Expected a Windows executable.")
    return str(Path(value))


def find_on_absolute_path(name):
    """Search only explicit absolute PATH entries, never the working directory."""
    if os.name=="nt":
        name+=".exe"
    for directory in os.environ.get("PATH","").split(os.pathsep):
        candidate=Path(directory.strip('"'))/name
        try:
            return absolute_executable(candidate)
        except (OSError,RuntimeError):
            continue
    return None


def worker_python():
    return absolute_executable(os.environ.get("GEOPDF_WORKER_PYTHON") or sys.executable)


def windows_taskkill():
    import ctypes
    system_dir=ctypes.create_unicode_buffer(32768)
    count=ctypes.windll.kernel32.GetSystemDirectoryW(system_dir,len(system_dir))
    if not 0<count<len(system_dir):
        raise OSError("Could not locate the Windows system directory.")
    return absolute_executable(Path(system_dir.value)/"taskkill.exe")


def tesseract_executable():
    bundled=ROOT/"Tesseract-OCR"/"tesseract.exe"
    if os.name=="nt" and bundled.is_file():
        return absolute_executable(bundled)
    installed=find_on_absolute_path("tesseract")
        return absolute_executable(bundled)
    installed=find_on_absolute_path("tesseract")
    if installed or os.name!="nt":
        return installed
    # An externally installed engine is often not added to PATH on Windows.
    for key in ("ProgramW6432","ProgramFiles","ProgramFiles(x86)"):
        if directory:=os.environ.get(key):
            candidate=Path(directory)/"Tesseract-OCR"/"tesseract.exe"
            try:
                return absolute_executable(candidate)
            except (OSError,RuntimeError):
                continue
            try:
                return absolute_executable(candidate)
            except (OSError,RuntimeError):
                continue
    return None


@lru_cache(maxsize=1)
def ocr_runtime():
    """Use the offline Windows engine or an independently installed OCR backend."""
    bundled=ROOT/"Tesseract-OCR"/"tesseract.exe"
    if os.name=="nt" and bundled.is_file():
        return absolute_executable(bundled)
        return absolute_executable(bundled)
    if find_spec("tesserocr") is not None:
        try:
            adapter=(worker_python(),str(ROOT/"ocr_adapter.py"))
            adapter=(worker_python(),str(ROOT/"ocr_adapter.py"))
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
    command[0]=absolute_executable(command[0])
    # The verified local OCR runtime receives fixed language-listing arguments.
    proc=subprocess.run(command,cwd=OCR_MODELS,capture_output=True,timeout=4,  # nosec B603
                        creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
    if proc.returncode:
        raise OSError("Не вдалося запустити локальний Tesseract.")
    return set(proc.stdout.decode("utf-8",errors="replace").splitlines())
