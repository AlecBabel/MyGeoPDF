# MyGeoPDF for the QGIS Plugin Directory

MyGeoPDF georeferences PDF maps from latitude and longitude grid labels and exports GeoTIFF. Open a map, select **Read coordinates**, review the grid and CRS, then use **Save GeoTIFF…**.

## Dependencies

Open MyGeoPDF from the toolbar. On launch it checks for PyMuPDF and tesserocr, and names any missing or outdated components before asking to install them. If needed, MyGeoPDF downloads and verifies the official QPIP package, then hands it to the QGIS plugin installer. QPIP prompts to install the Python packages. If setup is cancelled or interrupted, use **Plugins → MyGeoPDF → Set up dependencies…** to retry. MyGeoPDF stays closed when setup is declined, cancelled, or fails. Restart QGIS after a successful setup to load the newly installed packages. The full offline Windows edition does not use this setup.

- **PyMuPDF** is handled by [QPIP](https://plugins.qgis.org/plugins/a00_qpip/) from the plugin's requirements. Approve the installation when QPIP prompts you. Internet access is required for this step. If PyMuPDF is unavailable, MyGeoPDF can display and rasterize PDFs through QGIS's GDAL PDF driver, if present. That mode does not expose the PDF text layer to MyGeoPDF.
- **Tesseract OCR** is installed by QPIP as [tesserocr](https://pypi.org/project/tesserocr/), whose prebuilt wheels include the engine. Approve the QPIP prompt. No separate Tesseract installer is needed where a compatible wheel is available, including 64-bit Windows with Python 3.12. MyGeoPDF can also use an existing Tesseract executable as a fallback. English, Ukrainian, French, German, Italian, and Polish recognition data and their licences are included. Map OCR does not depend on the interface language.
- **GDAL and NumPy** are provided by QGIS.

Automatic grid reading expects geographic coordinates in degrees. RMSE reports fit to grid observations, not absolute positional accuracy.

## Licence

MyGeoPDF is licensed under the GNU General Public License, version 3 (GPL-3.0-only). See [LICENSE](LICENSE). Third-party components retain their respective licences.

## Security scan notes

The QGIS package includes a reviewed detect-secrets baseline for five public
SHA-256 checksums: four OCR model downloads and the pinned QPIP archive. These
values are file integrity data, not credentials. Inline Bandit B603 annotations
apply only to five intentional subprocess calls; each call documents its
executable and inputs. Other Bandit and detect-secrets findings are not
allowlisted.
