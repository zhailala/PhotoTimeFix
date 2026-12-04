# PhotoTimeFix

[English](README.md) | **简体中文**

一款基于 Windows 的照片/视频拍摄时间修复桌面工具（[`照片视频拍摄时间修复.pyw`](照片视频拍摄时间修复.pyw)）。用于扫描 NAS 或本地素材库中缺少内部拍摄时间的文件，在不重新编码或改动像素的前提下补全标准内部元数据（`EXIF` / `QuickTime` / `XMP`），从而修复 **Google Photos**、绿联相册、MT Photos 与 Windows 的时间线排序问题。

---

## 界面预览

![PhotoTimeFix 界面预览](assets/screenshot.png)

---

## 核心功能

- **修复相册时间线错乱**：识别缺少主拍摄时间（如图片 `EXIF:DateTimeOriginal`、视频 `QuickTime:CreateDate`）的文件，避免上传 Google Photos 或复制到新盘后被归类到下载/复制当天。
- **无损元数据写入与回读校验**：调用 **ExifTool**（`>= 12.40`）仅写入标准元数据，不旋转、不压缩、不重编码画面，并在写入后逐字段回读校验。
- **高优先级智能推算**：优先从精确文件名、内部次时间标签（`XMP`、`PNG:CreationTime`、`Keys:CreationDate` 等）及实况照片配对中恢复时间，目录日期和文件系统时间仅作兜底与置信度参考。
- **可选同步修改时间**：支持仅写元数据，或同时同步 Windows 文件“修改时间”。
- **安全扫描防护**：自动跳过 `@eaDir`、`#recycle`、`@Recycle` 及 macOS `._*` 隐藏文件；写入前检测文件大小与时间戳变化防止误覆盖；RAW 格式默认不自动勾选。
- **可选缩略图预览**：安装 `Pillow` 后可在软件内直接预览图片。

---

## 仓库目录结构

```text
PhotoTimeFix/
├── assets/
│   └── screenshot.png                    # 软件界面截图
├── 照片视频拍摄时间修复.pyw              # Windows Tkinter 图形界面主程序
├── 使用说明.md                           # 详细操作手册（中文）
├── 开发测试/
│   └── test_照片视频拍摄时间修复.py       # 自动化回归测试套件
├── LICENSE                               # MIT 开源协议
├── README.md                             # 项目说明文档（英文）
└── README_zh.md                          # 项目说明文档（简体中文）
```

---

## 运行环境

- **操作系统**：Windows 10 / 11
- **Python**：Python 3.10 及以上（需包含 `tkinter`）
- **可选依赖**：`Pillow`（用于界面内图片预览）
- **外部工具（必需）**：**[ExifTool](https://exiftool.org/) `>= 12.40`**
  - 将 `exiftool.exe`（及随附的 `exiftool_files/` 文件夹）放在程序同目录、系统 `PATH`，或在软件顶部点击 **“设置 ExifTool...”** 手动指定。

---

## 快速开始

1. 下载或克隆本仓库，并准备好 **[ExifTool](https://exiftool.org/)**（`>= 12.40`）。
2. 双击 [`照片视频拍摄时间修复.pyw`](照片视频拍摄时间修复.pyw) 启动，或执行：
   ```powershell
   python 照片视频拍摄时间修复.pyw
   ```
3. 首次使用建议先从 20～50 个代表性文件组成的小测试目录开始（详见 [`使用说明.md`](使用说明.md)），核对置信度与写入结果后再批量处理正式库。
4. **（可选）运行自动化测试**：
   ```powershell
   python -B -m unittest -v ".\开发测试\test_照片视频拍摄时间修复.py"
   ```

---

## ⚠️ 风险提示

- 本工具直接修改文件元数据且**不会自动创建原文件备份**，正式处理珍贵素材前请自行留存备份。
- 已上传到 **Google Photos** 且日期错误的历史照片，修改本地元数据不会自动回溯云端记录，需在云端改日期或删后重传。

---

## 关联项目

- **[AlbumArchive](https://github.com/zhailala/AlbumArchive)** — 整理 NAS 原始素材、合成 iPhone 实况照片并无损切分超限视频，为 Google Photos 上传做准备。
- **[PixelMount](https://github.com/zhailala/PixelMount)** — 将外接 `ext4` SSD 挂载到 Google Pixel 1 / Pixel XL 实现原画质无限备份。

---

## 开源协议

本项目采用 [MIT License](LICENSE) 开源。
