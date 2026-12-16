"""Guide first-run dependency setup using QGIS's existing plugin manager."""
from hashlib import sha256
from importlib import invalidate_caches
from importlib.util import find_spec
from importlib import metadata
import re
from pathlib import Path
from tempfile import TemporaryDirectory

QPIP_ID = "a00_qpip"
QPIP_URL = "https://plugins.qgis.org/plugins/a00_qpip/"
QPIP_DOWNLOAD = QPIP_URL + "version/1.7.0/download/"
QPIP_SHA256 = "73669151d4d3c19887b11f4aba155144ba6a90295553727a62745d214b7d9b66"
QPIP_SIZE = 30244
PACKAGE_MINIMUMS = (
    ("pymupdf", "PyMuPDF", (1, 26, 6)),
    ("tesserocr", "tesserocr", (2, 13, 0)),
)


def package_available(module, distribution, minimum):
    try:
        if find_spec(module) is None:
            return False
        version = metadata.version(distribution)
        release = re.match(r"^([0-9]+)(?:\.([0-9]+))?(?:\.([0-9]+))?", version)
        if release is None:
            return False
        value = tuple(int(part or "0") for part in release.groups())
        if value == minimum and re.match(r"^[._-]?(?:a|b|rc|dev)[0-9]", version[release.end():], re.I):
            return False
        return value >= minimum
    except (ImportError, ValueError):
        return False


def missing_packages():
    return tuple(name for module, name, minimum in PACKAGE_MINIMUMS
                 if not package_available(module, name, minimum))


def validate_archive(data):
    return len(data) == QPIP_SIZE and sha256(data).hexdigest() == QPIP_SHA256


def download_qpip(parent, translate):
    """Fetch only the approved archive; never block on a repository refresh."""
    from qgis.PyQt.QtCore import QEventLoop, QTimer, QUrl
    from qgis.PyQt.QtNetwork import QNetworkReply, QNetworkRequest
    from qgis.PyQt.QtWidgets import QProgressDialog
    from qgis.core import QgsNetworkAccessManager
    from qgis.PyQt.QtCore import Qt

    request = QNetworkRequest(QUrl(QPIP_DOWNLOAD))
    request.setAttribute(QNetworkRequest.Attribute.RedirectPolicyAttribute,
                         QNetworkRequest.RedirectPolicy.SameOriginRedirectPolicy)
    reply = QgsNetworkAccessManager.instance().get(request)
    timer = QTimer()
    timer.setSingleShot(True)
    loop = QEventLoop()
    progress = QProgressDialog(translate("Завантаження QPIP…"), translate("Скасувати"), 0, 0, parent)
    progress.setWindowTitle("MyGeoPDF")
    progress.setWindowModality(Qt.WindowModality.WindowModal)
    progress.setMinimumDuration(300)
    progress.canceled.connect(reply.abort)
    timer.timeout.connect(reply.abort)
    reply.downloadProgress.connect(lambda current, total: reply.abort()
                                   if max(current, total) > 256 * 1024 else None)
    reply.finished.connect(loop.quit)
    try:
        timer.start(25_000)
        if not reply.isFinished():
            loop.exec()
        if progress.wasCanceled():
            raise InterruptedError()
        if reply.error() != QNetworkReply.NetworkError.NoError:
            raise OSError(reply.errorString())
        data = bytes(reply.readAll())
        if not validate_archive(data):
            raise ValueError("QPIP download integrity check failed")
        return data
    finally:
        timer.stop()
        progress.reset()
        reply.deleteLater()


def install_qpip(parent, translate):
    from pyplugin_installer import instance

    try:
        data = download_qpip(parent, translate)
    except InterruptedError:
        raise
    except Exception as error:
        raise RuntimeError(f"QPIP download failed: {error}") from error
    with TemporaryDirectory(prefix="mygeopdf-qpip-") as folder:
        path = Path(folder) / "a00_qpip.1.7.0.zip"
        path.write_bytes(data)
        # The native installer saves the selected ZIP directory. Keep the user's
        # previous directory, not our temporary path.
        setting = None
        try:
            from qgis.core import QgsSettingsTree
            setting = QgsSettingsTree.node("plugin-manager").childSetting("last-zip-directory")
            directory = setting.value()
        except (ImportError, AttributeError, RuntimeError, TypeError):
            setting = None
        try:
            if instance().installFromZipFile(str(path)) is False:
                raise RuntimeError("QGIS did not complete installation")
        except Exception as error:
            raise RuntimeError(f"QPIP installation failed: {error}") from error
        finally:
            if setting is not None:
                try:
                    setting.setValue(directory)
                except (RuntimeError, TypeError):
                    pass


def enable_qpip(parent, translate):
    """Find or install QPIP, but only after the caller obtained consent."""
    from qgis import utils
    from qgis.core import QgsSettings
    if not utils.isPluginLoaded(QPIP_ID):
        utils.updateAvailablePlugins()
        if QPIP_ID not in utils.available_plugins:
            install_qpip(parent, translate)
            utils.updateAvailablePlugins()

        if QPIP_ID in utils.available_plugins and not utils.isPluginLoaded(QPIP_ID):
            if utils.loadPlugin(QPIP_ID) and utils.startPlugin(QPIP_ID):
                QgsSettings().setValue("/PythonPlugins/" + QPIP_ID, True)

    plugin = utils.plugins.get(QPIP_ID)
    if not utils.isPluginLoaded(QPIP_ID) or not callable(getattr(plugin, "check", None)):
        raise RuntimeError("QPIP is installed but did not start. See the QGIS Python log for details.")
    return plugin


def setup(parent, translate):
    """Show an opt-in dialog; never silently install plugins or packages."""
    from qgis.PyQt.QtWidgets import QMessageBox
    from .diagnostics import log_error

    missing = missing_packages()
    if not missing:
        return "ready"
    options = QMessageBox.StandardButton
    answer = QMessageBox.question(
        parent, "MyGeoPDF",
        translate("Відсутні або застарілі компоненти:") + " " + ", ".join(missing) + "\n\n"
        + translate("Налаштувати залежності для PDF і OCR? QGIS за потреби встановить QPIP з офіційного каталогу. QPIP окремо запропонує встановити PyMuPDF і tesserocr."),
        options.Yes | options.No, options.Yes,
    )
    if answer != options.Yes:
        return "pending"
    try:
        qpip = enable_qpip(parent, translate)
        try:
            qpip.check()
        except Exception as error:
            raise RuntimeError(f"QPIP could not install the Python packages: {error}") from error
        invalidate_caches()
        from .local_runtime import ocr_runtime
        ocr_runtime.cache_clear()
        remaining = missing_packages()
        if remaining:
            log_error("PDF or OCR dependencies are still missing after setup", warning=True)
            QMessageBox.warning(parent, "MyGeoPDF",
                "Setup did not finish. Still missing or outdated: " + ", ".join(remaining)
                + ".\n\nMyGeoPDF was not opened. Retry from Plugins → MyGeoPDF → Set up dependencies…")
            return "failed"
        return "installed"
    except InterruptedError:
        return "pending"
    except Exception as error:
        log_error("QPIP dependency setup failed", error)
        QMessageBox.warning(
            parent, "MyGeoPDF",
            "Dependency setup failed. MyGeoPDF was not opened."
            + "\n\nStill required: " + ", ".join(missing_packages() or missing)
            + "\n\nDetails: " + (str(error).strip() or type(error).__name__)
            + "\n\nRetry from Plugins → MyGeoPDF → Set up dependencies…",
        )
        return "failed"
