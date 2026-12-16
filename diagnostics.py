"""Local, privacy-preserving diagnostics for MyGeoPDF."""
import logging
from pathlib import Path
import traceback

_LOG = logging.getLogger("MyGeoPDF")
_PLUGIN = Path(__file__).resolve().parent


def log_error(operation, error=None, *, warning=False):
    """Log a fixed description and exception location, never user input."""
    message = operation
    seen = set()
    while error is not None and id(error) not in seen and len(seen) < 4:
        seen.add(id(error))
        locations = []
        for frame, line in traceback.walk_tb(error.__traceback__):
            file = Path(frame.f_code.co_filename)
            if file.parent == _PLUGIN:
                locations.append(f"{file.name}:{line} ({frame.f_code.co_name})")
        message += f" | {type(error).__name__}"
        if locations:
            message += ": " + " → ".join(locations[-4:])
        error = error.__cause__
    try:
        from qgis.core import Qgis, QgsMessageLog
        level = Qgis.MessageLevel.Warning if warning else Qgis.MessageLevel.Critical
        QgsMessageLog.logMessage(message, "MyGeoPDF", level, False)
    except Exception:
        # Diagnostic delivery must not replace the original failure dialog.
        _LOG.log(logging.WARNING if warning else logging.ERROR, "%s", message)
