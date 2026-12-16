# MyGeoPDF for the QGIS Plugin Directory

MyGeoPDF georeferences PDF maps from latitude and longitude grid labels and exports GeoTIFF. Open a map, select **Read coordinates**, review the grid and CRS, then use **Save GeoTIFF…**.

The **Read coordinates** button changes to **Read again** after the first attempt on that map. If the first reading misses labels, use the same button to retry. This pass detects the grid in the rendered map and starts OCR with larger edge strips and tries 0°, 90°, 180°, and 270° around the frame. OCR uses the six included language models regardless of the interface language. CRS detection also checks rotated legends when the initial reading is inconclusive. Cancellation, failure, or declining the proposed replacement keeps the current review and edits.

The **Control points** tab lists detected, estimated and manual points. Select a row to locate its marker on the map. Both tables can be scrolled.

Use **Manual points** to start without OCR, or **Add point** in the grid review. Click **Add point**, then click the map. Enter the known coordinates in the dialog; if no CRS is selected, choose it there. Points can be edited, dragged or deleted. At least three non-collinear points are needed for an affine fit; start with four or more well-distributed points for an independent check. **Manual points only** keeps the automatic grid visible but excludes it from the fit.

In the coordinate review, choose **MGRS** to read grid labels with a known zone and 100 km square. If the zone is already confirmed, the selection shows the underlying WGS 84 / UTM CRS. A pending MGRS selection cannot be exported without a confirmed CRS.

For troubleshooting, open **View → Panels → Log Messages** in QGIS and select **MyGeoPDF**. Error entries include the failed operation and, where available, the exception type and plugin source location. They do not include PDF names, file paths, or coordinate values.

## Dependencies

Open MyGeoPDF from the toolbar. On launch it checks for PyMuPDF and tesserocr, and names any missing or outdated components before asking to install them. If needed, MyGeoPDF downloads and verifies the official QPIP package, then hands it to the QGIS plugin installer. QPIP prompts to install the Python packages. If setup is cancelled or interrupted, use **Plugins → MyGeoPDF → Set up dependencies…** to retry. MyGeoPDF stays closed when setup is declined, cancelled, or fails. Restart QGIS after a successful setup to load the newly installed packages. The full offline Windows edition does not use this setup.

- **PyMuPDF** is handled by [QPIP](https://plugins.qgis.org/plugins/a00_qpip/) from the plugin's requirements. Approve the installation when QPIP prompts you. Internet access is required for this step. If PyMuPDF is unavailable, MyGeoPDF can display and rasterize PDFs through QGIS's GDAL PDF driver, if present. That mode does not expose the PDF text layer to MyGeoPDF.
- **Tesseract OCR** is installed by QPIP as [tesserocr](https://pypi.org/project/tesserocr/), whose prebuilt wheels include the engine. Approve the QPIP prompt. No separate Tesseract installer is needed where a compatible wheel is available, including 64-bit Windows with Python 3.12. MyGeoPDF can also use an existing Tesseract executable as a fallback. English, Ukrainian, French, German, Italian, and Polish recognition data and their licences are included. Map OCR does not depend on the interface language.
- **GDAL and NumPy** are provided by QGIS.

Grid labels can be geographic coordinates in degrees or full eastings and northings in metres. A metric grid needs a projected CRS in metres, identified from the map or selected in the QGIS CRS catalog. WGS 84 MGRS in one UTM zone is supported, including full labels at grid crossings. The **MGRS square…** button appears beside the CRS catalog only for WGS 84 / UTM. Use it to enter the 100 km square if the map does not print it together with the zone; the entered square must agree with the selected zone and hemisphere. Abbreviated ticks also work when unambiguous full labels establish the grid scale. Two-digit kilometre ticks and longer metre suffixes are supported; polar UPS, legacy datums for MGRS and automatic georeferencing across MGRS zones are not. If both grids have enough labels, the geographic grid is preferred. MyGeoPDF also reads labels inside the map from vector text or OCR, where the labels can be matched to detected grid lines and form a consistent sequence. An interior reading does not replace an existing edge reading. Cropped or slanted grids can show traced intersections for review even when there are too few lines for automatic export. RMSE reports fit to grid observations, not absolute positional accuracy.

## Licence

MyGeoPDF is licensed under the GNU General Public License, version 3 (GPL-3.0-only). See [LICENSE](LICENSE). Third-party components retain their respective licences.

## Security scan notes

The QGIS package includes a reviewed detect-secrets baseline for five public
SHA-256 checksums: four OCR model downloads and the pinned QPIP archive. These
values are file integrity data, not credentials. Inline Bandit B603 annotations
apply only to five intentional subprocess calls; each call documents its
executable and inputs. Other Bandit and detect-secrets findings are not
allowlisted.
