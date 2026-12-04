# PhotoTimeFix

**English** | [简体中文](README_zh.md)

A Windows desktop GUI tool ([`照片视频拍摄时间修复.pyw`](照片视频拍摄时间修复.pyw)) for scanning NAS/local photo and video libraries, recovering missing capture timestamps, and writing standard internal metadata (`EXIF` / `QuickTime` / `XMP`) without re-encoding or altering pixels—fixing timeline sorting in **Google Photos**, UGREEN Photos, MT Photos, and Windows.

> **Note:** The desktop GUI interface and documentation in [`使用说明.md`](使用说明.md) are currently in Simplified Chinese.

---

## Screenshot

![PhotoTimeFix Screenshot](assets/screenshot.png)

---

## Key Features

- **Google Photos & NAS Timeline Repair**: Identifies photos and videos that lack primary internal capture timestamps (e.g., `EXIF:DateTimeOriginal` or `QuickTime:CreateDate`) and would otherwise be sorted by download/copy date.
- **Non-Destructive Metadata Writes**: Uses **ExifTool** (`>= 12.40`) to write internal metadata only—never rotates, compresses, or re-encodes media files, and reads back tags field-by-field to verify success.
- **Priority Timestamp Recovery**: Recovers capture time in priority order from exact filename patterns, secondary internal metadata tags (`XMP`, `PNG:CreationTime`, `Keys:CreationDate`, etc.), and Live Photo pairings, treating folder dates and filesystem timestamps only as fallback or reference clues with confidence levels.
- **Optional File Modified Time Sync**: Optionally syncs Windows file modification timestamps alongside internal metadata.
- **Safe Scanning & Edge-Case Protection**: Automatically skips NAS system directories (`@eaDir`, `#recycle`, `@Recycle`) and macOS `._*` sidecar files; blocks writes if a file changes on disk between scan and write; leaves sensitive RAW formats unchecked by default.
- **Optional Thumbnail Preview**: Uses `Pillow` when installed to preview images directly inside the GUI.

---

## Repository Structure

```text
PhotoTimeFix/
├── assets/
│   └── screenshot.png                    # Application UI screenshot
├── 照片视频拍摄时间修复.pyw              # Windows Tkinter GUI application
├── 使用说明.md                           # Detailed user manual (Simplified Chinese)
├── 开发测试/
│   └── test_照片视频拍摄时间修复.py       # Automated regression test suite
├── LICENSE                               # MIT License
├── README.md                             # Project documentation (English)
└── README_zh.md                          # Project documentation (Simplified Chinese)
```

---

## Requirements

- **OS**: Windows 10 / 11
- **Python**: Python 3.10+ with `tkinter`
- **Optional Python package**: `Pillow` (for in-app image thumbnail previews)
- **External Tool (Required)**: **[ExifTool](https://exiftool.org/) `>= 12.40`**
  - Place `exiftool.exe` (together with `exiftool_files/` if using the Windows standalone package) next to `照片视频拍摄时间修复.pyw`, on system `PATH`, or select it anytime via the **"设置 ExifTool..."** button inside the app.

---

## Quick Start

1. Download or clone this repository and install **[ExifTool](https://exiftool.org/)** (`>= 12.40`).
2. Launch [`照片视频拍摄时间修复.pyw`](照片视频拍摄时间修复.pyw) by double-clicking it or running:
   ```powershell
   python 照片视频拍摄时间修复.pyw
   ```
3. Select a small test folder (20–50 sample files) first, click **扫描识别** (Scan), inspect the inferred timestamps and confidence levels, and verify the written metadata before batch-processing a full library.
4. *(Optional)* Run the automated test suite:
   ```powershell
   python -B -m unittest -v ".\开发测试\test_照片视频拍摄时间修复.py"
   ```

---

## ⚠️ Safety & Disclaimer

- This tool modifies file metadata **in place** and does not automatically create backup copies. Always keep a backup of important photos and videos and validate on a test copy first.
- For files already uploaded to **Google Photos** with wrong dates, fixing local metadata only affects new uploads; existing cloud items must be corrected in Google Photos or re-uploaded.

---

## Related Projects

- **[AlbumArchive](https://github.com/zhailala/AlbumArchive)** — Organize NAS media libraries, merge iPhone Live Photos, and split oversized videos for Google Photos upload.
- **[PixelMount](https://github.com/zhailala/PixelMount)** — Mount an external `ext4` SSD onto Google Pixel 1 / Pixel XL for original-quality Google Photos backup.

---

## License

This project is licensed under the [MIT License](LICENSE).
