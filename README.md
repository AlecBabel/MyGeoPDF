# MyGeoPDF

MyGeoPDF is a QGIS plugin that georeferences vector and scanned PDF maps from their latitude and longitude grid labels. It reads embedded text when available and uses local OCR for scans. It can identify the coordinate reference system (CRS) from the map legend or other annotations when the information is unambiguous.

## Install

This package targets **QGIS 4.0.3 on Windows x64** with QGIS's bundled Python 3.12. In the QGIS Plugin Manager, choose **Install from ZIP** and select `MyGeoPDF-0.1.12.zip` without extracting it. Open MyGeoPDF from the QGIS toolbar.

## Quick start

1. Open a PDF and click **Read coordinates**.
2. Review the CRS and grid labels. Correct coordinates in the table or drag control points on the map. If the CRS is uncertain, select it manually.
3. If needed, crop to the map frame or make selected legend areas transparent. The source PDF is unchanged.
4. Click **Save GeoTIFF…**. In the results window, add the saved raster to the QGIS project, open the file or its folder, or open another map. The GeoTIFF records the plugin name and version in its `Software` tag.

The interface follows the system language on first launch, falling back to English. Use the selector in the upper-right corner to switch between English, Ukrainian, French, German, Italian, and Polish.

## Limits and verification

Automatic grid reading requires readable geographic coordinates in degrees; grids labelled only in metres are not supported. The reported RMSE measures how well the grid observations fit the model, not absolute positional accuracy. If PyMuPDF is unavailable, a compatible GDAL PDF driver can be used at 200 DPI.

Recognition and export were tested on synthetic PDFs on Linux. This package has not been run in QGIS 4.0.3 on Windows.

## Bundled dependencies

The Windows package includes Tesseract 5.5.5 with English and Ukrainian OCR data, plus PyMuPDF 1.26.6. It uses GDAL and NumPy from QGIS and does not install or download packages at runtime. See [OCR sources and checksums](Tesseract-OCR/runtime-sources.json), [PyMuPDF provenance](vendor/pymupdf-provenance.json), and [third-party licences](licenses/).
