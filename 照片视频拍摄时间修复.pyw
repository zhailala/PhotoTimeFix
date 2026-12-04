# -*- coding: utf-8 -*-
"""
照片/视频拍摄时间修复工具
========================
功能：
  1. 选择 NAS 的 SMB 挂载目录（或任意本地目录）
  2. 递归扫描其中的图片 / 视频，识别出"只有文件系统时间戳、缺少 EXIF 拍摄时间"的文件
  3. 优先采用精确文件名、XMP/PNG/Keys/Media 次时间；文件系统时间仅作人工确认线索
  4. 写入文件内部元数据（图片写 EXIF/XMP，视频写 QuickTime/Keys/XMP）
  5. 可选保留或同步文件修改时间，供 Windows 复制和 Google Photos 上传使用

依赖：exiftool（自动定位同目录 / D:\\ExifToolGUI\\exiftool.exe / 系统 PATH）
"""

import os
import re
import io
import sys
import csv
import json
import stat
import time
import base64
import bisect
import shutil
import tempfile
import threading
import queue
import datetime
import subprocess
import traceback
from pathlib import Path

try:
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox
    TK_AVAILABLE = True
except Exception:
    TK_AVAILABLE = False

try:
    from PIL import Image, ImageOps, ImageTk
    PIL_AVAILABLE = True
except Exception:
    Image = ImageOps = ImageTk = None
    PIL_AVAILABLE = False


# ---------------------------------------------------------------------------
# 文件类型
# ---------------------------------------------------------------------------
# 图片：仅保留 exiftool「可写入」清单内的格式（依据 -listwf 实测）
# 注意：BMP 不在 exiftool 可写清单内（只能读），已排除，避免写入必然报错。
# GIF / AVIF / WEBP 均在可写清单内，保留。
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".heic", ".heif", ".tif", ".tiff",
              ".webp", ".gif", ".dng", ".cr2", ".nef", ".arw", ".avif"}

# RAW 格式默认不自动勾选：ExifTool 可以写，但厂商 MakerNotes/预览/校验和
# 比普通 JPG 更敏感，且程序没有自动备份。用户仍需手动勾选确认。
RAW_EXTS = {".dng", ".cr2", ".nef", ".arw"}

# 视频：仅保留 exiftool 官方「可写入」的容器格式（依据 -listwf 实测）
# MP4 / MOV / M4V / 3GP / 3G2 / QT 可写；AVI/MKV/FLV/WEBM/MTS/M2TS/WMV/MPG/MPEG
# 均不在 exiftool 可写清单内，写入必然报错，故不纳入扫描范围。
VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".3gp", ".3g2", ".qt"}

# 视频类扩展名（含不可写的，仅用于类型判定，不参与扫描）
_ALL_VIDEO_EXTS = VIDEO_EXTS | {".avi", ".mkv", ".flv", ".webm", ".mts",
                                ".m2ts", ".wmv", ".mpg", ".mpeg"}

# exiftool 读取字段
# -FileSize# 末尾的 # 表示输出纯数字字节数（否则返回 "150 kB" 字符串，int() 会失败）
# CreationDate / MediaCreateDate / TrackCreateDate 用于覆盖只写这些标签的视频
READ_TAGS = [
    "-FileName", "-Directory", "-FileTypeExtension", "-FileSize#",
    "-EXIF:DateTimeOriginal", "-EXIF:CreateDate", "-EXIF:ModifyDate",
    "-XMP-exif:DateTimeOriginal", "-XMP-xmp:CreateDate",
    "-XMP-xmp:ModifyDate", "-XMP-photoshop:DateCreated",
    "-PNG:CreationTime", "-QuickTime:CreateDate", "-QuickTime:ModifyDate",
    "-Keys:CreationDate", "-UserData:DateTimeOriginal",
    "-MediaCreateDate", "-TrackCreateDate",
    "-ContentIdentifier",
    "-FileCreateDate", "-FileModifyDate", "-Warning", "-Error",
]

# 文件系统时间的保守下限（用于剔除 1970/1980/1990 等明显被污染的坏值）
# 注意：这个下限只适用于文件系统时间，不能用于真实的 EXIF/XMP/QuickTime。
MIN_REASONABLE_YEAR = 1991
# 老照片/扫描件/目录年份/手动指定的合理年份下限
MIN_ARCHIVE_YEAR = 1900
# QuickTime 容器时间起点为 1904-01-01（且当天用作默认空值），视频最早可写 1904-01-02
MIN_VIDEO_DATETIME = datetime.datetime(1904, 1, 2, 0, 0, 0)

# 容器/系统/解压软件常见的“默认坏值”。
# 不能再用“1991 年以前全部拒绝”的一刀切：1985、1990 的真实老照片/老视频
# 内部时间会被误判成坏值，进而被文件系统时间覆盖。
# 这里只排除明确到具体日期的默认值；1980/1990 的默认值通常正好是 00:00:00，
# 因此允许这两天的其他时刻，避免误伤真实照片。
BAD_DEFAULT_TIMES = {
    datetime.datetime(1904, 1, 1, 0, 0, 0),   # QuickTime 纪元空值
    datetime.datetime(1970, 1, 1, 0, 0, 0),   # Unix 纪元空值
    datetime.datetime(1970, 1, 1, 8, 0, 0),   # UTC+8 下的 Unix 纪元
    datetime.datetime(1980, 1, 1, 0, 0, 0),   # 老系统/解压软件默认值
    datetime.datetime(1980, 1, 1, 8, 0, 0),   # 同上，按 UTC 写入后被换算到 +08
    datetime.datetime(1990, 1, 1, 0, 0, 0),   # 解压软件默认值
    datetime.datetime(1990, 1, 1, 8, 0, 0),   # 同上，按 UTC 写入后被换算到 +08
}
BAD_DEFAULT_DATES = {
    datetime.date(1904, 1, 1),
    datetime.date(1970, 1, 1),
}

# 扫描时跳过的系统/隐藏目录：
#   群晖 @eaDir（缩略图）、#recycle / #snapshot（回收站/快照）
#   威联通/极空间 @Recycle / @Transcode（回收站/转码缓存）
#   Windows $RECYCLE.BIN / System Volume Information
#   以 . 开头的目录（.thumbnail / .SynologyWorkingDirectory 等各类缓存）
# 大小写不敏感比较，防止 #RECYCLE 之类的变体漏网
IGNORE_DIRS = {"$recycle.bin", "system volume information", "@eadir",
               "#recycle", "#snapshot", "@recycle", "@transcode",
               ".@__thumb", "@recently-snapshot", "zspace_thumbnail"}


def _detect_tz_str():
    """取本机当前时区偏移，格式 +08:00"""
    try:
        off = datetime.datetime.now().astimezone().strftime("%z")
        if len(off) == 5:
            return f"{off[:3]}:{off[3:]}"
    except Exception:
        pass
    return "+08:00"


# 本机时区偏移（用于 EXIF OffsetTime / XMP / Keys:CreationDate 的时区标注）
LOCAL_TZ_STR = _detect_tz_str()


def _tz_offset_seconds(tz_str):
    """把 +08:00 / -0500 解析成秒数；解析失败返回 0。"""
    m = re.fullmatch(r'([+-])(\d{2}):?(\d{2})', tz_str or "")
    if not m:
        return 0
    seconds = int(m.group(2)) * 3600 + int(m.group(3)) * 60
    return -seconds if m.group(1) == '-' else seconds


def _local_tz_str_for(dt):
    """按目标日期计算本地时区偏移，兼容历史夏令时。

    LOCAL_TZ_STR 是程序启动时的偏移；对 1986-1991 中国夏令时或欧美 DST
    的老照片，写入偏移必须按照片日期计算，才能和回读时的 .astimezone() 一致。
    """
    try:
        off = dt.astimezone().strftime("%z")
        if len(off) == 5:
            return f"{off[:3]}:{off[3:]}"
    except (OSError, OverflowError, ValueError):
        pass
    return LOCAL_TZ_STR


# ---------------------------------------------------------------------------
# exiftool 定位与设置持久化
# ---------------------------------------------------------------------------
def _script_dir():
    """返回主程序所在目录。"""
    try:
        return Path(__file__).resolve().parent
    except Exception:
        pass
    try:
        return Path(sys.argv[0]).resolve().parent
    except Exception:
        return Path.cwd()


def _default_config_path():
    """默认配置文件路径：存放在用户本地配置目录，不污染主程序或照片目录。"""
    appdata = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
    if appdata:
        return os.path.join(appdata, "NASPhotoTimeFix", "settings.json")
    return str(_script_dir() / ".exiftool_settings.json")


DEFAULT_CONFIG_PATH = _default_config_path()
CONFIG_PATH = DEFAULT_CONFIG_PATH
FALLBACK_CONFIG_PATH = str(_script_dir() / ".exiftool_settings.json")
_ACTIVE_CONFIG_PATH = None
MAX_RECENT_DIRS = 10


def _default_log_dir():
    """默认修改历史日志目录：存放在用户本地配置目录，不污染主程序或照片目录。"""
    appdata = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
    if appdata:
        return os.path.join(appdata, "NASPhotoTimeFix", "logs")
    return str(_script_dir() / ".logs")


DEFAULT_LOG_DIR = _default_log_dir()
LOG_DIR = DEFAULT_LOG_DIR

# 实际使用的 ExifTool 路径、版本与来源（find_exiftool / set_custom_exiftool 填充）
EXIFTOOL = None
EXIFTOOL_VERSION = ""
EXIFTOOL_SOURCE = ""          # "手动指定" 或 "自动检测"
_INVALID_SAVED_EXIFTOOL = ""  # 记录启动时已失效的旧保存路径，供界面提示


def get_active_config_path():
    """返回当前实际生效的配置文件路径。"""
    if CONFIG_PATH != DEFAULT_CONFIG_PATH:
        if _ACTIVE_CONFIG_PATH and _ACTIVE_CONFIG_PATH == CONFIG_PATH:
            return _ACTIVE_CONFIG_PATH
        return CONFIG_PATH
    return _ACTIVE_CONFIG_PATH or CONFIG_PATH


def load_settings():
    """读取已保存的用户配置，不存在或损坏时返回空字典。"""
    global _ACTIVE_CONFIG_PATH
    candidates = [CONFIG_PATH]
    if CONFIG_PATH == DEFAULT_CONFIG_PATH and FALLBACK_CONFIG_PATH not in candidates:
        candidates.append(FALLBACK_CONFIG_PATH)
    for path in candidates:
        if not path or not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                _ACTIVE_CONFIG_PATH = path
                return data
        except Exception:
            continue
    return {}


def save_settings(data):
    """保存用户配置，返回实际写入的配置文件路径；失败返回 None。"""
    global _ACTIVE_CONFIG_PATH
    candidates = [CONFIG_PATH]
    if CONFIG_PATH == DEFAULT_CONFIG_PATH and FALLBACK_CONFIG_PATH not in candidates:
        candidates.append(FALLBACK_CONFIG_PATH)
    for path in candidates:
        if not path:
            continue
        try:
            parent = os.path.dirname(os.path.abspath(path))
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            _ACTIVE_CONFIG_PATH = path
            return path
        except (OSError, ValueError):
            continue
    return None


def get_recent_dirs():
    """读取最近扫描过的目录列表（最多保留 MAX_RECENT_DIRS 条）。"""
    raw = load_settings().get("recent_dirs")
    if not isinstance(raw, list):
        return []
    out = []
    seen = set()
    for item in raw:
        p = str(item or "").strip()
        if not p:
            continue
        norm_p = os.path.normpath(p)
        key = os.path.normcase(norm_p)
        if key in seen:
            continue
        seen.add(key)
        out.append(norm_p)
        if len(out) >= MAX_RECENT_DIRS:
            break
    return out


def record_recent_dir(dir_path):
    """把目录记录到最近使用列表首位，去重并限制最多 MAX_RECENT_DIRS 条。"""
    raw_p = str(dir_path or "").strip()
    if not raw_p:
        return get_recent_dirs()
    norm_p = os.path.normpath(raw_p)
    target_key = os.path.normcase(norm_p)
    settings = load_settings()
    prev = settings.get("recent_dirs") if isinstance(settings.get("recent_dirs"), list) else []
    merged = [norm_p]
    seen = {target_key}
    for item in prev:
        p = str(item or "").strip()
        if not p:
            continue
        np = os.path.normpath(p)
        k = os.path.normcase(np)
        if k in seen:
            continue
        seen.add(k)
        merged.append(np)
        if len(merged) >= MAX_RECENT_DIRS:
            break
    settings["recent_dirs"] = merged
    save_settings(settings)
    return merged


def save_sync_mtime_setting(sync_mtime):
    """记住文件修改时间模式（仅元数据 / 同步修改时间），保留其它配置项。"""
    settings = load_settings()
    settings["sync_mtime"] = bool(sync_mtime)
    return save_settings(settings)


def probe_exiftool(path):
    """校验指定路径是否为可正常运行的命令行 exiftool.exe。

    返回 (ok: bool, norm_path: str, version: str, error_msg: str)。
    """
    raw = (str(path) if path is not None else "").strip().strip('"')
    if not raw:
        return False, "", "", "路径为空"
    c = os.path.normpath(raw)
    if not os.path.isfile(c):
        return False, c, "", f"文件不存在：{c}"

    base_low = os.path.basename(c).lower()
    if "exiftoolgui" in base_low:
        return (
            False, c, "",
            "所选文件是 ExifToolGUI 图形界面程序，请选择命令行核心 exiftool.exe")
    if "(-k)" in base_low:
        return (
            False, c, "",
            "所选文件名含 (-k)，运行时会暂停等待回车并破坏数据解析，请改名为 exiftool.exe")

    try:
        r = subprocess.run(
            [c, "-ver"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired:
        return False, c, "", "执行超时（所选文件可能不是命令行版本 ExifTool）"
    except Exception as e:
        return False, c, "", str(e)

    out = r.stdout.decode("utf-8", "replace").strip()
    err = r.stderr.decode("utf-8", "replace").strip()
    ver = out.splitlines()[0].strip() if out else ""
    if r.returncode == 0 and re.fullmatch(r"\d+\.\d+(?:\.\d+)?", ver):
        return True, c, ver, ""
    detail = err or out or f"退出码 {r.returncode}"
    return False, c, "", f"不是有效的 ExifTool（{detail[:160]}）"


def find_exiftool():
    """按「已记住的手动设置 → 同目录 → 已知目录 → PATH」顺序寻找可用的 exiftool.exe。"""
    global EXIFTOOL, EXIFTOOL_VERSION, EXIFTOOL_SOURCE, _INVALID_SAVED_EXIFTOOL
    EXIFTOOL = None
    EXIFTOOL_VERSION = ""
    EXIFTOOL_SOURCE = ""
    _INVALID_SAVED_EXIFTOOL = ""

    # 0) 优先使用用户手动记住的路径
    saved = str(load_settings().get("exiftool_path") or "").strip()
    if saved:
        ok, norm_path, ver, _ = probe_exiftool(saved)
        if ok:
            EXIFTOOL = norm_path
            EXIFTOOL_VERSION = ver
            EXIFTOOL_SOURCE = "手动指定"
            return norm_path
        _INVALID_SAVED_EXIFTOOL = os.path.normpath(saved)

    candidates = [
        str(_script_dir() / "exiftool.exe"),
        r"D:\ExifToolGUI\exiftool.exe",
        r"C:\Windows\exiftool.exe",
    ]
    p = shutil.which("exiftool")
    if p:
        candidates.append(p)

    seen = set()
    for c in candidates:
        nc = os.path.normpath(c)
        key = os.path.normcase(nc)
        if key in seen:
            continue
        seen.add(key)
        ok, norm_path, ver, _ = probe_exiftool(nc)
        if ok:
            EXIFTOOL = norm_path
            EXIFTOOL_VERSION = ver
            EXIFTOOL_SOURCE = "自动检测"
            return norm_path
    return None


def set_custom_exiftool(path, version=None):
    """启用并保存手动选择的 exiftool.exe 路径，返回配置文件路径（失败返回 None）。"""
    global EXIFTOOL, EXIFTOOL_VERSION, EXIFTOOL_SOURCE, _INVALID_SAVED_EXIFTOOL
    if version is None:
        ok, norm_path, ver, err = probe_exiftool(path)
        if not ok:
            raise ValueError(err or "无效的 ExifTool")
    else:
        norm_path = os.path.normpath(str(path).strip().strip('"'))
        ver = str(version).strip()
    EXIFTOOL = norm_path
    EXIFTOOL_VERSION = ver
    EXIFTOOL_SOURCE = "手动指定"
    _INVALID_SAVED_EXIFTOOL = ""
    settings = load_settings()
    settings["exiftool_path"] = norm_path
    return save_settings(settings)


def clear_custom_exiftool():
    """清除手动保存的 ExifTool 路径并重新自动查找。"""
    settings = load_settings()
    settings.pop("exiftool_path", None)
    save_settings(settings)
    return find_exiftool()


EXIFTOOL = find_exiftool()


def _find_unrenamed_exiftool_k():
    """检查常见目录是否存在未改名的官方 exiftool(-k).exe。"""
    candidates = [
        str(_script_dir() / "exiftool(-k).exe"),
        r"D:\ExifToolGUI\exiftool(-k).exe",
    ]
    for c in candidates:
        c = os.path.normpath(c)
        if os.path.isfile(c):
            return c
    return None


def _version_tuple(version):
    """把 13.27 / 12.40 之类的版本号转成可比较的元组。"""
    parts = re.findall(r"\d+", version or "")
    return tuple(int(x) for x in parts[:3])


MIN_EXIFTOOL_VERSION = (12, 40)


def _run_exiftool(args, timeout=600):
    """执行 exiftool，返回 (returncode, stdout, stderr)。

    注意：args 中的文件路径不应直接放在命令行参数里（中文路径会被 Perl
    按系统代码页误解码成乱码）。路径必须通过 -@ 参数文件（UTF-8 编码）传入，
    并配合 -charset filename=UTF8 让 exiftool 正确读写中文路径。
    """
    if not EXIFTOOL:
        return -1, "", "未找到可用的 exiftool.exe"
    try:
        r = subprocess.run([EXIFTOOL] + args, stdin=subprocess.DEVNULL,
                           capture_output=True, timeout=timeout,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return r.returncode, r.stdout.decode("utf-8", "replace"), r.stderr.decode("utf-8", "replace")
    except subprocess.TimeoutExpired:
        return -1, "", "exiftool 执行超时"
    except Exception as e:
        return -1, "", str(e)


def _read_meta(paths, tags=None, timeout=600):
    """通过 -@ 参数文件批量读取文件元数据（正确处理中文路径）。

    返回 (returncode, stdout, stderr)。
    """
    if not EXIFTOOL:
        return -1, "", "未找到可用的 exiftool.exe"
    fd, argfile = tempfile.mkstemp(suffix=".txt", prefix="exifpaths_")
    try:
        # 写入 UTF-8 路径列表
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            for p in paths:
                f.write(p + "\n")
        args = ["-charset", "filename=UTF8", "-json", "-G1", "-a", "-s",
                "-api", "QuickTimeUTC=1"]
        if tags:
            args += tags
        args += ["-@", argfile]
        return _run_exiftool(args, timeout=timeout)
    finally:
        try:
            os.remove(argfile)
        except Exception:
            pass


def _write_meta_commands(lines, timeout=600):
    """通过 -@ 参数文件执行写命令（每行一个参数/路径）。

    lines: 参数文件内容（列表，每个元素一行），含 -execute 分隔多个文件。
    返回 (returncode, stdout, stderr)。
    """
    if not EXIFTOOL:
        return -1, "", "未找到可用的 exiftool.exe"
    fd, argfile = tempfile.mkstemp(suffix=".txt", prefix="exifwrite_")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            for ln in lines:
                f.write(ln + "\n")
        args = ["-charset", "filename=UTF8", "-@", argfile]
        return _run_exiftool(args, timeout=timeout)
    finally:
        try:
            os.remove(argfile)
        except Exception:
            pass


def _tag_items(meta, tag, groups=None):
    """返回元数据字典中指定标签的 (组名, 值) 列表。

    读取时统一使用 exiftool -G1 -a，因此同名字段不会互相覆盖。例如
    QuickTime:CreateDate 和 XMP-xmp:CreateDate 会作为两个键同时返回。
    """
    out = []
    for key, value in meta.items():
        if ":" in key:
            group, short = key.split(":", 1)
        else:
            group, short = "", key
        if short != tag:
            continue
        if groups is None or group in groups:
            out.append((group, value))
    return out


def _tag_value(meta, tag, groups=None, prefer=None):
    """取第一个非空标签值；prefer 可指定优先组名。"""
    items = _tag_items(meta, tag, groups)
    if prefer:
        for wanted in prefer:
            for group, value in items:
                if group == wanted and value not in (None, ""):
                    return value
    for _, value in items:
        if value not in (None, ""):
            return value
    return None


def _first_valid_tag(meta, tag, groups=None, prefer=None):
    """取第一个合理的时间标签值。"""
    items = _tag_items(meta, tag, groups)
    if prefer:
        items = (
            [(g, v) for g in prefer for gg, v in items if gg == g]
            + [(g, v) for g, v in items if g not in prefer]
        )
    for _, value in items:
        if is_valid_time(value):
            return value
    return None


# ---------------------------------------------------------------------------
# 时间解析 / 判断
# ---------------------------------------------------------------------------
def parse_exif_time(s):
    """解析 exiftool 时间字符串，返回「本机时区」的 naive datetime 或 None。

    支持：
      2026:08:31 14:23:01
      2026-08-31T14:23:01+08:00
      2026-08-31 14:23:01Z          （UTC）
      2026-08-31 14:23             （无秒）
      2026:08:31 14:23:01.123       （毫秒，忽略）

    关键：带时区后缀（Z / +HH:MM / +HHMM）的值统一换算成本机时间。
    否则 Keys:CreationDate / XMP 里存的 UTC 值会被当成本地时间使用，
    实况照片配对时会整体偏 8 小时。
    """
    if not s:
        return None
    s = str(s).strip()
    if not s or s.startswith("0000"):
        return None

    m = re.search(
        r"(\d{4})[-:](\d{2})[-:](\d{2})[ T](\d{2}):(\d{2})(?::(\d{2}))?(?:\.\d+)?"
        r"([Zz]|[+-]\d{2}:?\d{2})?", s)
    if not m:
        m_date = re.fullmatch(
            r"(\d{4})[-:](\d{2})[-:](\d{2})(?:[Zz]|[+-]\d{2}:?\d{2})?", s)
        if m_date:
            try:
                return datetime.datetime(
                    int(m_date.group(1)), int(m_date.group(2)), int(m_date.group(3)))
            except ValueError:
                return None
        return None

    try:
        y, mo, d, hh, mi = (int(m.group(i)) for i in range(1, 6))
        ss = int(m.group(6)) if m.group(6) is not None else 0
        dt = datetime.datetime(y, mo, d, hh, mi, ss)

        tz_part = m.group(7)
        if tz_part:
            if tz_part.upper() == "Z":
                tz = datetime.timezone.utc
            else:
                sign = 1 if tz_part[0] == "+" else -1
                digits = tz_part[1:].replace(":", "")
                tz = datetime.timezone(sign * datetime.timedelta(
                    hours=int(digits[:2]), minutes=int(digits[2:4])))
            # 换算成本机时区后再去掉 tzinfo，全程序统一用 naive 本地时间
            try:
                dt = dt.replace(tzinfo=tz).astimezone().replace(tzinfo=None)
            except (OSError, OverflowError, ValueError):
                # Windows 对 1970 附近的 astimezone() 会抛 OSError；
                # 用固定偏移手动换算，保证 1970 年的 XMP/Keys/PNG 校验也能通过。
                dt = (dt - tz.utcoffset(None)
                      + datetime.timedelta(
                          seconds=_tz_offset_seconds(LOCAL_TZ_STR)))
        return dt
    except Exception:
        return None


def parse_manual_time_input(s):
    """解析用户手动输入的时间字符串，返回 (datetime|None, has_hms)。

    支持：
      YYYY-MM-DD HH:MM:SS / YYYY/M/D H:MM / YYYY.M.D HH:MM
      YYYY年M月D日 HH:MM[:SS]
      YYYYMMDD HHMMSS / YYYYMMDDHHMMSS
      YYYY-MM-DD / YYYY/M/D / YYYY.M.D / YYYY年M月D日 / YYYYMMDD（时间按 00:00:00）
    """
    text = (s or "").strip()
    if not text:
        return None, False

    hms_patterns = (
        r'(\d{4})[-/.:](\d{1,2})[-/.:](\d{1,2})[ T_]+(\d{1,2}):(\d{1,2})(?::(\d{1,2}))?',
        r'(\d{4})年(\d{1,2})月(\d{1,2})[日号]?\s*(\d{1,2}):(\d{1,2})(?::(\d{1,2}))?',
        r'(\d{4})(\d{2})(\d{2})[ T_-]?(\d{2})(\d{2})(\d{2})',
    )
    for pat in hms_patterns:
        m = re.fullmatch(pat, text)
        if not m:
            continue
        try:
            y, mo, d, hh, mi = (int(m.group(i)) for i in range(1, 6))
            ss = int(m.group(6)) if m.group(6) is not None else 0
            return datetime.datetime(y, mo, d, hh, mi, ss), True
        except ValueError:
            return None, False

    date_patterns = (
        r'(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})',
        r'(\d{4})年(\d{1,2})月(\d{1,2})[日号]?',
        r'(\d{4})(\d{2})(\d{2})',
    )
    for pat in date_patterns:
        m = re.fullmatch(pat, text)
        if not m:
            continue
        try:
            y, mo, d = (int(m.group(i)) for i in range(1, 4))
            return datetime.datetime(y, mo, d, 0, 0, 0), False
        except ValueError:
            return None, False

    return None, False


def natural_sort_key(text):
    """自然排序键：让 IMG_2 排在 IMG_10 前面。"""
    return [int(tok) if tok.isdigit() else tok.lower()
            for tok in re.split(r'(\d+)', str(text or ""))]


def parse_time_offset_input(s):
    """解析时间偏移表达式，返回 datetime.timedelta 或 None。

    支持：
      +8h / -8h / +1d / -365d / +30m / -45s
      -1d 2h / +1天8小时30分 / -2小时15分钟
      +08:00 / -05:30 / +01:02:03
    """
    text = (s or "").strip()
    if not text:
        return None

    m_clock = re.fullmatch(
        r'([+-])\s*(\d{1,3}):(\d{1,2})(?::(\d{1,2}))?', text)
    if m_clock:
        sign = -1 if m_clock.group(1) == "-" else 1
        hours = int(m_clock.group(2))
        minutes = int(m_clock.group(3))
        seconds = int(m_clock.group(4)) if m_clock.group(4) is not None else 0
        if minutes >= 60 or seconds >= 60:
            return None
        delta = datetime.timedelta(hours=hours, minutes=minutes, seconds=seconds)
        return delta * sign if delta.total_seconds() != 0 else None

    token_re = re.compile(
        r'([+-])?\s*(\d+)\s*(days?|d|天|日|hours?|hrs?|hr|h|小时|时|'
        r'minutes?|mins?|min|m|分钟|分|seconds?|secs?|sec|s|秒)',
        re.IGNORECASE)
    pos = 0
    total = datetime.timedelta(0)
    current_sign = 1
    found = False
    for m in token_re.finditer(text):
        between = text[pos:m.start()]
        if between.strip():
            return None
        if m.group(1):
            current_sign = -1 if m.group(1) == "-" else 1
        val = int(m.group(2))
        unit = m.group(3).lower()
        if unit in ("d", "day", "days", "天", "日"):
            part = datetime.timedelta(days=val)
        elif unit in ("h", "hr", "hrs", "hour", "hours", "小时", "时"):
            part = datetime.timedelta(hours=val)
        elif unit in ("m", "min", "mins", "minute", "minutes", "分钟", "分"):
            part = datetime.timedelta(minutes=val)
        elif unit in ("s", "sec", "secs", "second", "seconds", "秒"):
            part = datetime.timedelta(seconds=val)
        else:
            return None
        total += part * current_sign
        found = True
        pos = m.end()

    if not found or text[pos:].strip():
        return None
    if total.total_seconds() == 0:
        return None
    return total


def is_reasonable_internal_time(dt):
    """内部元数据时间（EXIF/XMP/Keys/QuickTime）是否合理。

    与文件系统时间不同，真实老照片/老视频可能拍摄于 1970~1990 年，
    因此内部时间只排除明确的容器/系统默认坏值，允许 1900 年以后。
    """
    if dt is None:
        return False
    if dt.date() in BAD_DEFAULT_DATES:
        return False
    if dt in BAD_DEFAULT_TIMES:
        return False
    return is_reasonable_time(dt, min_year=MIN_ARCHIVE_YEAR)


def is_valid_time(s):
    """是否为有效的合理拍摄时间。

    排除：
      1. 0000:00:00（parse 直接返回 None）；
      2. 1904-01-01、1970-01-01、1980/1990-01-01 00:00:00 等容器默认空值；
      3. 未来时间。

    注意：不能沿用 MIN_REASONABLE_YEAR=1991 作为内部时间下限，
    否则 1985/1990 的真实老照片会被当成“缺拍摄时间”。
    """
    return is_reasonable_internal_time(parse_exif_time(s))


def format_size(num_bytes):
    """把字节数格式化成易读字符串（B / KB / MB / GB）"""
    try:
        n = float(num_bytes)
    except (TypeError, ValueError):
        return ""
    if n <= 0:
        return ""
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            if unit == "B":
                return f"{int(n)} B"
            return f"{n:.1f} {unit}"
        n /= 1024.0
    return ""


# ---------------------------------------------------------------------------
# 文件名时间戳提取
# ---------------------------------------------------------------------------
def parse_dji_fly_photo_name(name):
    """解析 DJI Fly 实况照片 JPG/MOV 的特殊文件名。

    格式：dji_fly_YYYYMMDD_HHMMSS_序号_Unix毫秒_photo[_optimized].JPG/MOV

    第一段是拍摄日期时间；末尾 Unix 时间与 MOV QuickTime 时间通常一致，
    表示 DJI Fly 批量生成/导出实况视频的时间，不能覆盖真实拍摄时间。
    """
    import re
    stem = os.path.splitext(name)[0]
    match = re.fullmatch(
        r'dji_fly_(\d{8})_(\d{6})_(\d+)_(\d{13})_photo(?:_optimized)?'
        r'(?:[\s_-]*(?:\(\d+\)|（\d+）|副本))*',
        stem, re.IGNORECASE)
    if not match:
        return None
    try:
        capture = datetime.datetime.strptime(
            match.group(1) + match.group(2), "%Y%m%d%H%M%S")
        export = datetime.datetime.fromtimestamp(
            int(match.group(4)) / 1000.0)
    except (ValueError, OSError, OverflowError):
        return None
    return {
        "capture": capture,
        "export": export,
        "sequence": match.group(3),
        "export_ms": int(match.group(4)),
    }


def parse_wechatimage_ticks_name(name):
    """解析 WeChatImage + 18 位 Windows/.NET DateTime.Ticks 文件名。

    tick 起点为 0001-01-01 00:00:00，1 tick = 100 纳秒。该格式不带时区；
    按用户文件的实际情况解释为本地时间，不额外加减 8 小时。
    """
    import re
    stem = os.path.splitext(name)[0]
    match = re.fullmatch(r'WeChatImage(\d{18})', stem, re.IGNORECASE)
    if not match:
        return None
    ticks = int(match.group(1))

    # .NET DateTime 的最大 tick 值（9999-12-31 23:59:59.9999999）。
    if ticks < 0 or ticks > 3_155_378_975_999_999_999:
        return None

    # 全程使用整数，避免浮点运算在 100ns 精度上产生误差。
    seconds, remainder_ticks = divmod(ticks, 10_000_000)
    microseconds = remainder_ticks // 10
    try:
        local_dt = (
            datetime.datetime(1, 1, 1)
            + datetime.timedelta(
                seconds=seconds, microseconds=microseconds))
    except (OverflowError, ValueError):
        return None
    return {"ticks": ticks, "datetime": local_dt}


def extract_time_from_name(name):
    """从文件名中提取时间。

    返回 (datetime|None, has_hms)；has_hms 表示是否解析到精确时分秒。

    支持的格式（按优先级）：
      1. DJI Fly 实况照片专用名字（第一段拍摄时间优先）
      2. WeChatImage + 18 位 Windows/.NET DateTime.Ticks
      3. 显式日期 YYYY-MM-DD / YYYY_MM_DD / YYYY.MM.DD，可紧跟时间
      4. 紧凑 14 位 YYYYMMDDHHMMSS（如 IMG_20230501143025）
      5. 紧凑 12 位 YYYYMMDDHHMM  （如 IMG_202305011430）
      6. 紧凑 8 位  YYYYMMDD
      7. Unix 时间戳：10 位（秒）/ 13 位（毫秒）

    关键约束与兼容：
      · 时间必须「紧跟」日期，绝不跨文本截取
        （否则 2023-05-01_photo_v2-1 会把 v2-1 错当成 02:01）
      · 时间分隔符兼容空格/下划线/T/横杠/点/冒号
        （覆盖 Screenshot_2023-05-01-14-30-25 这类安卓命名）
      · 允许秒后跟 1~6 位毫秒（覆盖 PXL_20230501_143025123 这类 Pixel 命名）
      · 12 位纯数字不再按 Unix 时间戳猜测：订单号/编号很容易落在
        1992~2026 区间，曾被误自动勾选；如确需 12 位毫秒戳请手动指定。
      · Unix 时间戳强制数字边界，避免从更长数字串中截取
    """
    import re
    stem = os.path.splitext(name)[0]

    # DJI Fly 实况照片文件名里同时有拍摄时间（前段）和导出时间（末尾 Unix）。
    # 第一段才是拍摄时间，必须在通用 14 位日期规则之前处理。
    dji_info = parse_dji_fly_photo_name(name)
    if dji_info:
        return dji_info["capture"], True

    # WeChatImage 使用 Windows/.NET ticks，不是 Unix 时间戳。
    wechat_info = parse_wechatimage_ticks_name(name)
    if wechat_info:
        return wechat_info["datetime"], True

    # Google Pixel 的 PXL_ 文件名（PXL_YYYYMMDD_HHMMSSxxx）与 OneDrive iOS
    # 自动备份文件名（YYYYMMDD_HHMMSSfff_iOS）里嵌的是 UTC 时间，不是本地时间。
    is_utc_name = (
        stem.upper().startswith("PXL_")
        or bool(re.match(r'^\d{8}_\d{6,9}_ios(?:$|[_\s(\-])', stem, re.IGNORECASE))
    )

    def _fix_tz(dt):
        """PXL 文件名的字面时间从 UTC 换算成本地时间"""
        if dt is not None and is_utc_name:
            try:
                return dt.replace(tzinfo=datetime.timezone.utc).astimezone().replace(tzinfo=None)
            except Exception:
                return dt
        return dt

    # 紧跟日期的时分秒（可带毫秒）。
    # 规则：
    #   · 冒号分隔 → 允许 HH:MM（秒可省，如 14:30）
    #   · 横杠/下划线/点分隔 → 必须 HH<sep>MM<sep>SS 三段齐全，
    #     否则 2023-05-01_01-02.jpg（日期 + 第01组第02张）会被误当成 01:02:00
    #   · 无分隔符 → 必须凑满 6 位 HHMMSS，绝不接受 4 位序号
    TIME_TAIL_RE = re.compile(
        r'^[ _T\-.:]?'
        r'([01]\d|2[0-3])'
        r'(?:'
        r'(:)([0-5]\d)(?:\2([0-5]\d))?'                 # 冒号：HH:MM[:SS]
        r'|'
        r'([:\-_.])([0-5]\d)\5([0-5]\d)'                # 其他分隔符：三段齐全
        r'|'
        r'([0-5]\d)([0-5]\d)'                           # 无分隔符：HHMMSS
        r')'
        r'(?:[:\-_.]?\d{1,6})?'                         # 可选毫秒（PXL_20230501_143025123）
        r'(?!\d)'
    )

    def _tail_parts(tm):
        """解析 TIME_TAIL_RE 的匹配结果 → (hh, mi, ss)"""
        hh = int(tm.group(1))
        if tm.group(3) is not None:                  # 冒号分支
            return hh, int(tm.group(3)), int(tm.group(4) or 0)
        if tm.group(6) is not None:                  # 其他分隔符分支（必有秒）
            return hh, int(tm.group(6)), int(tm.group(7))
        return hh, int(tm.group(8)), int(tm.group(9))   # 无分隔符分支

    def _build(y, mo, d, hh=None, mi=None, ss=0):
        if not (1 <= mo <= 12 and 1 <= d <= 31):
            return None
        try:
            if hh is None:
                return datetime.datetime(y, mo, d)
            return datetime.datetime(y, mo, d, hh, mi, ss)
        except ValueError:
            return None

    fallback_unreasonable = None

    def _pick_reasonable(candidates):
        """只返回合理日期（优先带时分秒）；不合理日期暂存作最终兜底。"""
        nonlocal fallback_unreasonable
        if not candidates:
            return None
        reasonable = [c for c in candidates if is_reasonable_name_time(c[0])]
        if not reasonable:
            with_hms = [c for c in candidates if c[1]]
            if fallback_unreasonable is None:
                fallback_unreasonable = (with_hms or candidates)[0]
            return None
        with_hms = [c for c in reasonable if c[1]]
        return (with_hms or reasonable)[0]

    # ---- 1. 显式日期（带分隔符）----
    # 用 finditer 遍历所有疑似日期：前面若出现 1920_10_80 这类无效数字，
    # 继续找下一个，而不是直接放弃整个分支（否则 1920_10_80_2023-05-01.jpg 会漏识别）
    candidates = []
    for m in re.finditer(r'(?<!\d)((?:19|20)\d{2})[-_.](\d{1,2})[-_.](\d{1,2})(?!\d)', stem):
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        tm = TIME_TAIL_RE.match(stem[m.end():])
        if tm:
            hh, mi, ss = _tail_parts(tm)
            dt = _build(y, mo, d, hh, mi, ss)
            if dt:
                candidates.append((_fix_tz(dt), True))
                continue
        dt = _build(y, mo, d)
        if dt:
            candidates.append((dt, False))
    best = _pick_reasonable(candidates)
    if best:
        return best

    # ---- 1b. 中文日期 2023年5月1日（继续解析后面的时间）----
    candidates = []
    for m in re.finditer(r'((?:19|20)\d{2})年(\d{1,2})月(\d{1,2})日', stem):
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        tm = TIME_TAIL_RE.match(stem[m.end():])
        if tm:
            hh, mi, ss = _tail_parts(tm)
            dt = _build(y, mo, d, hh, mi, ss)
            if dt:
                candidates.append((_fix_tz(dt), True))
                continue
        dt = _build(y, mo, d)
        if dt:
            candidates.append((dt, False))
    best = _pick_reasonable(candidates)
    if best:
        return best

    # ---- 2. 紧凑 14 位 YYYYMMDDHHMMSS（允许尾部毫秒）----
    candidates = []
    for m in re.finditer(r'(?<!\d)((?:19|20)\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])'
                         r'([01]\d|2[0-3])([0-5]\d)([0-5]\d)(?:\d{1,6})?(?!\d)', stem):
        dt = _build(int(m.group(1)), int(m.group(2)), int(m.group(3)),
                    int(m.group(4)), int(m.group(5)), int(m.group(6)))
        if dt:
            candidates.append((_fix_tz(dt), True))
    best = _pick_reasonable(candidates)
    if best:
        return best

    # ---- 3. 紧凑 12 位 YYYYMMDDHHMM ----
    # 正则里的年月日时约束天然排除了 178815738100 这类毫秒戳
    candidates = []
    for m in re.finditer(r'(?<!\d)((?:19|20)\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])'
                         r'([01]\d|2[0-3])([0-5]\d)(?!\d)', stem):
        dt = _build(int(m.group(1)), int(m.group(2)), int(m.group(3)),
                    int(m.group(4)), int(m.group(5)), 0)
        if dt:
            candidates.append((_fix_tz(dt), True))
    best = _pick_reasonable(candidates)
    if best:
        return best

    # ---- 4. 紧凑 8 位 YYYYMMDD（可带分隔的时分秒及毫秒）----
    candidates = []
    for m in re.finditer(r'(?<!\d)((?:19|20)\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])(?!\d)', stem):
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        tm = TIME_TAIL_RE.match(stem[m.end():])
        if tm:
            hh, mi, ss = _tail_parts(tm)
            dt = _build(y, mo, d, hh, mi, ss)
            if dt:
                candidates.append((_fix_tz(dt), True))
                continue
        dt = _build(y, mo, d)
        if dt:
            candidates.append((dt, False))
    best = _pick_reasonable(candidates)
    if best:
        return best

    # ---- 5. Unix 时间戳：10 位（秒）/ 13 位（毫秒）----
    # 不再猜测 12 位纯数字：070000000000、179000000000 这类编号会被当成
    # 1992/2026 年的精确时间并自动勾选。13 位毫秒戳和 10 位秒戳已覆盖主流命名。
    for mmatch in re.finditer(r'(?<!\d)(\d{10}|\d{13})(?!\d)', stem):
        digits = mmatch.group(1)
        n = int(digits)
        if len(digits) == 10:
            ts = n                     # 秒级
        else:
            ts = n / 1000.0            # 毫秒级
        try:
            dt = datetime.datetime.fromtimestamp(ts)
        except (ValueError, OSError, OverflowError):
            continue
        if datetime.datetime(MIN_REASONABLE_YEAR, 1, 1) <= dt <= (datetime.datetime.now() + datetime.timedelta(days=1)):
            return dt, True
    return fallback_unreasonable if fallback_unreasonable else (None, False)


def name_time_semantics(name):
    """说明文件名里的时间代表什么，避免把保存时间误称为拍摄时间。"""
    stem = os.path.splitext(name)[0].lower()
    if parse_dji_fly_photo_name(name):
        return "大疆实况拍摄时间"
    if parse_wechatimage_ticks_name(name):
        return "微信内部时间"
    if re.match(r'^\d{8}_\d{6,9}_ios(?:$|[_\s(\-])', stem, re.IGNORECASE):
        return "OneDrive拍摄时间"
    if (stem.startswith(("screenshot", "screenrecorder", "rpreplay_final"))
            or "screen-record" in stem or "screen_record" in stem):
        return "截图/录屏时间"
    if (stem.startswith(("mmexport", "wx_camera", "wechat", "微信"))
            or "微信图片" in stem or "微信视频" in stem):
        return "微信保存时间"
    if stem.startswith(("fb_img", "idlefish-msg", "tb_image_share",
                        "tp_merge", "mergevideo", "qq图片")):
        return "应用保存/导出时间"
    return "文件名时间"


def name_time_is_uncertain(name, name_time):
    """10 位裸 Unix 秒戳可能只是 QQ 号/订单号，默认不应当成精确时间。

    带已知社交软件前缀的 10 位时间戳仍视为可信；其它裸 10 位数字只作为候选，
    由 _classify 标记为不确定，默认不自动勾选。
    """
    if name_time is None:
        return False
    stem = os.path.splitext(name)[0].lower()
    known_prefixes = ("mmexport", "wx_camera", "wechat", "微信",
                      "screenshot", "screenrecord", "rpreplay")
    if stem.startswith(known_prefixes):
        return False
    for m in re.finditer(r'(?<!\d)(\d{10})(?!\d)', stem):
        try:
            dt = datetime.datetime.fromtimestamp(int(m.group(1)))
        except (ValueError, OSError, OverflowError):
            continue
        if dt == name_time:
            return True
    return False


# ---------------------------------------------------------------------------
# 目录日期上下文 + 置信度
# ---------------------------------------------------------------------------
def extract_dir_names(path):
    """返回文件所在文件夹名和上一级文件夹名。

    返回 (dir_name, parent_name)：
      - dir_name: 文件直接所在的文件夹名（最末级目录）
      - parent_name: 该文件夹的上一级目录名
    若某级不存在则返回空字符串。
    """
    dir_part = os.path.dirname(path)
    parts = [p for p in dir_part.replace('\\', '/').split('/') if p and not p.endswith(':')]
    if not parts:
        return "", ""
    dir_name = parts[-1] if parts else ""
    parent_name = parts[-2] if len(parts) >= 2 else ""
    return dir_name, parent_name


def _valid_context_year(y):
    """目录年份的合理范围：避免 1920x1080、2048px 等分辨率被当成日期。"""
    return MIN_ARCHIVE_YEAR <= y <= datetime.datetime.now().year + 1


def _iter_dir_segments(path, root_dir=None):
    """按从外到内顺序列出参与日期分析的目录名分段。

    指定 root_dir 时只分析扫描根目录以下的路径，不读取根目录本身或上级目录名。
    """
    if root_dir:
        try:
            rel = os.path.relpath(path, os.path.abspath(root_dir))
            if rel == os.pardir or rel.startswith(os.pardir + os.sep):
                dir_part = os.path.dirname(path)
            else:
                rel_dir = os.path.dirname(rel)
                dir_part = "" if rel_dir == "." else rel_dir
        except (OSError, ValueError):
            dir_part = os.path.dirname(path)
    else:
        dir_part = os.path.dirname(path)
    segs = []
    for seg in dir_part.replace('\\', '/').split('/'):
        if not seg or seg.endswith(':'):
            continue
        seg = seg.strip()
        if seg:
            segs.append(seg)
    return segs


def _seg_is_date_range(name):
    """单个目录名是否像多日行程/日期区间。"""
    if not name:
        return False
    # 只识别明确的区间连接符，不能把普通日期 2023-05-01 里的 05-01 当成区间
    if re.search(r'\d{1,2}\s*[日号]?\s*'
                 r'(?:到|至|~|～|—|–)\s*\d{1,2}', name):
        return True
    if re.search(r'\d{1,2}\s*[日号]\s*-\s*\d{1,2}\s*[日号]?', name):
        return True
    if re.search(r'\d{4}[-_.]\d{1,2}[-_.]\d{1,2}\s*'
                 r'[-~～—–至到]\s*(?:\d{4}[-_.])?\d{1,2}[-_.]\d{1,2}', name):
        return True
    if re.search(
            r'(?<!月)(?<!\d)(?:[2-9]|\d{2,}|[二三四五六七八九十百两]+)\s*[日天]\s*'
            r'(?:(?:\d+|[一二三四五六七八九十两]+)\s*[晚夜]|游|行|行程|旅行|自驾|团|营)',
            name):
        return True
    return False


def _folder_date_range_hint(path, root_dir=None):
    """路径中是否存在尚未被内层单日目录收窄的多日行程/日期区间。

    例如：
      2023-05-01到05-05/DCIM/a.jpg  -> True
      2023-05-01/泰国5日游/a.jpg    -> True
      2023-05-01到05-05/2023-05-03/a.jpg -> False（内层明确到单日）
    """
    range_hint = False
    year = None
    month = None
    last_was_month = False
    for seg in _iter_dir_segments(path, root_dir):
        if re.fullmatch(r'\d{1,3}(?:\.\d{1,3}){3}', seg) or '$' in seg:
            last_was_month = False
            continue
        if _seg_is_date_range(seg):
            range_hint = True
            last_was_month = False
            continue

        # 判断本段是否明确设定了一个单日；若设定了单日则重置外层区间标记
        m = re.search(r'(?<!\d)((?:19|20)\d{2})[-_.](\d{1,2})[-_.](\d{1,2})(?!\d)', seg)
        if m:
            y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
            if _valid_context_year(y):
                try:
                    datetime.date(y, mo, d)
                except ValueError:
                    pass
                else:
                    year, month = y, mo
                    range_hint = False
                    last_was_month = False
                    continue

        m = re.search(r'(?<!\d)((?:19|20)\d{2})年(\d{1,2})月(\d{1,2})日', seg)
        if m:
            y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
            if _valid_context_year(y):
                try:
                    datetime.date(y, mo, d)
                except ValueError:
                    pass
                else:
                    year, month = y, mo
                    range_hint = False
                    last_was_month = False
                    continue

        m = re.search(r'(?<!\d)((?:19|20)\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])(?!\d)', seg)
        if m:
            y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
            if _valid_context_year(y):
                try:
                    datetime.date(y, mo, d)
                except ValueError:
                    pass
                else:
                    year, month = y, mo
                    range_hint = False
                    last_was_month = False
                    continue

        m = re.search(r'(?<!\d)((?:19|20)\d{2})(0[1-9]|1[0-2])(?!\d)', seg)
        if m and _valid_context_year(int(m.group(1))):
            year, month = int(m.group(1)), int(m.group(2))
            last_was_month = True
            continue

        m = (re.search(r'(?<!\d)((?:19|20)\d{2})[-_.](\d{1,2})(?!\d)', seg)
             or re.match(r'((?:19|20)\d{2})年(\d{1,2})月(?!\d)', seg)
             or re.match(r'((?:19|20)\d{2})年(\d{1,2})$', seg))
        if m:
            y, mo = int(m.group(1)), int(m.group(2))
            if _valid_context_year(y) and 1 <= mo <= 12:
                year, month = y, mo
                last_was_month = True
                continue

        m = re.fullmatch(r'((?:19|20)\d{2})(?:年)?', seg)
        if m and _valid_context_year(int(m.group(1))):
            year, month = int(m.group(1)), None
            last_was_month = False
            continue

        m = re.match(r'((?:19|20)\d{2})年', seg)
        if m and _valid_context_year(int(m.group(1))):
            year, month = int(m.group(1)), None
            last_was_month = False
            continue

        m = re.match(r'(\d{1,2})月(\d{1,2})(?:[日号])?(?!\d)', seg)
        if m and year is not None:
            mo, d = int(m.group(1)), int(m.group(2))
            if 1 <= mo <= 12 and 1 <= d <= 31:
                try:
                    datetime.date(year, mo, d)
                except ValueError:
                    pass
                else:
                    month = mo
                    range_hint = False
                    last_was_month = False
                    continue

        if re.match(r'\d{1,2}月(?:龄|子|饼|亮|球|光|薪|租|供|卡|票|刊|报|份牌)', seg):
            last_was_month = False
            continue

        m = re.match(r'(\d{1,2})月', seg)
        if m:
            v = int(m.group(1))
            if 1 <= v <= 12:
                month = v
                last_was_month = True
            continue

        if (re.match(r'\d{1,2}日\s*(?:(?:\d+|[一二三四五六七八九十两]+)\s*[晚夜]|游|行|行程|旅行|自驾|团|营|常|记|历|用|化)', seg)
                or re.match(r'\d{1,2}号\s*(?:楼|栋|幢|院|门|店|馆|厅|房|室|桌|车|机|线|位|台|道|桥|路|街|巷|铺|仓|库|井|坑|坝|哨|岗|站|码头|大院|公馆|别墅|公寓|花园|广场|公园|学校|中学|小学|幼儿园|医院|单元|宿舍|窗口|展厅|包厢|包间|球场|跑道|泳道|航站楼)', seg)):
            last_was_month = False
            continue

        m = re.match(r'(\d{1,2})[日号]', seg)
        if m:
            v = int(m.group(1))
            if year is not None and month is not None and 1 <= v <= 31:
                try:
                    datetime.date(year, month, v)
                except ValueError:
                    last_was_month = False
                else:
                    range_hint = False
                    last_was_month = False
            continue

        m = re.fullmatch(r'(\d{1,2})', seg)
        if m:
            v = int(m.group(1))
            if year is not None and month is not None and 1 <= v <= 31 and last_was_month:
                try:
                    datetime.date(year, month, v)
                except ValueError:
                    last_was_month = False
                else:
                    range_hint = False
                    last_was_month = False
                    continue
            if year is not None and month is None and 1 <= v <= 12:
                month = v
                last_was_month = True
                continue
            if month is None and 1 <= v <= 12:
                month = v
                last_was_month = True
            continue

        last_was_month = False
    return range_hint


def extract_dir_context(path, root_dir=None):
    """从路径各级目录名提取日期上下文。

    返回 dict：{'year': int|None, 'month': int|None, 'day': int|None}
    支持：
      - 2026 / 08              → 年 2026、月 8
      - 2019-08-29            → 年 2019、月 8、日 29
      - 2019-08               → 年 2019、月 8
      - 2026年8月              → 年 2026、月 8
      - 2026年8月31日          → 年 2026、月 8、日 31
      - 2023/05/08（年/月/日） → 年 2023、月 5、日 8

    注意：纯数字层级用状态机判断，避免「日」覆盖「月」：
      - 已确定年与月、且未定日、上一级是月 → 该数字判为「日」
      - 已确定年但未定月 → 该数字判为「月」
      - 纯数字层级必须是「完整目录名」（如 08、2023），
        带中文备注的「01 宝宝百天」不再当成 1 月，避免相册分类序号污染日期
      - 跳过 UNC 主机名 / IP 段（网络路径里 10.0.0.1 这样的主机名，其 "10" 不能被当成 10 月）
      - 指定 root_dir 时只分析扫描根目录以下的路径，不读取根目录本身或上级目录名
    """
    import re
    ctx = {'year': None, 'month': None, 'day': None}
    _last_was_month = False   # 记录上一级纯数字是否刚判定为「月」
    for seg in _iter_dir_segments(path, root_dir):

        # 跳过 IP 地址段（UNC 路径 \\10.0.0.1\share\...）
        # 否则 "10.0.0.1" 会被下面的纯数字规则匹配成 10 月
        if re.fullmatch(r'\d{1,3}(?:\.\d{1,3}){3}', seg):
            _last_was_month = False
            continue
        # 跳过管理共享（C$ / ADMIN$ 等）
        if '$' in seg:
            _last_was_month = False
            continue

        # 完整日期 2019-08-29 / 2019_08_29 / 2019.08.29
        # 用 search 允许「青岛2023-05-01」这类带前缀目录；
        # 用 (?<!\d)/(?!\d) 防止从更长数字串中间截取。
        m = re.search(
            r'(?<!\d)((?:19|20)\d{2})[-_.](\d{1,2})[-_.](\d{1,2})(?!\d)',
            seg)
        if m:
            y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
            # 合法性校验：2023-24 跨年 / 2023-05-45 / 2099 这类目录名
            if _valid_context_year(y):
                try:
                    datetime.date(y, mo, d)
                except ValueError:
                    pass        # 不合法 → 继续尝试「年月」「纯年份」分支
                else:
                    ctx['year'] = y; ctx['month'] = mo; ctx['day'] = d
                    _last_was_month = False
                    continue

        # 完整中文日期：2023年5月20日 / 2023年05月20日
        m = re.search(
            r'(?<!\d)((?:19|20)\d{2})年(\d{1,2})月(\d{1,2})日', seg)
        if m:
            y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
            if _valid_context_year(y):
                try:
                    datetime.date(y, mo, d)
                except ValueError:
                    pass
                else:
                    ctx['year'] = y; ctx['month'] = mo; ctx['day'] = d
                    _last_was_month = False
                    continue

        # 紧凑目录：20230501 / 20230501_宝宝满月
        m = re.search(
            r'(?<!\d)((?:19|20)\d{2})(0[1-9]|1[0-2])'
            r'(0[1-9]|[12]\d|3[01])(?!\d)', seg)
        if m:
            y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
            if _valid_context_year(y):
                try:
                    datetime.date(y, mo, d)
                except ValueError:
                    pass
                else:
                    ctx['year'] = y; ctx['month'] = mo; ctx['day'] = d
                    _last_was_month = False
                    continue

        # 紧凑年月：202305 / 202305_整理
        m = re.search(
            r'(?<!\d)((?:19|20)\d{2})(0[1-9]|1[0-2])(?!\d)', seg)
        if m:
            y, mo = int(m.group(1)), int(m.group(2))
            if _valid_context_year(y):
                ctx['year'] = y; ctx['month'] = mo; ctx['day'] = None
                _last_was_month = True
                continue

        # 年月 2019-08 / 2026年8月 / 2026年8（同样允许尾部备注）
        # 注意：中文年月必须要求“月”字或目录结尾，不能把
        # “2023年10周年/2023年100天”误判成 10 月。
        m = (re.search(r'(?<!\d)((?:19|20)\d{2})[-_.](\d{1,2})(?!\d)', seg)
             or re.match(r'((?:19|20)\d{2})年(\d{1,2})月(?!\d)', seg)
             or re.match(r'((?:19|20)\d{2})年(\d{1,2})$', seg))
        if m:
            y, mo = int(m.group(1)), int(m.group(2))
            if _valid_context_year(y) and 1 <= mo <= 12:
                ctx['year'] = y; ctx['month'] = mo; ctx['day'] = None
                _last_was_month = True
                continue
            # 月份/年份不合法（如 2023-24）→ 继续向下按「纯年份」处理

        # 纯年份 2026 / 2026年；必须是完整目录名，避免
        # 1920x1080、2048px、2000万像素 被识别成 1920/2048/2000 年。
        # 注意必须同时清空 month：否则「2023-05/2022」这种层级会把 5 月带到 2022 年
        m = re.fullmatch(r'((?:19|20)\d{2})(?:年)?', seg)
        if m and _valid_context_year(int(m.group(1))):
            ctx['year'] = int(m.group(1)); ctx['month'] = None; ctx['day'] = None
            _last_was_month = False
            continue

        # 年份 + 备注，如“2023年100天”“2023年10周年”：只取年份，不猜月份
        m = re.match(r'((?:19|20)\d{2})年', seg)
        if m and _valid_context_year(int(m.group(1))):
            ctx['year'] = int(m.group(1)); ctx['month'] = None; ctx['day'] = None
            _last_was_month = False
            continue

        # 同段“8月15日 / 8月15号 / 8月15”：年和月已经由上级目录确定
        m = re.match(r'(\d{1,2})月(\d{1,2})(?:[日号])?(?!\d)', seg)
        if m:
            mo, day = int(m.group(1)), int(m.group(2))
            if (ctx['year'] is not None and 1 <= mo <= 12
                    and 1 <= day <= 31):
                try:
                    datetime.date(ctx['year'], mo, day)
                except ValueError:
                    pass
                else:
                    ctx['month'] = mo
                    ctx['day'] = day
                    _last_was_month = False
                    continue

        # 拦截非月份的「N月龄/月饼/月光...」
        if re.match(r'\d{1,2}月(?:龄|子|饼|亮|球|光|薪|租|供|卡|票|刊|报|份牌)', seg):
            _last_was_month = False
            continue

        # 带「月」字明确是月份（8月 / 08月 宝宝出生）
        m = re.match(r'(\d{1,2})月', seg)
        if m:
            v = int(m.group(1))
            if 1 <= v <= 12:
                ctx['month'] = v
                ctx['day'] = None
                _last_was_month = True
            continue

        # 拦截「3日游」「10号楼」「5日常」等非日期词
        if (re.match(r'\d{1,2}日\s*(?:(?:\d+|[一二三四五六七八九十两]+)\s*[晚夜]|游|行|行程|旅行|自驾|团|营|常|记|历|用|化)', seg)
                or re.match(r'\d{1,2}号\s*(?:楼|栋|幢|院|门|店|馆|厅|房|室|桌|车|机|线|位|台|道|桥|路|街|巷|铺|仓|库|井|坑|坝|哨|岗|站|码头|大院|公馆|别墅|公寓|花园|广场|公园|学校|中学|小学|幼儿园|医院|单元|宿舍|窗口|展厅|包厢|包间|球场|跑道|泳道|航站楼)', seg)):
            _last_was_month = False
            continue

        # 带「日/号」字明确是日期（15日 / 15号），配合前面的年、月
        m = re.match(r'(\d{1,2})[日号]', seg)
        if m:
            v = int(m.group(1))
            if (ctx['year'] is not None and ctx['month'] is not None
                    and 1 <= v <= 31):
                try:
                    datetime.date(ctx['year'], ctx['month'], v)
                except ValueError:
                    _last_was_month = False
                else:
                    ctx['day'] = v
                    _last_was_month = False
            continue

        # 纯数字层级：必须是完整目录名（整段只有数字，如 08 / 8 / 2023）
        # 不能用「数字+空格+备注」的宽松匹配——「01 宝宝百天 / 02 精修」
        # 这类相册分类序号会被误判成月份/日期，导致整个目录置信度全错。
        m = re.fullmatch(r'(\d{1,2})', seg)
        if m:
            v = int(m.group(1))
            # 已有年月、无日，且上一级刚好定过月 → 这次判为「日」
            if ctx['year'] is not None and ctx['month'] is not None and ctx['day'] is None \
                    and 1 <= v <= 31 and _last_was_month:
                try:
                    datetime.date(ctx['year'], ctx['month'], v)
                except ValueError:
                    _last_was_month = False
                    continue
                ctx['day'] = v
                _last_was_month = False
                continue
            # 有年无月 → 判为「月」
            if ctx['year'] is not None and ctx['month'] is None and 1 <= v <= 12:
                ctx['month'] = v
                _last_was_month = True
                continue
            # 其他情况：若还没月且合法，按「月」处理
            if ctx['month'] is None and 1 <= v <= 12:
                ctx['month'] = v
                _last_was_month = True
            continue

        # 非数字层级（如「微信」「Photos」）：中断「月→日」的连续性
        _last_was_month = False

    return ctx


def calc_confidence(chosen_dt, ctx, source=None, has_hms=None):
    """结合目录核对和来源可靠性计算置信度。

    目录日期一致只能证明“时间线索互相印证”，不能把文件系统时间、
    仅日期时间或 00:00/12:00 占位时间提升成真实拍摄时间。
    """
    y, m, d = ctx.get('year'), ctx.get('month'), ctx.get('day')
    if y is None:
        conf, note = '低', '目录无日期信息'
    elif chosen_dt is None:
        return '低', f'目录日期 {y} 年，但无法解析文件时间'
    elif chosen_dt.year != y:
        conf, note = '低', f'目录年份 {y}，识别年份 {chosen_dt.year}'
    elif m is None:
        conf, note = '中', f'年份一致（{y} 年）'
    elif chosen_dt.month != m:
        conf, note = '中', f'年份一致，月份不一致（目录 {y} 年 {m} 月）'
    elif d is None:
        conf, note = '高', f'年月一致（{y} 年 {m} 月）'
    elif chosen_dt.day != d:
        conf, note = '中', f'年月一致，日期不一致（目录 {y}-{m:02d}-{d:02d}）'
    else:
        conf, note = '高', f'完全一致（{y}-{m:02d}-{d:02d}）'

    source = source or ""
    if source in ("文件创建时间", "文件修改时间"):
        conf = '低'
        note += "；文件系统时间只能作为推断"
    elif source == "文件夹日期":
        if conf == '高':
            conf = '中'
        note += "；日期来自文件夹，00:00:00 为时间占位"
    elif "实况照片配对" in source:
        if has_hms is False:
            if conf == '高':
                conf = '中'
            note += "；配对时间为 00:00 占位，时分秒未知"
        note += "；跟随实况照片配对"
    elif source == "视频内部时间":
        if conf == '高':
            conf = '中'
        note += "；采用视频内部次时间"
    elif source == "图片内部时间":
        note += "；采用图片 XMP/PNG 次时间"
    elif source == "大疆实况拍摄时间":
        note += "；采用 DJI 文件名第一段拍摄时间"
    elif source == "同目录相邻文件":
        if conf == '高':
            conf = '中'
        note += "；借用同目录相邻文件时间"
    elif "文件名" in source and has_hms is False:
        if conf == '高':
            conf = '中'
        note += "；文件名只有日期，时分秒是占位值"
    elif source == "手动指定" and has_hms is False:
        if conf == '高':
            conf = '中'
        note += "；仅指定日期，00:00:00 为时间占位"
    return conf, note


def is_reasonable_time(dt, min_year=None):
    """判断时间是否为合理的拍摄时间（剔除 1970/1980 等被污染的坏值）。

    min_year:
      - 指定年份：以此为下限（文件系统时间用 MIN_REASONABLE_YEAR=1991，
        因为文件系统时间容易被同步软件污染成 1970/1980）
      - None：沿用 MIN_REASONABLE_YEAR；文件名/目录名请显式传 min_year=MIN_ARCHIVE_YEAR
    上限统一为：当前时间 + 1 天（挡住未来时间）
    """
    if dt is None:
        return False
    low_year = MIN_REASONABLE_YEAR if min_year is None else min_year
    low = datetime.datetime(low_year, 1, 1)
    high = datetime.datetime.now() + datetime.timedelta(days=1)
    return low <= dt <= high


def is_reasonable_fs_time(dt):
    """文件系统时间专用：下限 1991（挡 1970/1980/1990 坏值）"""
    return is_reasonable_time(dt, min_year=MIN_REASONABLE_YEAR)


def is_reasonable_name_time(dt):
    """文件名/目录名时间专用：下限 1900（支持 19xx 老照片、扫描件）"""
    return is_reasonable_time(dt, min_year=MIN_ARCHIVE_YEAR)


def is_writable_target_time(dt, kind="image"):
    """检查目标时间是否可安全写入对应媒体类型。"""
    if not is_reasonable_time(dt, min_year=MIN_ARCHIVE_YEAR):
        return False
    if kind == "video" and dt < MIN_VIDEO_DATETIME:
        return False
    return True


def _effective_ext(entry):
    """返回条目最可靠的有效扩展名（优先真实格式，缺省回退文件名后缀）。"""
    return (entry.get("real_ext") or entry.get("ext") or "").lower()


def exact_folder_datetime(path, root_dir=None):
    """返回文件夹中精确到日的日期（当地时间 00:00:00）及目录上下文。"""
    ctx = extract_dir_context(path, root_dir)
    y, m, d = ctx.get("year"), ctx.get("month"), ctx.get("day")
    if y is None or m is None or d is None:
        return None, ctx
    try:
        folder_dt = datetime.datetime(y, m, d, 0, 0, 0)
    except ValueError:
        return None, ctx
    if not is_reasonable_name_time(folder_dt):
        return None, ctx
    return folder_dt, ctx


# ---------------------------------------------------------------------------
# 扫描
# ---------------------------------------------------------------------------
def scan_files(root_dir, progress_cb=None, cancel_flag=None, discover_cb=None):
    """
    递归扫描目录，返回
    (缺时间的文件列表, 已扫描总数, 已有时间文件数, 读取异常列表, 是否被取消)。

    最后一个返回值用于界面区分“扫描完整”与“用户取消后的部分结果”。
    discover_cb: 遍历目录阶段每发现 N 个媒体文件回调一次，避免大目录假死。
    每个缺时间文件条目：
    {
      'path': 完整路径,
      'name': 文件名,
      'ext': 扩展名,
      'kind': 'image'/'video',
      'fs_create': str,   # 文件系统创建时间
      'fs_modify': str,   # 文件系统修改时间
      'chosen': datetime, # 取较早的那个
    }
    """
    root = os.path.abspath(root_dir)
    # 收集所有目标文件
    targets = []
    cancelled = False
    discovered = 0
    scan_issues = []

    def _walk_error(err):
        path = getattr(err, "filename", None) or root
        scan_issues.append({
            "path": str(path),
            "reason": f"无法访问目录：{err}",
        })

    for dirpath, dirnames, filenames in os.walk(root, onerror=_walk_error):
        if cancel_flag is not None and cancel_flag.is_set():
            cancelled = True
            break
        # 跳过隐藏/系统目录（大小写不敏感）
        dirnames[:] = [d for d in dirnames
                       if not d.startswith(".")
                       and d.strip().lower() not in IGNORE_DIRS]
        for fn in filenames:
            if cancel_flag is not None and cancel_flag.is_set():
                cancelled = True
                break
            if fn.startswith("._"):
                continue
            ext = os.path.splitext(fn)[1].lower()
            if ext in IMAGE_EXTS or ext in VIDEO_EXTS:
                targets.append(os.path.join(dirpath, fn))
                discovered += 1
                if discover_cb and discovered % 500 == 0:
                    discover_cb(discovered)
        if cancelled:
            break
    if discover_cb and discovered and discovered % 500 != 0:
        discover_cb(discovered)

    total = len(targets)
    missing = []
    has_time = 0
    known_img_times = {}   # key -> (时间, cid)，记录已有拍摄时间的图片，供实况配对
    known_vid_times = {}   # key -> (时间, 扩展名, 大小, cid)，供反向实况配对
    dir_known_map = {}     # dir_norm -> [(name, chosen_dt, cid)]，供同目录相邻参考

    def _record_known(e):
        if e.get("_missing") or e.get("chosen") is None:
            return
        d_norm = os.path.normcase(os.path.normpath(os.path.dirname(e["path"])))
        dir_known_map.setdefault(d_norm, []).append((
            e.get("name") or os.path.basename(e["path"]),
            e["chosen"],
            (e.get("content_id") or "").strip().lower(),
        ))
        key = _pair_key_for_entry(e)
        if key is None:
            return
        if e.get("kind") == "image":
            known_img_times[key] = (
                e["chosen"], e.get("content_id") or "")
        elif e.get("kind") == "video":
            # 视频自带可信时间（Keys:CreationDate / QuickTime:CreateDate）
            known_vid_times[key] = (
                e["chosen"], _effective_ext(e), e.get("size") or 0,
                e.get("content_id"))

    def _consume_meta_data(data, paths):
        """处理一批 exiftool JSON 结果，并记录未返回结果的路径。"""
        nonlocal has_time
        seen = set()
        for d in data:
            if not isinstance(d, dict):
                continue
            source_file = _tag_value(d, "SourceFile")
            if source_file:
                source_norm = os.path.normcase(os.path.normpath(source_file))
                seen.add(source_norm)
            error = _tag_value(d, "Error")
            if error:
                scan_issues.append({
                    "path": source_file or "(未知文件)",
                    "reason": str(error),
                })
                continue
            e = _classify(d, root)
            if e is None:
                if source_file:
                    scan_issues.append({
                        "path": source_file,
                        "reason": "无法从 exiftool 结果识别文件",
                    })
                continue
            warning = _tag_value(d, "Warning")
            if warning and "FileName encoding must be specified" not in str(warning):
                e["_read_warning"] = str(warning)
            if e.get("_missing"):
                missing.append(e)
            else:
                has_time += 1
                _record_known(e)
        for path in paths:
            path_norm = os.path.normcase(os.path.normpath(path))
            if path_norm not in seen:
                scan_issues.append({
                    "path": path,
                    "reason": "exiftool 未返回该文件的元数据结果",
                })

    # 分批调用 exiftool（每批 200 个，避免参数文件过大）
    BATCH = 200
    for i in range(0, total, BATCH):
        if cancel_flag is not None and cancel_flag.is_set():
            cancelled = True
            break
        chunk = targets[i:i + BATCH]
        code, out, err = _read_meta(chunk, tags=READ_TAGS)

        # 关键：exiftool 只要遇到 1 个损坏文件就会返回非 0 退出码，
        # 但 stdout 里其余文件的 JSON 依然完整（坏文件带 "Error" 字段）。
        # 先尝试解析，能用就不降级——否则 200 个文件逐个重启 Perl 进程，
        # SMB 上会卡 1~2 分钟，而且用户点取消也没反应。
        data = None
        if out and out.strip():
            try:
                data = json.loads(out)
                if isinstance(data, dict):
                    data = [data]
            except Exception:
                data = None

        if data is not None:
            _consume_meta_data(data, chunk)
        else:
            # JSON 本身不可用时，先按 50 个一组重试；仍然失败才逐文件降级。
            # 这样单个坏文件不会让整批 200 个文件都重启一次 Perl 进程。
            SUB_BATCH = 50
            for sub_start in range(0, len(chunk), SUB_BATCH):
                if cancel_flag is not None and cancel_flag.is_set():
                    cancelled = True
                    break
                sub = chunk[sub_start:sub_start + SUB_BATCH]
                code2, out2, err2 = _read_meta(sub, tags=READ_TAGS)
                data2 = None
                if out2 and out2.strip():
                    try:
                        data2 = json.loads(out2)
                        if isinstance(data2, dict):
                            data2 = [data2]
                    except Exception:
                        data2 = None
                if data2 is not None:
                    _consume_meta_data(data2, sub)
                    continue
                # 最后才逐文件，随时响应取消
                for p in sub:
                    if cancel_flag is not None and cancel_flag.is_set():
                        cancelled = True
                        break
                    entry, issue = _scan_one(p, root)
                    if issue:
                        scan_issues.append(issue)
                    if entry is None:
                        continue
                    if entry.get("_missing"):
                        missing.append(entry)
                    else:
                        has_time += 1
                        _record_known(entry)
                if cancelled:
                    break
        if progress_cb:
            progress_cb(min(i + BATCH, total), total)

    if progress_cb and not cancelled:
        progress_cb(total, total)

    # 实况照片配对：同名图片(.HEIC/.JPG)+视频(.MOV) 应使用同一拍摄时间，
    # 否则相册无法把两者合并成 Live Photo。
    # known_img_times / known_vid_times 覆盖「一侧已有 EXIF 时间、不在 missing 列表」的情况。
    _pair_live_photos(missing, known_img_times, known_vid_times, root)
    _attach_dir_neighbor_hints(missing, dir_known_map)

    return missing, total, has_time, scan_issues, cancelled


# 实况照片的 MOV 部分通常只有 1~5MB；超过此值视为普通视频，不做强制对齐
LIVE_PAIR_MAX_MB = 50


def _is_live_video(ext, size, content_id=None):
    """判断视频是否可能是实况照片的 MOV 部分。"""
    if content_id:
        return ext in (".mov", ".qt", ".mp4", ".m4v")
    if ext not in (".mov", ".qt"):
        return False
    try:
        mb = float(size or 0) / (1024 * 1024)
    except (TypeError, ValueError):
        mb = 0
    return mb < LIVE_PAIR_MAX_MB


def _canonical_live_stem(stem):
    """归一化实况照片主文件名：兼容 iOS 编辑后的 IMG_E4001 与原视频 IMG_4001。"""
    low = (stem or "").lower()
    m = re.fullmatch(r'img_e(\d{4,})(.*)', low)
    if m:
        return f"img_{m.group(1)}{m.group(2)}"
    return low


def _pair_key_for_entry(entry):
    """实况照片配对键：同目录 + 归一化主文件名。

    ContentIdentifier 由 _pair_live_photos 第一遍按同目录 + cid 优先匹配；
    缺少一侧 cid 时在第二遍按同目录 + 归一化主名配对（含 IMG_E4001 ↔ IMG_4001），
    并在双方都有且不同时拒绝配对。
    """
    if entry.get("kind") == "video" and not _is_live_video(
            _effective_ext(entry), entry.get("size"), entry.get("content_id")):
        return None
    stem = os.path.splitext(entry["name"])[0]
    return ("name",
            os.path.normcase(os.path.normpath(os.path.dirname(entry["path"]))),
            _canonical_live_stem(stem))


def _apply_pair(entry, t, source, partner, root_dir=None, source_rank=0,
                placeholder=False):
    """把配对时间写入条目并重算置信度。

    placeholder=True 表示 t 是 00:00:00 的日期占位（例如文件夹日期），
    不能再按“精确到秒”计算高置信度。
    """
    entry["chosen"] = t
    entry["_source"] = source
    entry["_time_placeholder"] = bool(placeholder)
    entry["_date_from_name"] = False
    entry["_folder_date_auto"] = False
    entry["_folder_date_manual"] = False
    entry["_dropped_detail"] = []
    if source != "大疆实况拍摄时间":
        entry["_dji_export_mismatch"] = False
    if source == "大疆实况拍摄时间":
        entry["_note"] = "DJI 实况照片/视频统一为拍摄时间"
        entry["_picked_detail"] = (
            f"DJI 实况配对采用文件名第一段拍摄时间 "
            f"{t:%Y-%m-%d %H:%M:%S}")
    else:
        entry["_note"] = f"与同名{partner}时间对齐"
        entry["_picked_detail"] = (
            f"与同名{partner}时间对齐：{t:%Y-%m-%d %H:%M:%S}"
            + ("（00:00 为日期占位）" if placeholder else ""))
    entry["_pair"] = True
    entry["_pair_auto_safe"] = (source_rank >= 6 and not placeholder)
    ctx = extract_dir_context(entry["path"], root_dir)
    conf, conf_note = calc_confidence(
        t, ctx, source=source, has_hms=not placeholder)
    if source_rank <= _SOURCE_RANK["文件系统时间"]:
        conf = "低"
        conf_note += "；配对来源为文件系统时间，需人工核对"
    entry["confidence"] = conf
    entry["confidence_note"] = conf_note


# 时间来源可信度权重：数值越大越可信。实况配对时按它择优。
# 注意：文件夹日期是 00:00:00 的粗粒度日期，必须排在精确文件名/内部时间之后，
# 否则多日游目录会把第 2、3 天的精确拍摄时间拉回第一天凌晨。
_SOURCE_RANK = {
    "手动指定": 12,
    "大疆实况拍摄时间": 10,
    "文件名时间戳精确": 8,   # 文件名含时分秒
    "图片内部时间": 7,       # XMP/PNG 次时间通常仍接近真实拍摄
    "视频内部时间": 6,       # MediaCreateDate / UserData 残留时间
    "文件名时间戳日期": 5,   # 文件名只有日期
    "同目录相邻文件": 5,     # 人工指定借用同目录邻近文件时间
    "实况照片配对": 4,      # 已对齐过的结果
    "文件夹日期": 3,       # 粗粒度日期，00:00:00 占位
    "文件系统时间": 1,       # 创建/修改时间，最易被复制污染
}


def _source_rank(e):
    """给条目的时间来源打分（用于实况配对择优）"""
    if e.get("chosen") is None or not (e.get("_source") or ""):
        return 0
    s = e.get("_source") or ""
    if "手动指定" in s:
        return _SOURCE_RANK["手动指定"]
    if "大疆实况拍摄时间" in s:
        return _SOURCE_RANK["大疆实况拍摄时间"]
    if "同目录相邻文件" in s:
        return _SOURCE_RANK["同目录相邻文件"]
    if "文件夹日期" in s:
        return _SOURCE_RANK["文件夹日期"]
    if "实况照片配对" in s:
        return _SOURCE_RANK["实况照片配对"]
    if "图片内部时间" in s:
        return _SOURCE_RANK["图片内部时间"]
    if "视频内部时间" in s:
        return _SOURCE_RANK["视频内部时间"]
    if "文件名" in s:
        if e.get("name_time_uncertain"):
            return _SOURCE_RANK["文件名时间戳日期"]
        return (_SOURCE_RANK["文件名时间戳精确"] if e.get("name_has_hms")
                else _SOURCE_RANK["文件名时间戳日期"])
    return _SOURCE_RANK["文件系统时间"]


def is_safe_auto_source(entry):
    """默认自动勾选策略：只信任精确文件名、内部次时间或可靠实况配对。"""
    real_ext = (entry.get("real_ext") or entry.get("ext") or "").lower()
    if real_ext in RAW_EXTS:
        # RAW 涉及 MakerNotes/预览/校验和，默认必须人工确认
        return False
    source = entry.get("_source") or ""
    if "大疆实况拍摄时间" in source:
        return True
    if "文件名" in source:
        return (bool(entry.get("name_has_hms"))
                and not entry.get("name_time_uncertain"))
    if "内部时间" in source:
        return True
    if "实况照片配对" in source:
        return bool(entry.get("_pair_auto_safe"))
    return False


def has_year_conflict(entry):
    """目录年份与识别年份冲突时，不应自动勾选。"""
    note = entry.get("confidence_note") or ""
    return "目录年份" in note or "识别年份" in note


def _pair_live_photos(entries, known_img_times=None, known_vid_times=None,
                      root_dir=None):
    """实况照片配对（两遍扫描 + 双向择优）：让图片与实况 MOV 使用同一时间。

    分组规则：
      · 第一遍：同目录 + 相同非空 ContentIdentifier（兼容 iOS 编辑图 IMG_E4001.HEIC + IMG_4001.MOV 等）；
      · 第二遍：同目录 + 归一化主文件名（含 IMG_E4001 ↔ IMG_4001；若双方都有 cid 且不同则拒绝配对）；
      · 谁的时间更可信就听谁的，而不是无条件让视频跟随图片。

    防误伤：无 cid 时只有「.mov/.qt 且 < LIVE_PAIR_MAX_MB」的视频参与；
    带 cid 时允许 .mov/.qt/.mp4/.m4v。
    """
    real_img = dict(known_img_times) if known_img_times else {}
    real_vid = dict(known_vid_times) if known_vid_times else {}

    def _unpack_known_img(raw):
        if isinstance(raw, tuple):
            it = raw[0]
            icid = raw[1] if len(raw) > 1 else ""
        else:
            it, icid = raw, ""
        return it, (icid or "").strip().lower()

    def _pair_group(members, img_candidates, vid_candidates, check_cids=True):
        cids = set()
        for e in members:
            cid = (e.get("content_id") or "").strip().lower()
            if cid:
                cids.add(cid)
        for _, icid in img_candidates:
            if icid:
                cids.add(icid)
        for _, vcid in vid_candidates:
            if vcid:
                cids.add(vcid)
        if check_cids and len(cids) > 1:
            return

        kinds = {e.get("kind") for e in members if e.get("kind")}
        if img_candidates:
            kinds.add("image")
        if vid_candidates:
            kinds.add("video")
        if len(kinds) < 2:
            return

        for e in members:
            if e.get("kind") == "image" and vid_candidates:
                e["_external_live_partner"] = (
                    "视频", min(t for t, _ in vid_candidates))
            elif e.get("kind") == "video" and img_candidates:
                e["_external_live_partner"] = (
                    "图片", min(t for t, _ in img_candidates))

        cands = []
        for img_t, _ in img_candidates:
            cands.append((img_t, 9,
                          "实况照片配对（跟随同名图片）", "图片", False))
        for vid_t, _ in vid_candidates:
            cands.append((vid_t, 9,
                          "实况照片配对（跟随同名视频）", "视频", False))

        for e in members:
            if e.get("kind") == "video" and not _is_live_video(
                    _effective_ext(e), e.get("size"), e.get("content_id")):
                continue
            if e.get("chosen") is None:
                continue
            if e.get("_source") == "大疆实况拍摄时间":
                label, partner = "大疆实况拍摄时间", "大疆实况"
            else:
                label = ("实况照片配对（跟随同名视频）" if e.get("kind") == "video"
                         else "实况照片配对（跟随同名图片）")
                partner = "视频" if e.get("kind") == "video" else "图片"
            cands.append((e["chosen"], _source_rank(e), label, partner,
                          bool(e.get("_time_placeholder"))))

        if not cands:
            return

        best_t, best_rank, best_src, best_partner, best_placeholder = min(
            cands, key=lambda c: (-c[1], c[0]))

        for e in members:
            e_chosen = e.get("chosen")
            if (e_chosen is not None
                    and e_chosen.replace(microsecond=0) == best_t.replace(microsecond=0)
                    and bool(e.get("_time_placeholder")) == best_placeholder
                    and _source_rank(e) >= best_rank):
                continue
            if _source_rank(e) > best_rank:
                continue
            _apply_pair(
                e, best_t, best_src, best_partner, root_dir,
                source_rank=best_rank, placeholder=best_placeholder)

    # 第一遍：按「同目录 + 相同非空 ContentIdentifier」匹配
    paired_ids = set()
    cid_groups = {}
    for e in entries:
        if e.get("kind") == "video" and not _is_live_video(
                _effective_ext(e), e.get("size"), e.get("content_id")):
            continue
        cid = (e.get("content_id") or "").strip().lower()
        if not cid:
            continue
        d_norm = os.path.normcase(os.path.normpath(os.path.dirname(e["path"])))
        cid_groups.setdefault((d_norm, cid), []).append(e)

    cid_real_img = {}
    for k, raw in real_img.items():
        if not (isinstance(k, tuple) and len(k) >= 2):
            continue
        img_t, img_cid = _unpack_known_img(raw)
        if img_cid:
            cid_real_img.setdefault((k[1], img_cid), []).append((img_t, img_cid))

    cid_real_vid = {}
    for k, raw in real_vid.items():
        if not (isinstance(k, tuple) and len(k) >= 2):
            continue
        v_time, v_ext, v_size, v_cid = raw
        v_cid_l = (v_cid or "").strip().lower()
        if v_cid_l and _is_live_video(v_ext, v_size, v_cid_l):
            cid_real_vid.setdefault((k[1], v_cid_l), []).append((v_time, v_cid_l))

    for cid_key, members in cid_groups.items():
        img_cands = cid_real_img.get(cid_key, [])
        vid_cands = cid_real_vid.get(cid_key, [])
        kinds = {e.get("kind") for e in members if e.get("kind")}
        if img_cands:
            kinds.add("image")
        if vid_cands:
            kinds.add("video")
        if len(kinds) < 2:
            continue
        _pair_group(members, img_cands, vid_cands, check_cids=False)
        for e in members:
            paired_ids.add(id(e))

    # 第二遍：对剩余条目按「同目录 + 归一化主文件名（含 IMG_E* ↔ IMG_*）」匹配
    canon_real_img = {}
    for k, raw in real_img.items():
        ck = ((k[0], k[1], _canonical_live_stem(k[2]))
              if isinstance(k, tuple) and len(k) == 3 and k[0] == "name" else k)
        canon_real_img.setdefault(ck, []).append(_unpack_known_img(raw))

    canon_real_vid = {}
    for k, raw in real_vid.items():
        ck = ((k[0], k[1], _canonical_live_stem(k[2]))
              if isinstance(k, tuple) and len(k) == 3 and k[0] == "name" else k)
        v_time, v_ext, v_size, v_cid = raw
        v_cid_l = (v_cid or "").strip().lower()
        if _is_live_video(v_ext, v_size, v_cid_l):
            canon_real_vid.setdefault(ck, []).append((v_time, v_cid_l))

    groups = {}
    for e in entries:
        if id(e) in paired_ids:
            continue
        key = _pair_key_for_entry(e)
        if key is None:
            continue
        groups.setdefault(key, []).append(e)

    all_keys = set(groups) | set(canon_real_img) | set(canon_real_vid)
    for key in all_keys:
        members = groups.get(key) or []
        if not members:
            continue
        _pair_group(
            members,
            canon_real_img.get(key, []),
            canon_real_vid.get(key, []),
            check_cids=True)


def _attach_dir_neighbor_hints(missing, dir_known_map=None):
    """为缺时间条目补充同目录已知拍摄时间范围及自然序相邻文件参考。"""
    dir_pools = {}
    if dir_known_map:
        for d_norm, items in dir_known_map.items():
            pool = dir_pools.setdefault(d_norm, {})
            for name, dt, cid in items:
                if not name or dt is None:
                    continue
                pool[os.path.normcase(name)] = (
                    name, dt, (cid or "").strip().lower())

    for e in missing:
        dt = e.get("chosen")
        if dt is None or not is_safe_auto_source(e) or has_year_conflict(e):
            continue
        p = e.get("path") or ""
        name = e.get("name") or os.path.basename(p)
        if not p or not name:
            continue
        d_norm = os.path.normcase(os.path.normpath(os.path.dirname(p)))
        pool = dir_pools.setdefault(d_norm, {})
        pool.setdefault(
            os.path.normcase(name),
            (name, dt, (e.get("content_id") or "").strip().lower()))

    sorted_pools = {}
    for d_norm, pool in dir_pools.items():
        sorted_pools[d_norm] = sorted(
            pool.values(), key=lambda x: natural_sort_key(x[0]))

    for e in missing:
        for k in ("_dir_known_count", "_dir_known_min", "_dir_known_max",
                  "_neighbor_name", "_neighbor_dt"):
            e.pop(k, None)
        p = e.get("path") or ""
        name = e.get("name") or os.path.basename(p)
        if not p or not name:
            continue
        d_norm = os.path.normcase(os.path.normpath(os.path.dirname(p)))
        items = sorted_pools.get(d_norm)
        if not items:
            continue
        self_nk = os.path.normcase(name)
        self_canon = _canonical_live_stem(os.path.splitext(name)[0])
        self_cid = (e.get("content_id") or "").strip().lower()

        cands = []
        cand_keys = []
        for nb_name, nb_dt, nb_cid in items:
            if os.path.normcase(nb_name) == self_nk:
                continue
            nb_canon = _canonical_live_stem(os.path.splitext(nb_name)[0])
            if nb_canon == self_canon:
                continue
            if self_cid and nb_cid and self_cid == nb_cid:
                continue
            cands.append((nb_name, nb_dt))
            cand_keys.append(natural_sort_key(nb_name))
        if not cands:
            continue

        e["_dir_known_count"] = len(cands)
        e["_dir_known_min"] = min(dt for _, dt in cands)
        e["_dir_known_max"] = max(dt for _, dt in cands)

        self_key = natural_sort_key(name)
        pos = bisect.bisect_left(cand_keys, self_key)
        if pos == 0:
            nb_name, nb_dt = cands[0]
        elif pos >= len(cands):
            nb_name, nb_dt = cands[-1]
        else:
            prev_name, prev_dt = cands[pos - 1]
            next_name, next_dt = cands[pos]
            self_low = os.path.splitext(name)[0].lower()
            prev_pref = len(os.path.commonprefix(
                [self_low, os.path.splitext(prev_name)[0].lower()]))
            next_pref = len(os.path.commonprefix(
                [self_low, os.path.splitext(next_name)[0].lower()]))
            if next_pref > prev_pref:
                nb_name, nb_dt = next_name, next_dt
            else:
                nb_name, nb_dt = prev_name, prev_dt
        e["_neighbor_name"] = nb_name
        e["_neighbor_dt"] = nb_dt


def _kind_for_ext(ext):
    return "video" if (ext or "").lower() in _ALL_VIDEO_EXTS else "image"


def _scan_one(path, root_dir=None):
    """单文件读取（批量 JSON 不可用时的降级路径）。"""
    code, out, err = _read_meta([path], tags=READ_TAGS, timeout=120)
    if not out.strip():
        reason = (err or "").strip() or f"exiftool 退出码 {code}，没有返回数据"
        return None, {"path": path, "reason": reason}
    try:
        data = json.loads(out)
    except Exception as ex:
        return None, {"path": path, "reason": f"JSON 解析失败：{ex}"}
    if isinstance(data, list):
        data = data[0] if data else {}
    error = _tag_value(data, "Error")
    if error:
        return None, {"path": path, "reason": str(error)}
    entry = _classify(data, root_dir)
    if entry is None:
        return None, {"path": path, "reason": "无法从 exiftool 结果识别文件"}
    warning = _tag_value(data, "Warning")
    if warning and "FileName encoding must be specified" not in str(warning):
        entry["_read_warning"] = str(warning)
    return entry, None


def _classify(d, root_dir=None):
    """对单个 exiftool 结果分类，返回条目或 None。"""
    file_name = _tag_value(d, "FileName") or ""
    directory = _tag_value(d, "Directory") or ""
    path = d.get("SourceFile") or os.path.join(directory, file_name)
    # exiftool 返回的 SourceFile 在 Windows 下是正斜杠，统一成系统路径格式
    # （便于界面展示，也保证与 os.walk 得到的路径判等一致）
    if path:
        path = os.path.normpath(path)
    # 不再做 os.path.isfile(path)：os.walk 已确认文件存在、exiftool 也已成功读出
    # 该文件的 JSON（带 Error 的会在调用前被过滤）。在 SMB 上逐文件 stat 会产生
    # 数万次额外网络往返，去掉后扫描更快。
    if not path:
        return None
    ext = os.path.splitext(path)[1].lower()
    raw_real_ext = _tag_value(d, "FileTypeExtension") or ""
    clean_real = str(raw_real_ext).strip().lower().lstrip(".")
    real_ext = ("." + clean_real) if clean_real else ""
    ext = ext or real_ext
    detect_ext = real_ext or ext
    kind = _kind_for_ext(detect_ext)
    write_supported = detect_ext in IMAGE_EXTS or detect_ext in VIDEO_EXTS

    # 扩展名与实际文件头是否一致（微信/QQ 常见 .jpg 实为 PNG，写入会报错）
    ext_mismatch = False
    if real_ext and real_ext not in ("", "."):
        # 同族扩展名视为一致，避免误报
        families = [
            {".jpg", ".jpeg", ".jpe"},
            {".tif", ".tiff"},
            {".heic", ".heif"},
            {".mp4", ".m4v", ".mov", ".qt"},
        ]
        same_family = any(ext in fam and real_ext in fam for fam in families)
        if not same_family and ext != real_ext:
            ext_mismatch = True

    # 按元数据组读取。未限定组时，ExifTool 可能让 XMP:CreateDate 覆盖
    # QuickTime:CreateDate，导致主时间仍为 0000 的视频被误判为“已有时间”。
    exif_orig = _first_valid_tag(d, "DateTimeOriginal", groups={"ExifIFD"})
    exif_create = _first_valid_tag(d, "CreateDate", groups={"ExifIFD"})
    xmp_orig = _first_valid_tag(
        d, "DateTimeOriginal", groups={"XMP-exif"})
    xmp_create = _first_valid_tag(
        d, "CreateDate", groups={"XMP-xmp"})
    xmp_date_created = _first_valid_tag(
        d, "DateCreated", groups={"XMP-photoshop"})
    png_create = _first_valid_tag(d, "CreationTime", groups={"PNG"})
    quicktime_create = _first_valid_tag(
        d, "CreateDate", groups={"QuickTime"})
    keys_create = _first_valid_tag(d, "CreationDate", groups={"Keys"})
    user_orig = _first_valid_tag(
        d, "DateTimeOriginal", groups={"UserData"})
    media_create = _first_valid_tag(
        d, "MediaCreateDate",
        groups={g for g in {k.split(":", 1)[0] for k in d if ":" in k}
                if g.startswith("Track")})
    track_create = _first_valid_tag(
        d, "TrackCreateDate",
        groups={g for g in {k.split(":", 1)[0] for k in d if ":" in k}
                if g.startswith("Track")})

    if kind == "image":
        if detect_ext == ".gif":
            # GIF 不支持 EXIF，只能写 XMP。重新扫描时若仍只看 EXIF，
            # 已写入的 GIF 会永远被判成“缺拍摄时间”，导致反复重写。
            has = bool(xmp_orig or xmp_create or xmp_date_created)
            existing_dt = parse_exif_time(
                xmp_orig or xmp_create or xmp_date_created)
        else:
            has = bool(exif_orig or exif_create)
            existing_dt = parse_exif_time(exif_orig or exif_create)
        internal_raw = xmp_orig or xmp_create or xmp_date_created or png_create
        internal_time = parse_exif_time(internal_raw)
        internal_source = "图片内部时间"
    else:
        # Google Photos/Windows 最常读 QuickTime:CreateDate。Keys/XMP/Track
        # 即使有效，也只作为修复来源，不再把主 QuickTime 字段缺失的视频跳过。
        has = bool(quicktime_create)
        existing_dt = parse_exif_time(quicktime_create)
        internal_raw = (keys_create or user_orig or media_create
                        or track_create or xmp_create or xmp_orig)
        internal_time = parse_exif_time(internal_raw)
        internal_source = "视频内部时间"

    fs_create = _tag_value(d, "FileCreateDate") or ""
    fs_modify = _tag_value(d, "FileModifyDate") or ""

    # 文件夹来源：当前文件夹名 + 上一级文件夹名
    dir_name, parent_name = extract_dir_names(path)

    # 文件名时间（返回 时间 + 是否含精确时分秒）
    base_name = os.path.basename(path)
    dji_info = parse_dji_fly_photo_name(base_name)
    wechat_info = parse_wechatimage_ticks_name(base_name)
    name_time, name_has_hms = extract_time_from_name(base_name)
    name_time_uncertain = name_time_is_uncertain(base_name, name_time)

    # 文件大小（优先用 exiftool 返回的 FileSize，没有则用 os.stat）
    size = _tag_value(d, "FileSize")
    if size is None:
        try:
            size = os.path.getsize(path)
        except OSError:
            size = 0
    else:
        try:
            size = int(size)
        except (TypeError, ValueError):
            try:
                size = os.path.getsize(path)
            except OSError:
                size = 0

    read_warning = _tag_value(d, "Warning")
    if read_warning and "FileName encoding must be specified" in str(read_warning):
        read_warning = ""

    entry = {
        "path": path,
        "name": os.path.basename(path),
        "ext": ext,
        "real_ext": real_ext,
        "ext_mismatch": ext_mismatch,
        "write_supported": write_supported,
        "kind": kind,
        "fs_create": fs_create,
        "fs_modify": fs_modify,
        "chosen": existing_dt,       # 已有时间也记录下来，供实况照片配对使用
        "content_id": _tag_value(d, "ContentIdentifier") or "",
        "dir_name": dir_name,
        "parent_name": parent_name,
        "name_time": name_time,
        "name_has_hms": name_has_hms,
        "name_time_uncertain": name_time_uncertain,
        "name_time_kind": name_time_semantics(base_name),
        "dji_capture_time": dji_info.get("capture") if dji_info else None,
        "dji_export_time": dji_info.get("export") if dji_info else None,
        "dji_sequence": dji_info.get("sequence") if dji_info else "",
        "wechat_ticks": wechat_info.get("ticks") if wechat_info else None,
        "name_time_code": (
            "Windows/.NET DateTime.Ticks（按本地时间）"
            if wechat_info else ""),
        "size": size,
        "_read_warning": read_warning,
    }

    # DJI Fly 的 MOV QuickTime 时间可能记录批量导出生成时间。若它与文件名
    # 末尾 Unix 时间吻合、却与第一段拍摄时间明显不同，则需要重写两边。
    dji_export_mismatch = False
    if dji_info and existing_dt is not None:
        export_delta = abs(
            (existing_dt - dji_info["export"]).total_seconds())
        capture_delta = abs(
            (existing_dt - dji_info["capture"]).total_seconds())
        dji_export_mismatch = export_delta <= 15 and capture_delta >= 30
    entry["_dji_export_mismatch"] = dji_export_mismatch
    entry["_dji_original_internal"] = existing_dt

    if has and not dji_export_mismatch:
        entry["_missing"] = False
        return entry

    # ---- 缺时间：智能决定用哪个来源 ----
    c = parse_exif_time(fs_create)
    m = parse_exif_time(fs_modify)
    fname = name_time

    fs_candidates = []
    if c is not None and is_reasonable_fs_time(c):
        fs_candidates.append(("文件创建时间", c))
    if m is not None and is_reasonable_fs_time(m):
        fs_candidates.append(("文件修改时间", m))
    # XMP/PNG/Keys/Media 等次时间仍比复制时间可靠，但不能替代主字段。
    # 这里不能用文件系统时间的 1991 下限，否则 1985/1990 的真实老照片内部时间
    # 会被丢弃，反而让文件系统时间胜出。
    if internal_time is not None and is_reasonable_internal_time(internal_time):
        fs_candidates.append((internal_source, internal_time))

    valid_fname = fname is not None and is_reasonable_name_time(fname)

    # 被剔除的异常时间（逐条记录原因，备注里要给用户看清楚）
    now_high = datetime.datetime.now() + datetime.timedelta(days=1)
    dropped_detail = []
    for label, t, is_name in (("文件创建时间", c, False),
                              ("文件修改时间", m, False),
                              ("文件名时间", fname, True)):
        if t is None:
            continue
        low = MIN_ARCHIVE_YEAR if is_name else MIN_REASONABLE_YEAR
        if t.year < low:
            dropped_detail.append(f"{label} {t:%Y-%m-%d %H:%M} 早于 {low} 年")
        elif t > now_high:
            dropped_detail.append(f"{label} {t:%Y-%m-%d %H:%M} 晚于今天（未来时间）")
    if (internal_time is not None
            and not is_reasonable_internal_time(internal_time)):
        dropped_detail.append(
            f"{internal_source} {internal_time:%Y-%m-%d %H:%M} 为默认空值或超出合理范围")
    dropped = len(dropped_detail)

    source = ""
    chosen = None
    picked_detail = ""
    date_from_name = bool(valid_fname)

    if valid_fname and name_has_hms:
        # 规则1：文件名含精确时分秒 → 文件名最可信（文件系统时间易被复制/解压污染）
        if dji_info:
            source, chosen = "大疆实况拍摄时间", fname
            picked_detail = (
                f"DJI 文件名第一段为拍摄时间 {fname:%Y-%m-%d %H:%M:%S}；"
                f"末尾 Unix 时间 {dji_info['export']:%Y-%m-%d %H:%M:%S} "
                "判定为导出/生成时间")
        elif wechat_info:
            source, chosen = "文件名时间戳", fname
            picked_detail = (
                f"WeChatImage 18 位 Windows/.NET ticks 按本地时间换算为 "
                f"{fname:%Y-%m-%d %H:%M:%S}；"
                "该时间通常表示微信保存、接收或生成文件的时间")
        else:
            source, chosen = "文件名时间戳", fname
            picked_detail = (f"文件名含精确时分秒 {fname:%Y-%m-%d %H:%M:%S}；"
                             "规则①：文件名优先，不采用可能被复制污染的文件系统时间")
    elif valid_fname:
        # 规则2：文件名只有日期（00:00:00）→ 若文件系统时间在同一天，
        #        用同一天的时分秒补齐；优先使用图片/视频内部时间。
        same_day = [(s, t) for s, t in fs_candidates if t.date() == fname.date()]
        same_day_internal = [
            (s, t) for s, t in same_day
            if s in ("图片内部时间", "视频内部时间")
        ]
        pool = same_day_internal or same_day
        if pool:
            s, t = min(pool, key=lambda x: x[1])
            source, chosen = s, t
            picked_detail = (f"文件名只有日期 {fname:%Y-%m-%d}，与{s}同一天；"
                             f"改用 {t:%H:%M:%S} 以保留真实时分秒（避免写成 00:00:00）")
        else:
            source, chosen = "文件名时间戳", fname
            picked_detail = (f"文件名只有日期 {fname:%Y-%m-%d}，没有同一天的文件系统时间可补时分秒；"
                             "时分秒只能按 00:00:00 写入")
    elif fs_candidates:
        # 规则3：文件名没时间 → 内部时间优先；没有内部时间才取文件系统较早者。
        # 不能把内部时间和文件系统时间放在一起全局 min，否则更可靠的 XMP/Media
        # 时间会被“恰好更早”的复制时间击败。
        internal_candidates = [
            (s, t) for s, t in fs_candidates
            if s in ("图片内部时间", "视频内部时间")
        ]
        fs_only_candidates = [
            (s, t) for s, t in fs_candidates
            if s not in ("图片内部时间", "视频内部时间")
        ]
        pool = internal_candidates or fs_only_candidates
        s, t = min(pool, key=lambda x: x[1])
        source, chosen = s, t
        if s == "视频内部时间":
            picked_detail = (f"视频主标签（QuickTime:CreateDate / Keys:CreationDate）无效，"
                             f"采用容器内部时间 {t:%Y-%m-%d %H:%M:%S}（转码前残留，通常接近真实拍摄时间）")
        elif s == "图片内部时间":
            picked_detail = (f"EXIF 主拍摄时间缺失，采用图片 XMP/PNG 次时间 "
                             f"{t:%Y-%m-%d %H:%M:%S}")
        else:
            picked_detail = (f"文件名无可用时间，取{s} {t:%Y-%m-%d %H:%M:%S}；"
                             "文件系统时间可能已被复制/下载/解压刷新")

    # 精确到日的文件夹日期只能作为“没有更精确来源”时的兜底：
    # 不允许覆盖文件名（哪怕只有日期）、XMP/PNG 内部时间、DJI 时间或 QuickTime 时间。
    # 多日游目录的文件夹日期只是第一天，覆盖第 2/3 天的精确拍摄时间会造成明显错误。
    folder_dt, _folder_ctx = exact_folder_datetime(path, root_dir)
    folder_date_range = _folder_date_range_hint(path, root_dir)
    folder_previous_source = source
    folder_previous_chosen = chosen
    folder_auto_used = False
    folder_range_blocked = (
        folder_date_range
        and chosen is not None
        and folder_dt is not None
        and 0 <= (chosen.date() - folder_dt.date()).days <= 31
    )
    folder_can_override = (
        chosen is None
        or (source in ("文件创建时间", "文件修改时间") and not date_from_name)
    ) and not folder_range_blocked
    if (folder_dt is not None and folder_can_override
            and (chosen is None or folder_dt.date() < chosen.date())):
        folder_auto_used = True
        source = "文件夹日期"
        chosen = folder_dt
        entry["_folder_date_auto"] = True
        entry["_folder_date_early"] = folder_previous_chosen is not None
        if folder_previous_chosen is None:
            picked_detail = (
                f"没有其他可用日期，采用精确文件夹日期 "
                f"{folder_dt:%Y-%m-%d}，时间按 00:00:00")
        else:
            picked_detail = (
                f"精确文件夹日期 {folder_dt:%Y-%m-%d} 早于原候选 "
                f"{folder_previous_source or '未知来源'} "
                f"{folder_previous_chosen:%Y-%m-%d %H:%M:%S}；"
                "时间按当天 00:00:00")
    entry["folder_exact_date"] = folder_dt
    entry["_folder_date_range"] = folder_date_range

    if kind == "video" and chosen is not None and chosen < MIN_VIDEO_DATETIME:
        dropped_detail.append(
            f"{source or '候选时间'} {chosen:%Y-%m-%d %H:%M} 早于 QuickTime 1904 年纪元限制")
        chosen = None
        source = ""

    if chosen is None:
        entry["chosen"] = None
        entry["_missing"] = True
        entry["_note"] = "无可用的合理时间"
        entry["_source"] = ""
        entry["_picked_detail"] = "文件名、文件创建时间、文件修改时间全部不可用或超出合理范围"
        entry["_dropped_detail"] = dropped_detail
        entry["confidence"] = ""
        entry["confidence_note"] = ""
        return entry

    entry["chosen"] = chosen
    entry["_source"] = source
    entry["_time_placeholder"] = (
        source == "文件夹日期"
        or (source == "文件名时间戳" and not name_has_hms)
    )
    entry["_date_from_name"] = date_from_name
    entry["_missing"] = True
    entry["_picked_detail"] = picked_detail
    entry["_dropped_detail"] = dropped_detail
    notes = []
    if dropped:
        notes.append(f"已剔除 {dropped} 个异常时间")
    if ext_mismatch:
        notes.append(f"扩展名({ext})与实际格式({real_ext})不符")
    if not write_supported:
        notes.append(f"真实格式 {real_ext} 暂不支持写入")
    if dji_export_mismatch:
        notes.append(
            f"DJI 视频内部时间 {existing_dt:%H:%M:%S} 为导出时间，"
            f"将改为拍摄时间 {chosen:%H:%M:%S}")
    if folder_auto_used:
        notes.append(
            f"采用精确文件夹日期 {folder_dt:%Y-%m-%d}，时间按 00:00:00")
    entry["_note"] = "；".join(notes)

    # 置信度
    ctx = extract_dir_context(path, root_dir)
    conf, conf_note = calc_confidence(
        chosen, ctx, source=source, has_hms=name_has_hms)
    if (date_from_name and source in ("文件创建时间", "文件修改时间")
            and conf == "低"):
        # 日期已经由文件名确认，只是时分秒借用了同天文件系统时间；
        # 不应再按“纯文件系统时间”显示为低置信，但仍不会自动勾选。
        conf = "中"
        conf_note += "；日期由文件名确认，时分秒借用文件系统时间"
    if name_time_uncertain and "文件名" in source:
        if conf == "高":
            conf = "中"
        conf_note += "；10 位裸时间戳可能只是编号，建议人工核对"
    entry["confidence"] = conf
    entry["confidence_note"] = conf_note
    return entry


# 备注列的分类前缀（便于用户快速定位问题）
NOTE_CATS = ("状态", "来源", "剔除", "目录", "同目录", "建议")


def note_text(e, checked=None):
    """生成条目的详细备注（多分类）：

      【状态】为什么被勾选 / 为什么不被勾选
      【来源】采用哪个时间、为什么选它
      【剔除】哪些时间被丢弃、丢弃原因
      【目录】目录日期与识别结果的比对结论
      【建议】需要人工处理的下一步动作

    checked: 当前是否被勾选（None 表示仅按置信度描述，用于非界面场景）
    """
    parts = []
    conf = e.get("confidence") or ""

    # ① 状态（真实反映当前勾选情况）
    if e.get("_written"):
        parts.append("【状态】已写入完成，无需重复写入")
    elif e.get("ext_mismatch"):
        parts.append("【状态】未勾选：扩展名与实际格式不符，写入必然报错")
    elif not e.get("write_supported", True):
        parts.append(f"【状态】未勾选：真实格式 {e.get('real_ext')} 暂不支持写入")
    elif e.get("chosen") is None:
        parts.append("【状态】未勾选：没有任何可用的合理时间")
    elif checked is True:
        if conf == "低":
            parts.append("【状态】已勾选：低置信度（手动勾选），写入前请确认")
        elif conf == "中":
            parts.append("【状态】已勾选：中置信度，建议抽查")
        elif conf == "高":
            parts.append("【状态】已勾选：高置信度，可直接写入")
        else:
            parts.append("【状态】已勾选：可写入")
    elif checked is False:
        if conf == "低":
            parts.append("【状态】未勾选：低置信度，核对备注后手动勾选")
        else:
            parts.append("【状态】未勾选：可写入，但当前未勾选")
    else:
        parts.append("【状态】可写入")

    # ② 来源
    src = e.get("_source") or ""
    if src:
        det = e.get("_picked_detail") or ""
        semantics = e.get("name_time_kind") if "文件名" in src else ""
        label = src + (f"（{semantics}）" if semantics else "")
        parts.append("【来源】" + label + (f" —— {det}" if det else ""))
    else:
        parts.append("【来源】无可用来源" +
                     (f" —— {e.get('_picked_detail')}" if e.get("_picked_detail") else ""))

    # ③ 剔除
    dd = e.get("_dropped_detail") or []
    if dd:
        parts.append("【剔除】" + "；".join(dd))

    # ④ 目录比对
    cn = e.get("confidence_note") or ""
    if cn:
        parts.append("【目录】" + cn)

    # ④-b 同目录其他文件已知拍摄时间提示
    nb_count = e.get("_dir_known_count") or 0
    nb_min = e.get("_dir_known_min")
    nb_max = e.get("_dir_known_max")
    nb_name = e.get("_neighbor_name") or ""
    nb_dt = e.get("_neighbor_dt")
    if nb_count and nb_min is not None and nb_max is not None:
        if nb_min.replace(microsecond=0) == nb_max.replace(microsecond=0):
            span = nb_min.strftime("%Y-%m-%d %H:%M:%S")
        else:
            span = (f"{nb_min:%Y-%m-%d %H:%M:%S} ~ "
                    f"{nb_max:%Y-%m-%d %H:%M:%S}")
        nb_part = (
            f"；最近相邻：{nb_name}（{nb_dt:%Y-%m-%d %H:%M:%S}）"
            if nb_name and nb_dt is not None else "")
        parts.append(f"【同目录】共 {nb_count} 个已知时间文件：{span}{nb_part}")

    # ⑤ 建议
    tips = []
    real_ext = (e.get("real_ext") or e.get("ext") or "").lower()
    if real_ext in RAW_EXTS:
        tips.append("RAW 格式默认不自动勾选；请先备份，并确认相册/相机软件能接受元数据修改")
    if e.get("_folder_date_range"):
        tips.append("目录名像多日行程/日期区间，文件夹日期只是行程起点，请人工确认")
    if e.get("name_time_uncertain"):
        tips.append("10 位裸时间戳可能只是 QQ 号/订单号，请核对文件名来源")
    if e.get("ext_mismatch"):
        tips.append(f"把扩展名 {e.get('ext')} 改为真实格式 {e.get('real_ext')} 后可正常写入")
    if not e.get("write_supported", True) and not e.get("ext_mismatch"):
        tips.append(f"真实格式 {e.get('real_ext')} 暂不支持，请跳过或用其他工具处理")
    if e.get("chosen") is None and not e.get("_written"):
        hint = "右键「手动指定拍摄时间」或「使用【文件夹日期】」补上时间"
        if nb_dt is not None:
            hint += "，也可「借用同目录相邻文件时间」"
        tips.append(hint)
    if e.get("confidence") == "低" and e.get("chosen") is not None and not e.get("ext_mismatch"):
        hint = "右键改用【文件名时间】/【文件夹日期】/手动指定，再勾选写入"
        if nb_dt is not None and not e.get("_written"):
            hint = "右键改用【文件名时间】/【文件夹日期】/「借用同目录相邻文件时间」/手动指定，再勾选写入"
        tips.append(hint)
    if e.get("_pair"):
        tips.append("实况照片：与同名文件保持同一时间才能被相册合并")
    if e.get("_unsynced_external_partner"):
        p_kind, p_dt = e["_unsynced_external_partner"]
        tips.append(
            f"同名实况照片另一半（{p_kind}）已有内部时间 "
            f"{p_dt:%Y-%m-%d %H:%M:%S}（不在待修复列表中），"
            "两者时间不一致可能导致相册无法合并")
    if e.get("kind") == "video" and e.get("_source") == "视频内部时间":
        tips.append("该视频主时间标签已被清零，写入后将补齐 QuickTime 全组标签")
    if e.get("kind") == "image" and e.get("_source") == "图片内部时间":
        tips.append("图片缺少 EXIF 主时间，将采用现有 XMP/PNG 时间补齐 EXIF")
    if e.get("_read_warning"):
        tips.append("元数据读取有警告：" + str(e.get("_read_warning"))[:120])
    if e.get("_dji_export_mismatch"):
        tips.append(
            "DJI 视频内部时间判定为批量导出时间；将和配对图片一起改为文件名第一段拍摄时间")
    if tips:
        parts.append("【建议】" + "；".join(tips))

    return " ｜ ".join(parts)


# 三个时间来源列的统一配色（表头色带 + 详情区共用）
_TIME_COLORS = {
    "nametime": "#2e7d32",   # 绿：文件名时间
    "create": "#1565c0",     # 蓝：文件创建时间
    "modify": "#ef6c00",     # 橙：文件修改时间
}

# 时间来源 → 简短名称（列表备注列用）
_SRC_SHORT = {
    "文件名时间戳": "文件名",
    "大疆实况拍摄时间": "大疆实况",
    "文件创建时间": "创建时间",
    "文件修改时间": "修改时间",
    "图片内部时间": "图片内部",
    "视频内部时间": "视频内部",
    "文件夹日期": "文件夹日期",
    "同目录相邻文件": "相邻文件",
    "手动指定": "手动指定",
    "手动指定（时间偏移）": "时间偏移",
    "实况照片配对（跟随同名图片）": "实况配对·图",
    "实况照片配对（跟随同名视频）": "实况配对·视频",
}

# 表头文字（_build_ui / _sort_by / _start_scan 共用，避免重复维护）
COLUMN_HEADERS = {
    "sel": "选择",
    "name": "文件名",
    "kind": "类型",
    "confidence": "置信度",
    "source": "时间来源",
    "nametime": "文件名时间",
    "create": "文件创建时间",
    "modify": "文件修改时间",
    "chosen": "将写入的拍摄时间",
    "size": "文件大小",
    "folders": "文件夹来源",
    "note": "备注（摘要，选中行看下方详情）",
}


def _fmt_time_str(s):
    """把 exiftool 返回的时间串统一成 YYYY-MM-DD HH:MM:SS（解析失败则原样返回）"""
    dt = parse_exif_time(s)
    return dt.strftime("%Y-%m-%d %H:%M:%S") if dt else (s or "")


def _time_cells(e):
    """生成三个时间单元格文本与来源文本；被采用的那一项前缀 ★。

    返回 (文件名时间, 创建时间, 修改时间, 时间来源)
    """
    nt = e.get("name_time")
    nametime_s = nt.strftime("%Y-%m-%d %H:%M:%S") if nt else ""
    create_s = _fmt_time_str(e.get("fs_create", ""))
    modify_s = _fmt_time_str(e.get("fs_modify", ""))
    src = e.get("_source") or ""
    src_s = src
    if "文件名" in src and e.get("name_time_kind"):
        src_s += " · " + e["name_time_kind"]

    if src and ("文件名" in src or src == "大疆实况拍摄时间"):
        # DJI 的时间同样来自文件名第一段，应在“文件名时间”列标 ★，
        # 而不是只把 ★ 放在来源列。
        if nametime_s:
            nametime_s = "★ " + nametime_s
        else:
            src_s = "★ " + src
    elif src and "创建" in src:
        if create_s:
            create_s = "★ " + create_s
        else:
            src_s = "★ " + src
    elif src and "修改" in src:
        if modify_s:
            modify_s = "★ " + modify_s
        else:
            src_s = "★ " + src
    elif src:
        # 视频内部时间 / 文件夹日期 / 手动指定 / 实况配对：不在三列里，★ 标在来源列
        src_s = "★ " + src
    return nametime_s, create_s, modify_s, src_s


def note_short(e, checked=None):
    """列表里显示的 20~30 字摘要；完整说明见下方详情区（note_text）"""
    if e.get("_written"):
        return "已写入 · 无需重写"
    conf = e.get("confidence") or ""
    src = e.get("_source") or ""
    short = _SRC_SHORT.get(src, src)
    if "文件名" in src and e.get("name_time_kind"):
        short = e.get("name_time_kind")

    parts = []
    if e.get("ext_mismatch"):
        parts.append(f"未勾选·扩展名不符({e.get('ext')}→{e.get('real_ext')})")
    elif not e.get("write_supported", True):
        parts.append(f"未勾选·格式不支持({e.get('real_ext')})")
    elif e.get("chosen") is None:
        parts.append("未勾选·无可用时间")
    elif checked is False:
        parts.append(f"未勾选·{conf or '待定'}置信")
    elif checked is True:
        parts.append(f"{conf or ''}置信·已勾选")
    else:
        parts.append(conf or "可写入")

    if short and e.get("chosen") is not None:
        parts.append("用" + short)
    if e.get("_dropped_detail"):
        parts.append(f"剔除{len(e['_dropped_detail'])}项")
    if "不一致" in (e.get("confidence_note") or ""):
        parts.append("目录冲突")
    return "｜".join(parts)


# ---------------------------------------------------------------------------
# 写入
# ---------------------------------------------------------------------------
# 每批处理的文件数（批量写入/验证，减少 exiftool 进程启动开销）
WRITE_BATCH = 50        # 图片每批数量
VIDEO_BATCH = 3         # 小视频每批数量（视频需整体重写，SMB 上要小批）
VIDEO_SOLO_MB = 200     # 超过此大小(MB)的视频，单个文件单独处理，防超时


def _attribute_errors(stderr_text, batch, err_map, norm):
    """把 exiftool 的报错按文件逐一归因。

    exiftool 的报错行形如：
        Error: Not a valid JPG (looks more like a PNG) - /path/to/a.jpg
    只把能定位到具体文件的错误记到该文件；定位不到的错误一律丢弃，
    避免出现「一张图报错，同批 50 张全部显示同一条错误」的张冠李戴。
    """
    import re
    valid = {norm(e["path"]) for e in batch}
    for ln in (stderr_text or "").splitlines():
        ln = ln.strip()
        if not ln:
            continue
        if ("perl: warning:" in ln or "LC_ALL" in ln or "LANG" in ln
                or "supported and installed" in ln or "Falling back" in ln):
            continue
        # 逐个尝试行内每个 " - " 分隔点：文件名/目录名本身可能含 " - "
        # （如「2023-05-01 - 旅游/IMG_001 - 副本.jpg」），只认能对上批次路径的那个
        sep = " - "
        pos = ln.find(sep)
        matched = False
        while pos != -1:
            msg, p = ln[:pos].strip(), ln[pos + len(sep):].strip()
            k = norm(p)
            if k in valid:
                # 同一文件多行错误时保留第一行（通常是根因）
                err_map.setdefault(k, msg[:200])
                matched = True
                break
            pos = ln.find(sep, pos + 1)
        if matched:
            continue


def write_times(entries, progress_cb=None, cancel_flag=None, verify_cb=None,
                verify_progress_cb=None, sync_progress_cb=None,
                sync_mtime=False):
    """
    把 chosen 时间批量写入文件元数据（不备份模式）。

    参数：
      progress_cb: 写入进度回调 (done, total)
      verify_cb  : 进入读回校验阶段时回调，用于更新界面状态文字
      verify_progress_cb: 读回校验进度回调 (done, total)
      sync_progress_cb  : 修改时间同步进度回调 (done, total)
      cancel_flag: 取消标志
      sync_mtime : 写入并校验成功后，把文件系统修改时间(mtime)也对齐为拍摄时间
                   （NAS/网盘/Win 资源管理器按修改时间排序才会正确）

    返回 dict：
      {'ok': 成功数, 'fails': [(路径, 原因), ...], 'ok_paths': set(),
       'cancelled': 因取消未处理的条数, 'utime_fails': [(路径, 原因), ...]}
    """
    fails = []
    total = len(entries)

    # 过滤掉无可用时间的条目
    todo = []
    for e in entries:
        if e.get("chosen") is None:
            fails.append((e["path"], e.get("_note") or "无可用时间"))
        else:
            todo.append(e)

    if not todo:
        return {"ok": 0, "fails": fails, "ok_paths": set(),
                "cancelled": 0, "utime_fails": [],
                "utime_cancelled": 0, "fs_snapshots": {}}

    todo_total = len(todo)          # 取消时用来计算「未处理」数量
    done_count = 0
    per_file_errors = {}   # normpath -> 该文件自己的错误信息（逐行归因，绝不整批捆绑）
    readonly_modes = {}    # normpath -> 原始 st_mode（原本只读的文件，写 mtime 时要临时解除）
    processed = []         # 真正执行过的条目（按执行顺序记录），取消时凭它判定已写对象

    # 路径归一化（兼容 exiftool 返回的正/反斜杠差异）
    def _norm(p):
        return os.path.normcase(os.path.normpath(p))

    # ---- 图片 / 视频分流 ----
    # 视频（尤其大视频）在 SMB 上需要整体读一遍写一遍，若和图片混在一批
    # 极易把整批拖到超时。策略：
    #   · 图片：按 WRITE_BATCH 批量
    #   · 小视频（< VIDEO_SOLO_MB）：按 VIDEO_BATCH 小批
    #   · 大视频（>= VIDEO_SOLO_MB）：单个文件单独一次调用
    img_items = [e for e in todo if e.get("kind") != "video"]
    vid_items = [e for e in todo if e.get("kind") == "video"]

    def _chunks(items, size):
        for i in range(0, len(items), size):
            yield items[i:i + size]

    plan = []   # 每个元素是一批（list[entry]）
    plan.extend(_chunks(img_items, WRITE_BATCH))

    small_vid, big_vid = [], []
    for v in vid_items:
        try:
            mb = float(v.get("size") or 0) / (1024 * 1024)
        except (TypeError, ValueError):
            mb = 0
        if mb >= VIDEO_SOLO_MB:
            big_vid.append(v)
        else:
            small_vid.append(v)
    plan.extend(_chunks(small_vid, VIDEO_BATCH))
    for v in big_vid:
        plan.append([v])   # 大视频单独一批

    # ---- 分批写入 ----
    cancelled = False
    for batch in plan:
        if cancel_flag is not None and cancel_flag.is_set():
            cancelled = True
            break

        lines = []
        for e in batch:
            ts = e["chosen"].strftime("%Y:%m:%d %H:%M:%S")
            tz_str = _local_tz_str_for(e["chosen"])
            ts_iso = e["chosen"].strftime("%Y-%m-%dT%H:%M:%S") + tz_str
            # 注意：-execute 会重置所有全局选项（-P / -overwrite_original /
            # -api 都会被清空），必须每个文件组都完整带上，否则第二批之后会：
            #   · 产生 _original 备份文件
            #   · 文件修改时间被刷新
            #   · 视频时区换算失效
            # 用 -overwrite_original（临时文件+原子 rename）：
            #   · 同样不留备份，但网络中断不会损坏原文件（比 in_place 安全）
            #   · SMB 上大文件写入更可靠
            lines.append("-overwrite_original")
            # -m：忽略轻微警告（老相机的 MakerNotes 偏移、非标原子等），
            # 避免这类文件因 minor warning 直接拒绝写入；真正的错误仍会报错
            lines.append("-m")
            lines.append("-P")                            # 保留文件系统修改时间
            lines.append("-api")
            lines.append("QuickTimeUTC=1")                # 本地时间→UTC（视频关键）
            # -execute 会重置全局选项；虽然 -@ 参数文件通常按 UTF-8 读取路径，
            # 这里仍为每个文件组显式带上 filename=UTF8，兼容不同 ExifTool 版本。
            lines.append("-charset")
            lines.append("filename=UTF8")
            eff_ext = _effective_ext(e)
            is_gif = (e.get("kind") != "video" and eff_ext == ".gif")
            if not is_gif:
                lines.append("-AllDates=" + ts)
            # XMP 用带时区的 ISO 8601（符合 XMP 规范，避免严格解析器偏差）
            lines.append("-XMP:CreateDate=" + ts_iso)
            lines.append("-XMP:ModifyDate=" + ts_iso)
            lines.append("-XMP:DateCreated=" + ts_iso)
            # 部分相册只认 XMP 的 DateTimeOriginal 字段名，补上（对无 XMP 的图片无害）
            lines.append("-XMP:DateTimeOriginal=" + ts_iso)
            if e.get("kind") == "video":
                lines.append("-TrackCreateDate=" + ts)
                lines.append("-TrackModifyDate=" + ts)
                lines.append("-MediaCreateDate=" + ts)
                lines.append("-MediaModifyDate=" + ts)
                # Keys:CreationDate —— Apple/Google/群晖相册优先读取的带时区标签
                lines.append("-Keys:CreationDate=" + ts_iso)
                # UserData:DateTimeOriginal —— MP4 ©day 原子（实测可写），部分播放器读它
                # 注：ItemList:CreateDate 在 QuickTime 容器上 exiftool 报
                # "doesn't exist or isn't writable"，故不写入（已实测验证）
                lines.append("-UserData:DateTimeOriginal=" + ts_iso)
            elif not is_gif:
                # EXIF 2.31 时区偏移标签（照片跨时区/无 GPS 时避免时间被重算）
                lines.append("-OffsetTimeOriginal=" + tz_str)
                lines.append("-OffsetTime=" + tz_str)
                lines.append("-OffsetTimeDigitized=" + tz_str)
                # PNG 原生 tEXt 时间块（部分看图软件优先读它而非 eXIf）
                if eff_ext == ".png":
                    lines.append("-PNG:CreationTime=" + ts_iso)
            lines.append(e["path"])
            lines.append("-execute")

        # 动态超时：按该批总字节数估算（SMB 读写各一遍，按 20MB/s 保守估算）
        batch_bytes = 0
        for e in batch:
            try:
                batch_bytes += int(e.get("size") or 0)
            except (TypeError, ValueError):
                pass
        est_sec = batch_bytes * 2 / (20 * 1024 * 1024)     # 20MB/s 保守值
        batch_timeout = int(max(600, est_sec * 3 + 300))   # 至少 10 分钟，留 3 倍余量

        # 写入前清除 Windows 只读属性（否则 -overwrite_original 会因
        # "Error renaming temporary file" 失败）。已记下原状态，写完后恢复。
        readonly_restore = _clear_readonly(batch)
        for p, mode in readonly_restore:
            readonly_modes[_norm(p)] = mode
        _cleanup_exiftool_tmp(batch, stale_only=True)

        # 捕获写入阶段的真实错误（权限/文件被占用/格式不支持等）
        # 注意：不因此判定整批失败——同批中其他文件可能已成功，
        # 最终以「读回验证」结果为准，错误信息仅作为失败原因的补充。
        code, out, err = _write_meta_commands(lines, timeout=batch_timeout)

        # 恢复原本只读的文件属性（尊重用户原有设置）
        _restore_readonly(readonly_restore)

        if code != 0:
            _cleanup_exiftool_tmp(batch, stale_only=False)
            # 先按文件逐一归因：只记录 exiftool 明确指向该文件的错误
            before = len(per_file_errors)
            _attribute_errors(err, batch, per_file_errors, _norm)
            if len(per_file_errors) == before:
                # 超时、SMB 断连、磁盘满、进程启动失败等全局错误没有
                # " - <文件路径>" 格式，不能让它们被静默丢弃。
                msg = (err or out or "").strip()
                if msg:
                    first_line = msg.splitlines()[0][:200]
                    for e in batch:
                        per_file_errors.setdefault(
                            _norm(e["path"]),
                            f"exiftool 退出码 {code}：{first_line}")

        processed.extend(batch)
        done_count += len(batch)
        if progress_cb:
            progress_cb(done_count, total)

    # ---- 取消处理 ----
    # 关键：只校验「真正执行过」的条目（processed 按执行顺序记录）。
    # 不能用 todo[:done_count]——写入顺序被重排成「图片→小视频→大视频」，
    # 用原始顺序切片会标错对象，且会跳过校验，导致已写成功的文件不被标 ✔。
    if cancelled:
        cancelled_n = todo_total - len(processed)
        todo = processed
        if not todo:
            return {"ok": 0, "fails": fails, "ok_paths": set(),
                    "cancelled": cancelled_n, "utime_fails": [],
                    "utime_cancelled": 0, "fs_snapshots": {}}
    else:
        cancelled_n = 0

    # 通知界面：写入阶段结束，进入读回校验
    if verify_cb:
        verify_cb(len(todo))

    # 校验范围 = 真正执行过的条目（取消时只校验已处理的，不误报未处理的）
    to_verify = list(todo)

    images = [e for e in to_verify if e.get("kind") == "image"]
    videos = [e for e in to_verify if e.get("kind") == "video"]

    verify_total = len(images) + len(videos)
    verify_done = 0
    if verify_progress_cb:
        verify_progress_cb(0, verify_total)

    verified = {}       # normpath -> bool
    verify_reasons = {}  # normpath -> [未通过的字段]

    # 图片：核验实际写入的主字段和兼容字段，而不是只要任一旧日期存在就算成功。
    for start in range(0, len(images), 200):
        chunk = images[start:start + 200]
        results = _read_meta_batch([e["path"] for e in chunk],
                                   tags=["-EXIF:DateTimeOriginal",
                                         "-EXIF:CreateDate",
                                         "-EXIF:OffsetTimeOriginal",
                                         "-XMP-exif:DateTimeOriginal",
                                         "-XMP-photoshop:DateCreated",
                                         "-PNG:CreationTime"],
                                   extra_api=None)
        results_norm = {_norm(k): v for k, v in results.items()}
        for e in chunk:
            d = results_norm.get(_norm(e["path"]), {})
            reasons = []
            exif_ok = (
                _tag_time_matches(d, "DateTimeOriginal", {"ExifIFD"}, e["chosen"])
                or _tag_time_matches(d, "CreateDate", {"ExifIFD"}, e["chosen"])
            )
            real_ext = _effective_ext(e)
            if real_ext != ".gif" and not exif_ok:
                reasons.append("EXIF:DateTimeOriginal")
            if not _tag_time_matches(
                    d, "DateTimeOriginal", {"XMP-exif"}, e["chosen"]):
                reasons.append("XMP:DateTimeOriginal")
            if not _tag_time_matches(
                    d, "DateCreated", {"XMP-photoshop"}, e["chosen"]):
                reasons.append("XMP:DateCreated")
            if real_ext != ".gif":
                offset = _tag_value(
                    d, "OffsetTimeOriginal", groups={"ExifIFD"})
                off_s = str(offset or "").strip()
                expected_offset = _local_tz_str_for(e["chosen"])
                if (not re.fullmatch(r'[+-]\d{2}:?\d{2}', off_s)
                        or _tz_offset_seconds(off_s) != _tz_offset_seconds(expected_offset)):
                    reasons.append("EXIF:OffsetTimeOriginal")
            if real_ext == ".png":
                if not _tag_time_matches(
                        d, "CreationTime", {"PNG"}, e["chosen"]):
                    reasons.append("PNG:CreationTime")
            verified[_norm(e["path"])] = not reasons
            verify_reasons[_norm(e["path"])] = reasons
        verify_done += len(chunk)
        if verify_progress_cb:
            verify_progress_cb(verify_done, verify_total)

    # 视频：核验 QuickTime 主字段及 NAS/Google 兼容字段。
    for start in range(0, len(videos), 200):
        chunk = videos[start:start + 200]
        results = _read_meta_batch([e["path"] for e in chunk],
                                   tags=["-QuickTime:CreateDate",
                                         "-Keys:CreationDate",
                                         "-XMP-xmp:CreateDate",
                                         "-XMP-exif:DateTimeOriginal",
                                         "-XMP-photoshop:DateCreated",
                                         "-UserData:DateTimeOriginal",
                                         "-MediaCreateDate",
                                         "-TrackCreateDate"],
                                   extra_api="QuickTimeUTC=1")
        results_norm = {_norm(k): v for k, v in results.items()}
        for e in chunk:
            d = results_norm.get(_norm(e["path"]), {})
            reasons = []
            real_ext = _effective_ext(e)
            if not _tag_time_matches(
                    d, "CreateDate", {"QuickTime"}, e["chosen"]):
                reasons.append("QuickTime:CreateDate")
            if real_ext in (".mp4", ".mov", ".m4v", ".qt"):
                if not _tag_time_matches(
                        d, "CreateDate", {"XMP-xmp"}, e["chosen"]):
                    reasons.append("XMP:CreateDate")
                if not _tag_time_matches(
                        d, "DateTimeOriginal", {"XMP-exif"}, e["chosen"]):
                    reasons.append("XMP:DateTimeOriginal")
                if not _tag_time_matches(
                        d, "DateCreated", {"XMP-photoshop"}, e["chosen"]):
                    reasons.append("XMP:DateCreated")
                if not (_tag_time_matches(
                            d, "CreationDate", {"Keys"}, e["chosen"])
                        or _tag_time_matches(
                            d, "DateTimeOriginal", {"UserData"}, e["chosen"])):
                    reasons.append("Keys:CreationDate/UserData:DateTimeOriginal")
            track_groups = {
                k.split(":", 1)[0] for k in d
                if ":" in k and k.split(":", 1)[0].startswith("Track")
            }
            if track_groups and not any(
                    _tag_time_matches(
                        d, "MediaCreateDate", {g}, e["chosen"])
                    for g in track_groups):
                reasons.append("Track:MediaCreateDate")
            verified[_norm(e["path"])] = not reasons
            verify_reasons[_norm(e["path"])] = reasons
        verify_done += len(chunk)
        if verify_progress_cb:
            verify_progress_cb(verify_done, verify_total)

    ok = 0
    ok_paths = set()
    for e in to_verify:
        p = e["path"]
        if verified.get(_norm(p)):
            ok += 1
            ok_paths.add(p)
        else:
            # 失败原因：优先用 exiftool 指向该文件自己的报错，否则用通用说明
            reason = per_file_errors.get(_norm(p))
            if reason:
                fails.append((p, "写入失败：" + reason))
            else:
                fields = ", ".join(verify_reasons.get(_norm(p)) or [])
                if fields:
                    fails.append((p, "读回校验未通过：" + fields))
                else:
                    fails.append((p, "未读到 exiftool 校验结果"))

    # ---- 可选：把文件系统修改时间也对齐为拍摄时间 ----
    # 校验通过后才做（失败文件不动时间戳）。保留 -P 写入是为了防止写入中途失败时
    # mtime 已被 exiftool 刷新成"现在"，这里再精确设置为拍摄时间。
    utime_fails = []
    utime_cancelled = 0
    if sync_mtime:
        sync_total = len(to_verify)
        synced_ok_count = 0
        for sync_idx, e in enumerate(to_verify, 1):
            if cancel_flag is not None and cancel_flag.is_set():
                utime_cancelled = max(0, len(ok_paths) - synced_ok_count)
                break
            p = e["path"]
            if p not in ok_paths:
                if sync_progress_cb:
                    sync_progress_cb(sync_idx, sync_total)
                continue
            synced_ok_count += 1
            # 原本只读的文件：写入阶段结束后已恢复只读，这里必须临时解除再改时间，
            # 否则 Windows 会抛 PermissionError: [WinError 5] 拒绝访问
            k = _norm(p)
            orig_mode = readonly_modes.get(k)
            try:
                if orig_mode is not None:
                    try:
                        os.chmod(p, orig_mode | stat.S_IWRITE)
                    except OSError:
                        pass
                st = os.stat(p)
                ts_ns = _epoch_ns_for_local(e["chosen"])
                if ts_ns is None:
                    utime_fails.append((
                        p,
                        "修改时间同步失败：无法换算该拍摄时间"))
                    continue
                os.utime(p, ns=(st.st_atime_ns, ts_ns))
            except (OSError, OverflowError, ValueError) as ex:
                utime_fails.append((p, f"修改时间同步失败：{ex}"))
            finally:
                if orig_mode is not None:
                    try:
                        os.chmod(p, orig_mode)
                    except OSError:
                        pass
                if sync_progress_cb:
                    sync_progress_cb(sync_idx, sync_total)

    history_log = append_write_history_log(
        to_verify, ok_paths, sync_mtime=sync_mtime, utime_fails=utime_fails)

    fs_snapshots = {}
    for p in ok_paths | {fp for fp, _ in fails}:
        snap = _stat_fs_meta_snapshot(p)
        if snap is not None:
            fs_snapshots[_norm(p)] = snap

    return {"ok": ok, "fails": fails, "ok_paths": ok_paths,
            "cancelled": cancelled_n, "utime_fails": utime_fails,
            "utime_cancelled": utime_cancelled,
            "fs_snapshots": fs_snapshots,
            "history_log": history_log}


def append_write_history_log(entries, ok_paths, sync_mtime=False, utime_fails=None):
    """把已成功写入并校验通过的文件记录到轻量级按月 CSV 审计日志。"""
    if not ok_paths:
        return None
    ok_norm = {os.path.normcase(os.path.normpath(p)) for p in ok_paths if p}
    if not ok_norm:
        return None
    utime_fail_norm = {
        os.path.normcase(os.path.normpath(p))
        for p, _ in (utime_fails or []) if p
    }
    now = datetime.datetime.now()
    now_str = now.strftime("%Y-%m-%d %H:%M:%S")
    rows = []
    seen = set()
    for e in (entries or []):
        p = e.get("path") or ""
        if not p:
            continue
        nk = os.path.normcase(os.path.normpath(p))
        if nk not in ok_norm or nk in seen:
            continue
        chosen = e.get("chosen")
        if chosen is None:
            continue
        seen.add(nk)
        if sync_mtime:
            mtime_status = "同步失败" if nk in utime_fail_norm else "是"
        else:
            mtime_status = "否"
        rows.append([
            now_str,
            p,
            "视频" if e.get("kind") == "video" else "图片",
            e.get("_source") or "",
            chosen.strftime("%Y-%m-%d %H:%M:%S"),
            _fmt_time_str(e.get("fs_modify", "")) or (e.get("fs_modify") or ""),
            mtime_status,
        ])
    if not rows:
        return None

    log_dir = LOG_DIR or _default_log_dir()
    log_path = os.path.join(log_dir, f"write_history_{now:%Y%m}.csv")
    try:
        os.makedirs(log_dir, exist_ok=True)
        need_header = (not os.path.isfile(log_path)
                       or os.path.getsize(log_path) == 0)
        mode = "w" if need_header else "a"
        enc = "utf-8-sig" if need_header else "utf-8"
        with open(log_path, mode, encoding=enc, newline="") as f:
            writer = csv.writer(f)
            if need_header:
                writer.writerow([
                    "写入操作时间", "文件路径", "媒体类型", "原时间来源",
                    "写入拍摄时间", "写入前修改时间", "是否同步修改时间",
                ])
            writer.writerows(rows)
        return log_path
    except OSError:
        return None


def _clear_readonly(batch):
    """写入前临时清除只读属性。返回 [(path, mode), ...] 供写入后恢复。"""
    import stat
    saved = []
    for e in batch:
        p = e.get("path")
        if not p:
            continue
        try:
            mode = os.stat(p).st_mode
        except OSError:
            continue
        if not (mode & stat.S_IWRITE):
            try:
                os.chmod(p, mode | stat.S_IWRITE)
                saved.append((p, mode))
            except OSError:
                pass
    return saved


def _restore_readonly(saved):
    """恢复原本只读的文件属性（尊重用户原有设置）"""
    for p, mode in saved:
        try:
            os.chmod(p, mode)
        except OSError:
            pass


def _cleanup_exiftool_tmp(batch, stale_only=False):
    """清理 ExifTool 超时或异常退出残留的 *_exiftool_tmp 临时文件。

    安全底线：仅当原文件存在且非空时才允许清理，绝不在原文件缺失/为空时删除。
    stale_only=True 时只清理超过 60 秒的陈旧临时文件，避免误删活跃进程临时文件。
    """
    now = time.time()
    for e in batch:
        p = e.get("path")
        if not p:
            continue
        tmp = p + "_exiftool_tmp"
        try:
            if not os.path.isfile(tmp):
                continue
            if not os.path.isfile(p) or os.path.getsize(p) <= 0:
                continue
            if stale_only and (now - os.path.getmtime(tmp)) <= 60:
                continue
            try:
                os.chmod(tmp, stat.S_IWRITE)
            except OSError:
                pass
            os.remove(tmp)
        except OSError:
            pass


def _time_matches(value, chosen):
    """判断读回的时间字符串是否与目标时间一致（精确到秒）"""
    parsed = parse_exif_time(value)
    if parsed is None or chosen is None:
        return False
    return (parsed.year, parsed.month, parsed.day, parsed.hour, parsed.minute, parsed.second) == \
           (chosen.year, chosen.month, chosen.day, chosen.hour, chosen.minute, chosen.second)


def _local_dt_to_epoch_sec(dt):
    """把本地 naive datetime 转为 POSIX 秒（兼容 1970 年及以前）。"""
    if dt is None:
        return None
    try:
        return float(dt.timestamp())
    except (OSError, OverflowError, ValueError):
        import calendar
        offset = _tz_offset_seconds(_local_tz_str_for(dt))
        return float(calendar.timegm(dt.timetuple()) - offset)


def _epoch_sec_to_local_dt(sec):
    """把 POSIX 秒（含负数）转为本地 naive datetime。"""
    try:
        return datetime.datetime.fromtimestamp(sec)
    except (OSError, OverflowError, ValueError):
        utc_dt = (datetime.datetime(1970, 1, 1)
                  + datetime.timedelta(seconds=float(sec)))
        return utc_dt + datetime.timedelta(
            seconds=_tz_offset_seconds(LOCAL_TZ_STR))


def _epoch_ns_for_local(dt):
    """把 naive 本地时间换算成 POSIX 纳秒（支持 Windows NTFS 的 1970 前负数时间）。"""
    if dt is None:
        return None
    try:
        sec = _local_dt_to_epoch_sec(dt)
        if sec is None:
            return None
        return int(round(sec * 1_000_000_000))
    except Exception:
        return None


def _tag_time_matches(meta, tag, groups, chosen):
    """检查指定元数据组里的时间标签是否与目标一致。"""
    return any(_time_matches(value, chosen)
               for _, value in _tag_items(meta, tag, groups))


def _read_meta_batch(paths, tags=None, extra_api=None, timeout=900, _depth=0):
    """批量读取元数据，返回 {path: {...}}。

    通过 -@ 参数文件传路径（正确支持中文/UNC），并用 -json 一次读多个文件。
    extra_api: 例如 'QuickTimeUTC=1'，附加 -api 参数。
    读取失败时会递归拆小批，避免单个坏文件连坐整批 200 个校验结果。
    """
    result = {}
    if not paths:
        return result
    if not EXIFTOOL:
        return result

    def _split_read():
        mid = max(1, len(paths) // 2)
        merged = _read_meta_batch(
            paths[:mid], tags=tags, extra_api=extra_api,
            timeout=timeout, _depth=_depth + 1)
        merged.update(_read_meta_batch(
            paths[mid:], tags=tags, extra_api=extra_api,
            timeout=timeout, _depth=_depth + 1))
        return merged

    fd, argfile = tempfile.mkstemp(suffix=".txt", prefix="exifpaths_")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            for p in paths:
                f.write(p + "\n")
        args = ["-charset", "filename=UTF8", "-json", "-G1", "-a", "-s"]
        if extra_api:
            args += ["-api", extra_api]
        if tags:
            args += tags
        args += ["-@", argfile]
        code, out, err = _run_exiftool(args, timeout=timeout)
        if code != 0 and not out.strip():
            if len(paths) > 1 and _depth < 4:
                return _split_read()
            return result
        try:
            data = json.loads(out)
        except Exception:
            if len(paths) > 1 and _depth < 8:
                return _split_read()
            return result
        if isinstance(data, dict):
            data = [data]
        elif not isinstance(data, list):
            if len(paths) > 1 and _depth < 8:
                return _split_read()
            return result
        for d in data:
            if not isinstance(d, dict):
                continue
            src = d.get("SourceFile")
            if src:
                # 同时存原始 key 和归一化 key，避免正/反斜杠差异导致匹配失败
                result[src] = d
                nk = os.path.normcase(os.path.normpath(src))
                if nk != src:
                    result.setdefault(nk, d)
        return result
    finally:
        try:
            os.remove(argfile)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# GUI
# ---------------------------------------------------------------------------
def _stat_fs_meta_snapshot(path):
    """读取文件当前大小与修改时间字符串，失败返回 None。"""
    if not path:
        return None
    try:
        st = os.stat(path)
    except OSError:
        return None
    fs_modify = ""
    try:
        dt = _epoch_sec_to_local_dt(st.st_mtime)
        fs_modify = (
            dt.strftime("%Y:%m:%d %H:%M:%S") + _local_tz_str_for(dt))
    except (OSError, OverflowError, ValueError):
        pass
    return st.st_size, fs_modify


def _refresh_entry_fs_meta(entry):
    """写入成功后刷新条目的大小/mtime 基线，供再次写入时的变化检查使用。"""
    snap = _stat_fs_meta_snapshot(entry.get("path"))
    if snap is None:
        return
    entry["size"], fs_modify = snap
    if fs_modify:
        entry["fs_modify"] = fs_modify


def _file_changed_since_scan(entry):
    """写入前粗略检查文件是否在扫描后被替换/修改。

    只比较大小和 mtime（2 秒容差）；检测不到的情况仍然可能存在，
    但能拦住“扫描后文件被同步/替换”的常见风险。
    """
    path = entry.get("path")
    if not path:
        return True
    try:
        st = os.stat(path)
    except OSError:
        return True

    try:
        size = int(entry.get("size") or 0)
    except (TypeError, ValueError):
        size = 0
    if size and st.st_size != size:
        return True

    dt = parse_exif_time(entry.get("fs_modify", ""))
    if dt is not None:
        try:
            expected_sec = _local_dt_to_epoch_sec(dt)
            if expected_sec is not None and abs(st.st_mtime - expected_sec) > 2:
                return True
        except (OSError, OverflowError, ValueError):
            pass
    return False


THUMB_MAX_W = 132
THUMB_MAX_H = 98


def _decode_exiftool_binary_tag(val):
    """解析 exiftool -json -b 返回的二进制字段（base64: 前缀）。"""
    if not isinstance(val, str):
        return None
    if val.startswith("base64:"):
        try:
            return base64.b64decode(val[7:])
        except Exception:
            return None
    return None


def _load_thumbnail_pil_or_bytes(path, kind="image", eff_ext=""):
    """在后台线程安全生成缩略图数据，返回 ('pil', Image) / ('tk_bytes', b64) / ('none', text)。

    确保在返回前立即关闭所有文件句柄，避免占用磁盘文件导致后续写入或改名报错。
    """
    if not path or not os.path.isfile(path):
        return ("none", "文件不存在")

    ext = (eff_ext or os.path.splitext(path)[1]).lower()
    if PIL_AVAILABLE and kind == "image" and ext not in (RAW_EXTS | {".heic", ".heif", ".avif"}):
        try:
            with Image.open(path) as im:
                transposed = ImageOps.exif_transpose(im)
                transposed.thumbnail((THUMB_MAX_W, THUMB_MAX_H))
                rgba = transposed.convert("RGBA").copy()
                return ("pil", rgba)
        except Exception:
            pass

    if EXIFTOOL:
        fd, argfile = tempfile.mkstemp(suffix=".txt", prefix="exifthumb_")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                f.write(path + "\n")
            code, out, _ = _run_exiftool(
                ["-charset", "filename=UTF8", "-json", "-b",
                 "-ThumbnailImage", "-PreviewImage", "-@", argfile],
                timeout=6)
            if out and out.strip():
                data = json.loads(out)
                rec = data[0] if isinstance(data, list) and data else (
                    data if isinstance(data, dict) else {})
                for tag_name in ("ThumbnailImage", "PreviewImage"):
                    raw = _decode_exiftool_binary_tag(rec.get(tag_name))
                    if not raw:
                        continue
                    if PIL_AVAILABLE:
                        try:
                            with Image.open(io.BytesIO(raw)) as im:
                                transposed = ImageOps.exif_transpose(im)
                                transposed.thumbnail((THUMB_MAX_W, THUMB_MAX_H))
                                return ("pil", transposed.convert("RGBA").copy())
                        except Exception:
                            pass
                    elif raw[:8].startswith(b"\x89PNG\r\n\x1a\n") or raw[:4] == b"GIF8":
                        return ("tk_bytes", base64.b64encode(raw).decode("ascii"))
        except Exception:
            pass
        finally:
            try:
                os.remove(argfile)
            except Exception:
                pass

    if not PIL_AVAILABLE and kind == "image" and ext in (".png", ".gif"):
        try:
            if os.path.getsize(path) <= 8 * 1024 * 1024:
                with open(path, "rb") as f:
                    raw = f.read()
                return ("tk_bytes", base64.b64encode(raw).decode("ascii"))
        except Exception:
            pass

    return ("none", "视频文件\n(点击播放)" if kind == "video" else "暂无预览\n(点击打开)")


FILTER_OPTIONS = (
    "全部",
    "未勾选（待确认）",
    "已勾选",
    "低置信/年份冲突",
    "扩展名/格式异常",
    "无可用时间",
    "仅图片",
    "仅视频",
    "已写入",
)


class App:
    def __init__(self, root):
        self.root = root
        root.geometry("1280x760")
        root.minsize(980, 560)

        self.entries = []          # 缺时间的文件列表
        self.total_scanned = 0
        self.has_time_count = 0
        self.scan_root = ""
        self.scan_issues = []
        self.last_write_result = None   # 上次写入结果，供导出报告
        self.scan_active = False
        self.write_active = False
        self.loading = False       # 扫描结果分批插入期间为 True
        self.scan_cancelled = False  # 本次扫描是否被用户取消
        self.cancel_flag = threading.Event()
        self.ui_queue = queue.Queue()
        self.worker = None
        self.load_token = 0        # 列表加载令牌（防重复扫描竞态）
        self.checked = set()       # 已勾选的 entries 索引集合
        self._pair_index = {}      # (目录, 归一化主文件名) -> [entries 索引]
        self._cid_pair_index = {}  # (目录, 小写 ContentIdentifier) -> [entries 索引]
        self._ctx_iids = []        # 右键操作的目标行
        self._filtered_indices = []
        self._filter_after_id = None
        self._suppress_filter_trace = False
        self._preview_after_id = None
        self._preview_token = 0
        self._preview_photo = None
        self._thumb_cache = {}
        self._preview_path = None
        self._pending_after_ids = []

        self._build_ui()
        self._refresh_exiftool_ui_state()
        self._drain_after_id = self.root.after(50, self._drain_ui_queue)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.bind("<Destroy>", self._on_root_destroy, add="+")

        # 缺少 exiftool 时：弹窗明确告知并引导直接选择位置
        if not EXIFTOOL:
            self._pending_after_ids.append(
                self.root.after(200, self._prompt_missing_exiftool_on_start))
        elif (_version_tuple(EXIFTOOL_VERSION)
              and _version_tuple(EXIFTOOL_VERSION) < MIN_EXIFTOOL_VERSION):
            old_ver = EXIFTOOL_VERSION
            self._pending_after_ids.append(self.root.after(250, lambda v=old_ver: messagebox.showwarning(
                "ExifTool 版本较旧",
                f"当前 ExifTool 版本：{v}\n"
                f"建议至少 {MIN_EXIFTOOL_VERSION[0]}.{MIN_EXIFTOOL_VERSION[1]:02d}。\n\n"
                "旧版本可能无法写入 PNG、HEIC/AVIF、OffsetTime 等字段，\n"
                "批量写入时可能出现大面积校验失败。请升级或通过「设置 ExifTool...」切换版本。",
                parent=self.root)))

    def _build_ui(self):
        settings = load_settings()
        recent_dirs = get_recent_dirs()

        # 顶部：目录选择
        top = ttk.Frame(self.root, padding=(10, 10, 10, 6))
        top.pack(fill="x")
        ttk.Label(top, text="目录:").pack(side="left")
        self.dir_var = tk.StringVar()
        if recent_dirs and os.path.isdir(recent_dirs[0]):
            self.dir_var.set(recent_dirs[0])
        self.dir_combo = ttk.Combobox(top, textvariable=self.dir_var, values=recent_dirs)
        self.dir_combo.pack(side="left", fill="x", expand=True, padx=6)
        ttk.Button(top, text="浏览...", command=self._browse).pack(side="left")
        self.scan_btn = ttk.Button(top, text="扫描识别", command=self._start_scan)
        self.scan_btn.pack(side="left", padx=6)
        self.exiftool_btn = ttk.Button(top, text="设置 ExifTool...", command=self._choose_exiftool)
        self.exiftool_btn.pack(side="left")

        self.exiftool_menu = tk.Menu(self.root, tearoff=0)
        self.exiftool_menu.add_command(
            label="手动选择 exiftool.exe...", command=self._choose_exiftool)
        self.exiftool_menu.add_command(
            label="恢复自动查找默认位置", command=self._reset_exiftool_auto)
        self.exiftool_menu.add_separator()
        self.exiftool_menu.add_command(
            label="打开修改历史日志目录", command=self._open_history_log_dir)
        self.exiftool_menu.add_command(
            label="查看当前 ExifTool 路径", command=self._show_exiftool_info)
        self.exiftool_btn.bind("<Button-3>", self._on_exiftool_btn_right_click)

        # 统计信息行
        info = ttk.Frame(self.root, padding=(10, 0, 10, 4))
        info.pack(fill="x")
        self.info_var = tk.StringVar(value="请选择目录后点击「扫描识别」")
        ttk.Label(info, textvariable=self.info_var, foreground="#555").pack(side="left")
        self.export_btn = ttk.Button(
            info, text="导出报告...", command=self._export_report,
            state="disabled")
        self.export_btn.pack(side="right", padx=(0, 6))
        ttk.Button(info, text="取消", command=self._cancel).pack(side="right")

        # 筛选与搜索栏
        filter_bar = ttk.Frame(self.root, padding=(10, 0, 10, 4))
        filter_bar.pack(fill="x")
        ttk.Label(filter_bar, text="筛选:").pack(side="left")
        self.filter_var = tk.StringVar(value="全部")
        self.filter_combo = ttk.Combobox(
            filter_bar, textvariable=self.filter_var,
            values=FILTER_OPTIONS, state="readonly", width=18)
        self.filter_combo.pack(side="left", padx=(4, 10))
        self.filter_combo.bind("<<ComboboxSelected>>", self._apply_filter)

        ttk.Label(filter_bar, text="搜索:").pack(side="left")
        self.search_var = tk.StringVar(value="")
        self.search_entry = ttk.Entry(filter_bar, textvariable=self.search_var, width=28)
        self.search_entry.pack(side="left", padx=(4, 6))
        self.search_entry.bind("<Return>", self._apply_filter)
        self.search_var.trace_add("write", self._on_search_var_changed)
        ttk.Button(filter_bar, text="清空筛选", command=self._reset_filter).pack(side="left")
        self.filter_count_var = tk.StringVar(value="")
        ttk.Label(filter_bar, textvariable=self.filter_count_var, foreground="#666").pack(
            side="left", padx=(10, 0))

        # 列表
        listframe = ttk.Frame(self.root, padding=(10, 0, 10, 0))
        listframe.pack(fill="both", expand=True)

        # 列定义：「选择」为复选标记列，其余为数据列（点击表头可排序）
        # 三个候选时间来源（文件名/创建/修改）放在一起，便于横向对比
        cols = ("sel", "name", "kind", "confidence", "source",
                "nametime", "create", "modify",
                "chosen", "size", "folders", "note")
        self.tree = ttk.Treeview(listframe, columns=cols, show="headings",
                                 selectmode="extended")
        widths = {
            "sel": 46, "name": 175, "kind": 42, "confidence": 118,
            "source": 132, "nametime": 140, "create": 140, "modify": 140,
            "chosen": 142, "size": 76, "folders": 118, "note": 290,
        }
        for c in cols:
            self.tree.heading(c, text=COLUMN_HEADERS[c],
                              command=lambda cc=c: self._sort_by(cc))
            self.tree.column(c, width=widths[c],
                             anchor="w" if c in ("note", "name", "folders", "confidence", "source")
                             else "center")

        # 排序状态：列名 -> True(升序)/False(降序)
        self._sort_col = None
        self._sort_asc = True

        # 复选状态：iid -> bool（默认全部选中）
        self.checked = set()

        # 三时间列的彩色表头色带（Tk 的 Treeview 无法给单个单元格上色，
        # 用一条与表格同步水平滚动的色带标出这三列，配合单元格里的 ★ 表示本次采用）
        self.hdr_canvas = tk.Canvas(listframe, height=5, highlightthickness=0, bd=0,
                                    background="#f5f5f5")
        self.hdr_canvas.grid(row=0, column=0, sticky="ew", pady=(2, 0))

        vsb = ttk.Scrollbar(listframe, orient="vertical", command=self.tree.yview)
        hsb = ttk.Scrollbar(listframe, orient="horizontal", command=self.tree.xview)

        def _on_xscroll(first, last):
            hsb.set(first, last)
            try:
                self.hdr_canvas.xview_moveto(first)
            except tk.TclError:
                pass

        self.tree.configure(yscrollcommand=vsb.set, xscrollcommand=_on_xscroll)
        self.tree.grid(row=1, column=0, sticky="nsew")
        vsb.grid(row=1, column=1, sticky="ns")
        hsb.grid(row=2, column=0, sticky="ew")
        listframe.rowconfigure(1, weight=1)
        listframe.columnconfigure(0, weight=1)

        self.tree.tag_configure("high", background="#d4edda")
        self.tree.tag_configure("mid", background="#fff3cd")
        self.tree.tag_configure("low", background="#f8d7da")
        self.tree.tag_configure("mismatch", background="#e2e3e5", foreground="#6c757d")
        self.tree.tag_configure("written", background="#d9d9d9", foreground="#777777")

        # 详情区：左侧缩略图预览 + 右侧「三时间彩色对照 + 完整备注」
        detail_frame = ttk.Frame(self.root, padding=(10, 4, 10, 0))
        detail_frame.pack(fill="x")
        ttk.Label(detail_frame, text="详情（选中一行查看完整说明和缩略图，点击缩略图打开文件，文字可选中复制）",
                  foreground="#666").pack(anchor="w")
        detail_body = ttk.Frame(detail_frame)
        detail_body.pack(fill="x", pady=(2, 0))

        preview_box = tk.Frame(detail_body, width=136, height=102, bd=1, relief="solid",
                               background="#f3f3f3")
        preview_box.pack(side="left", fill="y", padx=(0, 8))
        preview_box.pack_propagate(False)
        self.preview_label = tk.Label(
            preview_box, text="暂无预览", font=("Microsoft YaHei UI", 8),
            foreground="#777", background="#f3f3f3",
            anchor="center", justify="center", cursor="hand2")
        self.preview_label.pack(fill="both", expand=True)
        self.preview_label.bind("<Button-1>", self._open_selected_file)

        self.detail = tk.Text(detail_body, height=6, wrap="word", bd=1, relief="solid",
                              font=("Microsoft YaHei UI", 9), background="#fcfcfc",
                              foreground="#222", padx=6, pady=4)
        self.detail.pack(side="left", fill="both", expand=True)
        # 只读但可选中复制：拦掉输入按键，保留 Ctrl+C / Ctrl+A / 方向键
        self.detail.bind("<Key>", self._detail_key)
        self.detail.tag_configure("nametime", foreground=_TIME_COLORS["nametime"])
        self.detail.tag_configure("create", foreground=_TIME_COLORS["create"])
        self.detail.tag_configure("modify", foreground=_TIME_COLORS["modify"])
        self.detail.tag_configure("hint", foreground="#999")
        self.detail.tag_configure("note", foreground="#222")
        self.detail.tag_configure("bold", font=("Microsoft YaHei UI", 9, "bold"))
        self._set_detail_hint()

        # 底部：操作按钮 + 进度
        bottom = ttk.Frame(self.root, padding=(10, 6, 10, 10))
        bottom.pack(fill="x")

        self.write_btn = ttk.Button(bottom, text="批量写入时间", command=self._start_write, state="disabled")
        self.write_btn.pack(side="left")

        # 文件修改时间模式：仅元数据 / 同时同步修改时间（记住上次选择）
        self.sync_mtime_var = tk.BooleanVar(value=bool(settings.get("sync_mtime", False)))
        mode_frame = ttk.Frame(bottom)
        mode_frame.pack(side="left", padx=(10, 0))
        ttk.Label(mode_frame, text="文件时间:").pack(side="left")
        ttk.Radiobutton(mode_frame, text="仅元数据", value=False,
                        variable=self.sync_mtime_var,
                        command=self._on_sync_mtime_changed).pack(side="left")
        ttk.Radiobutton(mode_frame, text="同步修改时间", value=True,
                        variable=self.sync_mtime_var,
                        command=self._on_sync_mtime_changed).pack(side="left")

        ttk.Button(bottom, text="全选", command=lambda: self._check_all(True)).pack(side="left", padx=(10, 0))
        ttk.Button(bottom, text="全不选", command=lambda: self._check_all(False)).pack(side="left", padx=(4, 0))
        ttk.Button(bottom, text="反选", command=self._check_invert).pack(side="left", padx=(4, 0))
        ttk.Button(bottom, text="只勾可靠项（推荐）", command=self._check_recommended).pack(side="left", padx=(6, 0))
        self.checked_var = tk.StringVar(value="")
        ttk.Label(bottom, textvariable=self.checked_var, foreground="#0066cc").pack(side="left", padx=(10, 0))

        self.progress = ttk.Progressbar(bottom, mode="determinate")
        self.progress.pack(side="right", fill="x", expand=True, padx=(10, 0))
        self.progress_var = tk.StringVar(value="")
        ttk.Label(bottom, textvariable=self.progress_var, width=18).pack(side="right")

        # 底部状态
        ttk.Label(self.root,
                  text="提示：单击「选择」列或按空格勾选/取消；Ctrl+A 全选行；双击行或点缩略图打开文件；右键指定时间来源/递增/整体偏移；点击表头排序。",
                  foreground="#999", padding=(10, 0, 10, 6)).pack(anchor="w")

        # 事件绑定：勾选、右键菜单、详情区
        self.tree.bind("<Button-1>", self._on_click)
        self.tree.bind("<Double-1>", self._on_double_click)
        self.tree.bind("<Button-3>", self._on_right_click)
        self.tree.bind("<<TreeviewSelect>>", self._update_detail)
        self.tree.bind("<space>", self._on_space_key)
        self.tree.bind("<Control-a>", self._on_select_all_rows)
        self.tree.bind("<Control-A>", self._on_select_all_rows)
        self.tree.bind("<Configure>", lambda ev: self._draw_header_band())
        self.tree.bind("<ButtonRelease-1>", lambda ev: self._draw_header_band(), add="+")

        # 右键菜单（手动指定时间来源与批量调整）
        self.menu = tk.Menu(self.root, tearoff=0)
        self.menu.add_command(label="勾选所选文件", command=lambda: self._check_selected(True))
        self.menu.add_command(label="取消勾选所选文件", command=lambda: self._check_selected(False))
        self.menu.add_command(label="勾选同目录下所有同类文件（图片/视频）", command=self._check_selected_same_type)
        self.menu.add_separator()
        self.menu.add_command(label="使用【文件名时间】", command=lambda: self._pick_source("文件名时间戳"))
        self._menu_idx_name = self.menu.index("end")
        self.menu.add_command(label="使用【文件修改时间】", command=lambda: self._pick_source("文件修改时间"))
        self.menu.add_command(label="使用【文件创建时间】", command=lambda: self._pick_source("文件创建时间"))
        self.menu.add_command(label="使用【文件夹日期】", command=lambda: self._pick_dir_date(False))
        self._menu_idx_dir = self.menu.index("end")
        self.menu.add_command(label="使用【文件夹日期】（按文件名递增 1 秒）", command=lambda: self._pick_dir_date(True))
        self._menu_idx_dir_seq = self.menu.index("end")
        self.menu.add_command(label="借用同目录相邻文件时间", command=self._pick_neighbor_time)
        self._menu_idx_neighbor = self.menu.index("end")
        self.menu.add_separator()
        self.menu.add_command(label="手动指定拍摄时间...", command=self._pick_manual_time)
        self.menu.add_command(label="对当前时间整体偏移（±小时/天）...", command=self._offset_selected_time)
        self._menu_idx_offset = self.menu.index("end")
        self.menu.add_separator()
        self.menu.add_command(label="修正扩展名为真实格式...", command=self._fix_extensions)
        self._menu_idx_fix = self.menu.index("end")
        self.menu.add_command(label="打开所在文件夹并选中", command=self._open_in_explorer)

        # 首帧布局完成后再画三时间列的彩色色带
        self._pending_after_ids.append(self.root.after(100, self._draw_header_band))

    def _browse(self):
        d = filedialog.askdirectory(title="选择 NAS 挂载目录 / 本地目录")
        if d:
            self.dir_var.set(d)

    def _refresh_exiftool_ui_state(self):
        """根据当前 EXIFTOOL 配置刷新窗口标题与按钮可用状态。"""
        if EXIFTOOL:
            suffix = "（手动指定）" if EXIFTOOL_SOURCE == "手动指定" else ""
            ver_part = (
                f"  ·  ExifTool {EXIFTOOL_VERSION}{suffix}"
                if EXIFTOOL_VERSION else f"  ·  ExifTool{suffix}")
        else:
            ver_part = "  ·  未配置 ExifTool"
        try:
            self.root.title("照片/视频拍摄时间修复工具" + ver_part)
        except tk.TclError:
            pass
        if not self.scan_active and not self.write_active and not self.loading:
            try:
                self.scan_btn.config(state="normal" if EXIFTOOL else "disabled")
                self.write_btn.config(
                    state="normal" if (EXIFTOOL and self.entries) else "disabled")
            except tk.TclError:
                pass

    def _on_exiftool_btn_right_click(self, event):
        try:
            self.exiftool_menu.tk_popup(event.x_root, event.y_root)
        finally:
            self.exiftool_menu.grab_release()

    def _prompt_missing_exiftool_on_start(self):
        if EXIFTOOL:
            return
        parts = []
        if _INVALID_SAVED_EXIFTOOL:
            parts.append(
                f"上次记住的 ExifTool 路径当前不可用：\n{_INVALID_SAVED_EXIFTOOL}")
        k_path = _find_unrenamed_exiftool_k()
        if k_path:
            parts.append(
                f"检测到未改名的官方文件：\n{k_path}\n"
                "可去掉其中的 (-k) 改名为 exiftool.exe。")
        elif not _INVALID_SAVED_EXIFTOOL:
            parts.append(
                "未在默认位置（程序目录 / D:\\ExifToolGUI\\ / 系统 PATH）"
                "找到可用的 exiftool.exe。")
        msg = "\n\n".join(parts) + "\n\n是否现在手动选择 exiftool.exe 的位置？"
        if messagebox.askyesno("未找到 ExifTool", msg, parent=self.root):
            self._choose_exiftool()

    def _choose_exiftool(self):
        """弹窗手动选择 exiftool.exe，校验后立即启用并记住路径。"""
        if self.scan_active or self.write_active or self.loading:
            messagebox.showinfo(
                "任务进行中", "扫描、列表加载或写入正在进行，请完成后再修改 ExifTool 位置。",
                parent=self.root)
            return False

        init_dir = ""
        for candidate in (
            EXIFTOOL,
            str(load_settings().get("exiftool_path") or "").strip(),
        ):
            if candidate:
                d = os.path.dirname(os.path.normpath(candidate))
                if os.path.isdir(d):
                    init_dir = d
                    break
        if not init_dir:
            if os.path.isdir(r"D:\ExifToolGUI"):
                init_dir = r"D:\ExifToolGUI"
            else:
                init_dir = str(_script_dir())

        selected = filedialog.askopenfilename(
            title="选择 exiftool.exe",
            initialdir=init_dir,
            filetypes=[("ExifTool 可执行文件", "exiftool*.exe;*.exe"),
                       ("所有文件", "*.*")],
            parent=self.root)
        if not selected:
            return False
        selected = os.path.normpath(selected)
        base_low = os.path.basename(selected).lower()

        if "exiftoolgui" in base_low:
            sib = os.path.join(os.path.dirname(selected), "exiftool.exe")
            if os.path.isfile(sib):
                if messagebox.askyesno(
                        "是否改用核心程序？",
                        f"你选择的是图形界面程序：\n{selected}\n\n"
                        f"同一目录下已有命令行核心：\n{sib}\n\n"
                        "是否改为使用这个 exiftool.exe？",
                        parent=self.root):
                    selected = os.path.normpath(sib)
                    base_low = os.path.basename(selected).lower()
                else:
                    return False

        if "(-k)" in base_low:
            target = os.path.join(os.path.dirname(selected), "exiftool.exe")
            if os.path.isfile(target):
                if messagebox.askyesno(
                        "发现已改名的 exiftool.exe",
                        f"所选文件带 (-k)，运行时会暂停等待回车：\n{selected}\n\n"
                        f"同一目录下已有：\n{target}\n\n"
                        "是否改为使用这个 exiftool.exe？",
                        parent=self.root):
                    selected = os.path.normpath(target)
                else:
                    return False
            else:
                if messagebox.askyesno(
                        "需要重命名 exiftool(-k).exe",
                        f"官方便携版 {os.path.basename(selected)} 会等待按回车键，"
                        "无法直接用于批处理。\n\n是否立即将它重命名为 exiftool.exe 并启用？",
                        parent=self.root):
                    try:
                        os.rename(selected, target)
                    except OSError as ex:
                        messagebox.showerror(
                            "重命名失败", f"{ex}\n\n{selected}", parent=self.root)
                        return False
                    selected = os.path.normpath(target)
                else:
                    return False

        ok, norm_path, ver, err_msg = probe_exiftool(selected)
        if not ok:
            messagebox.showerror(
                "无效的 ExifTool",
                f"无法使用所选文件：\n{selected}\n\n原因：{err_msg}",
                parent=self.root)
            return False

        saved_cfg = set_custom_exiftool(norm_path, ver)
        self._refresh_exiftool_ui_state()
        cfg_note = "" if saved_cfg else "\n\n注：配置文件写入失败，仅本次运行有效。"
        if _version_tuple(ver) and _version_tuple(ver) < MIN_EXIFTOOL_VERSION:
            messagebox.showwarning(
                "设置已保存（ExifTool 版本较旧）",
                f"已启用并记住 ExifTool：\n\n路径：{norm_path}\n版本：{ver}\n\n"
                f"建议升级到 {MIN_EXIFTOOL_VERSION[0]}.{MIN_EXIFTOOL_VERSION[1]:02d} "
                "或更高版本，否则部分字段写入可能校验失败。" + cfg_note,
                parent=self.root)
        else:
            messagebox.showinfo(
                "设置已保存",
                f"已启用并记住 ExifTool 位置（下次启动自动生效）：\n\n"
                f"路径：{norm_path}\n版本：{ver}" + cfg_note,
                parent=self.root)
        return True

    def _reset_exiftool_auto(self):
        """清除手动保存的路径并恢复自动查找。"""
        if self.scan_active or self.write_active or self.loading:
            messagebox.showinfo(
                "任务进行中", "扫描、列表加载或写入正在进行，请完成后再修改 ExifTool 设置。",
                parent=self.root)
            return
        clear_custom_exiftool()
        self._refresh_exiftool_ui_state()
        if EXIFTOOL:
            messagebox.showinfo(
                "已恢复自动查找",
                f"已清除手动指定设置，当前自动找到 ExifTool：\n\n"
                f"路径：{EXIFTOOL}\n版本：{EXIFTOOL_VERSION}",
                parent=self.root)
        else:
            messagebox.showwarning(
                "已清除手动设置",
                "已清除手动指定设置，且在默认位置未找到可用的 exiftool.exe。\n\n"
                "你可以随时点击「设置 ExifTool...」重新指定。",
                parent=self.root)

    def _open_history_log_dir(self):
        """在系统文件管理器中打开自动修改历史审计日志目录。"""
        log_dir = LOG_DIR or _default_log_dir()
        try:
            os.makedirs(log_dir, exist_ok=True)
            subprocess.Popen(["explorer", os.path.normpath(log_dir)])
        except OSError as ex:
            messagebox.showerror("打开失败", f"{ex}\n\n{log_dir}", parent=self.root)

    def _show_exiftool_info(self):
        """显示当前使用的 ExifTool 路径、版本、来源、配置文件及历史日志目录。"""
        messagebox.showinfo(
            "当前 ExifTool 信息",
            f"状态：{'可用' if EXIFTOOL else '未找到'}\n"
            f"来源：{EXIFTOOL_SOURCE or '无'}\n"
            f"版本：{EXIFTOOL_VERSION or '未知'}\n"
            f"路径：{EXIFTOOL or '无'}\n"
            f"配置文件：{get_active_config_path()}\n"
            f"历史日志目录：{LOG_DIR or _default_log_dir()}",
            parent=self.root)

    def _on_sync_mtime_changed(self):
        save_sync_mtime_setting(self.sync_mtime_var.get())

    def _post_ui(self, callback, *args):
        """后台线程只入队，所有 Tk 调用统一由主线程执行。"""
        self.ui_queue.put((callback, args))

    def _drain_ui_queue(self):
        for _ in range(200):
            try:
                callback, args = self.ui_queue.get_nowait()
            except queue.Empty:
                break
            try:
                callback(*args)
            except Exception:
                # 单个 UI 回调失败不能终止整个队列的刷新；
                # 否则后台扫描/写入完成后，界面可能永远收不到结果。
                traceback.print_exc()
        try:
            self._drain_after_id = self.root.after(50, self._drain_ui_queue)
        except tk.TclError:
            pass

    def _cancel(self):
        self.cancel_flag.set()
        if self.write_active:
            self.progress_var.set("正在取消，等待当前批次...")
        elif self.scan_active:
            self.progress_var.set("正在取消扫描...")

    def _export_report(self):
        """导出当前扫描/写入报告为 CSV（UTF-8 BOM，Excel 可直接打开）。"""
        if (not self.entries and not self.scan_issues
                and not self.last_write_result):
            messagebox.showinfo("没有可导出的内容",
                                "请先扫描目录，或完成一次写入后再导出报告。")
            return

        path = filedialog.asksaveasfilename(
            title="导出扫描 / 写入报告",
            defaultextension=".csv",
            filetypes=[("CSV 文件", "*.csv")],
            parent=self.root)
        if not path:
            return

        try:
            with open(path, "w", encoding="utf-8-sig", newline="") as f:
                writer = csv.writer(f)
                writer.writerow([
                    "类型", "路径", "文件名", "时间来源",
                    "将写入的拍摄时间", "置信度", "备注", "原因",
                ])

                summary = (
                    f"扫描根目录：{self.scan_root}；"
                    f"扫描发现总数：{self.total_scanned}{'（中途取消）' if self.scan_cancelled else ''}；"
                    f"缺拍摄时间：{len(self.entries)}；"
                    f"已有时间：{self.has_time_count}；"
                    f"读取异常：{len(self.scan_issues)}；"
                    f"列表是否被取消：{'是' if self.scan_cancelled else '否'}；"
                    f"ExifTool：{EXIFTOOL_VERSION or '未知'}"
                    + (f"（{EXIFTOOL}）" if EXIFTOOL else "")
                )
                writer.writerow(["汇总", self.scan_root, "", "", "", "",
                                 summary, ""])

                for it in self.scan_issues:
                    writer.writerow([
                        "读取异常", it.get("path", ""), "", "", "", "", "",
                        it.get("reason", ""),
                    ])

                for idx, e in enumerate(self.entries):
                    chosen = e.get("chosen")
                    writer.writerow([
                        "缺时列表",
                        e.get("path", ""),
                        e.get("name", ""),
                        e.get("_source", ""),
                        chosen.strftime("%Y-%m-%d %H:%M:%S") if chosen else "",
                        e.get("confidence", ""),
                        note_text(e, idx in self.checked),
                        "",
                    ])

                result = self.last_write_result
                if result:
                    writer.writerow([
                        "写入结果", "", "", "", "", "",
                        (f"成功 {result.get('ok', 0)}；"
                         f"失败 {len(result.get('fails') or [])}；"
                         f"取消未处理 {result.get('cancelled', 0)}；"
                         f"文件变化跳过 {len(result.get('changed_skips') or [])}；"
                         f"mtime 同步失败 {len(result.get('utime_fails') or [])}；"
                         f"mtime 同步取消 {result.get('utime_cancelled', 0)}"),
                        "",
                    ])
                    for p, err in (result.get("fails") or []):
                        writer.writerow(["写入失败", p, "", "", "", "", "",
                                         err])
                    for p, err in (result.get("utime_fails") or []):
                        writer.writerow(["修改时间同步失败", p, "", "", "", "",
                                         "", err])
                    for p in (result.get("changed_skips") or []):
                        writer.writerow([
                            "文件已变化跳过", p, "", "", "", "", "",
                            "扫描后文件大小或修改时间发生变化，已跳过",
                        ])
        except OSError as ex:
            messagebox.showerror("导出失败", f"{ex}\n\n{path}")
            return

        messagebox.showinfo("导出完成", f"报告已保存：\n{path}")

    def _start_scan(self):
        if self.scan_active or self.write_active:
            return
        d = self.dir_var.get().strip()
        if not d:
            messagebox.showwarning("提示", "请先选择或输入目录路径")
            return
        if not os.path.isdir(d):
            messagebox.showerror("错误", "目录不存在：\n" + d)
            return

        self.scan_root = os.path.abspath(d)
        recent = record_recent_dir(self.scan_root)
        try:
            self.dir_combo["values"] = recent
        except (AttributeError, tk.TclError):
            pass

        self.cancel_flag = threading.Event()
        self.scan_active = True
        self.loading = True
        self.scan_cancelled = False
        self.scan_issues = []
        self.last_write_result = None
        self.entries = []
        self._filtered_indices = []
        self.total_scanned = 0
        self.has_time_count = 0
        self.load_token += 1        # 让旧的列表加载任务失效，防止 iid 冲突
        self._thumb_cache.clear()
        self._clear_preview("暂无预览")
        self._suppress_filter_trace = True
        try:
            if self._filter_after_id is not None:
                try:
                    self.root.after_cancel(self._filter_after_id)
                except tk.TclError:
                    pass
                self._filter_after_id = None
            self.filter_var.set("全部")
            self.search_var.set("")
        finally:
            self._suppress_filter_trace = False

        self.scan_btn.config(state="disabled")
        self.write_btn.config(state="disabled")
        self.export_btn.config(state="disabled")
        self._clear_tree()
        self.checked.clear()
        self._pair_index = {}
        self._cid_pair_index = {}
        self._update_checked_label()
        self._set_detail_hint()
        self.info_var.set("正在扫描并读取元数据...")
        self.progress_var.set("扫描中...")
        self.progress.config(value=0, maximum=100)

        # 重新扫描时清掉上一次的排序状态，避免新列表按默认顺序插入却显示旧箭头
        self._sort_col = None
        self._sort_asc = True
        for c in self.tree["columns"]:
            try:
                self.tree.heading(c, text=COLUMN_HEADERS[c])
            except (KeyError, tk.TclError):
                pass

        def work():
            try:
                missing, total, has_time, issues, cancelled = scan_files(
                    d, progress_cb=self._scan_progress,
                    cancel_flag=self.cancel_flag,
                    discover_cb=self._scan_discover)
                self._post_ui(
                    self._scan_done, missing, total, has_time, issues,
                    cancelled)
            except Exception as e:
                self._post_ui(self._scan_error, e)

        self.worker = threading.Thread(target=work, daemon=True)
        self.worker.start()

    def _scan_discover(self, count):
        """os.walk 阶段发现文件计数，避免大目录/慢速 SMB 看起来像卡死。"""
        def cb():
            if self.scan_active:
                self.progress_var.set(f"已发现 {count} 个")
                self.info_var.set(f"正在发现媒体文件... 已找到 {count} 个")
        self._post_ui(cb)

    def _scan_progress(self, cur, total):
        def cb():
            self.progress.config(maximum=max(total, 1), value=cur)
            self.progress_var.set(f"{cur}/{total}")
        self._post_ui(cb)

    def _scan_done(self, missing, total, has_time, issues, cancelled=False):
        self.scan_active = False
        self.scan_cancelled = bool(cancelled)
        self.export_btn.config(state="normal")
        self.progress_var.set("已取消" if cancelled else "完成")
        self.entries = missing
        self._filtered_indices = list(range(len(missing)))
        self._rebuild_pair_index()
        self.total_scanned = total
        self.has_time_count = has_time
        self.scan_issues = list(issues)

        # 统计置信度
        high = sum(1 for e in missing if e.get("confidence") == "高")
        mid = sum(1 for e in missing if e.get("confidence") == "中")
        low = sum(1 for e in missing if e.get("confidence") == "低")

        if cancelled:
            done_n = (
                len(missing) + has_time
                + sum(1 for it in issues
                      if not str(it.get("reason", "")).startswith("无法访问目录："))
            )
            self.info_var.set(
                f"扫描已取消（部分结果）：已发现 {total} 个媒体文件，实际读取 {done_n} 个，"
                f"缺拍摄时间 {len(missing)} 个（高置信 {high} / 中置信 {mid} / 低置信 {low}），"
                f"已有时间 {has_time} 个，读取异常 {len(issues)} 个。请重新扫描以获得完整结果。")
        else:
            self.info_var.set(
                f"扫描 {total} 个文件：缺拍摄时间 {len(missing)} 个（高置信 {high} / 中置信 {mid} / 低置信 {low}），"
                f"已有时间 {has_time} 个，读取异常 {len(issues)} 个。核对后点「批量写入」。")

        # 预构造每行的显示值
        # 安全默认：只自动勾选精确文件名时间、内部次时间或可靠实况配对。
        # 纯文件系统时间、扩展名异常、格式不支持、年期冲突均不自动勾选。
        checkable = {i for i, e in enumerate(missing)
                     if self._is_checkable(i)
                     and is_safe_auto_source(e)
                     and not has_year_conflict(e)}
        self.checked = set(checkable)

        mismatch_count = 0
        low_unchecked = 0
        fs_unchecked = 0
        raw_unchecked = 0
        folder_unchecked = 0
        uncertain_unchecked = 0
        for idx, e in enumerate(missing):
            conf = e.get("confidence") or ""
            in_checked = idx in checkable
            if not in_checked and e.get("_source") in (
                    "文件创建时间", "文件修改时间"):
                fs_unchecked += 1
            if (not in_checked and e.get("_source") == "文件夹日期"
                    and e.get("_folder_date_auto")):
                folder_unchecked += 1
            if not in_checked and e.get("name_time_uncertain"):
                uncertain_unchecked += 1
            if e.get("ext_mismatch"):
                mismatch_count += 1
            elif conf == "低" and not in_checked:
                low_unchecked += 1
            real_ext = (e.get("real_ext") or e.get("ext") or "").lower()
            if real_ext in RAW_EXTS and not in_checked:
                raw_unchecked += 1

        self._update_checked_label()

        if missing:
            # 关键：禁用必须放在插入之前！插入是分批的，若先启动插入再禁用，
            # 文件数 ≤ 一个批次（500）时插入会同步完成并启用按钮，
            # 随后又被这里禁用 → 按钮永久变灰（用户报告的问题）。
            self.loading = True
            self.scan_btn.config(state="disabled")
            self.write_btn.config(state="disabled")
        else:
            self.loading = False
            self._refresh_exiftool_ui_state()

        # 分批插入，避免数万条时 Tkinter 界面卡死（完成后由 _insert_rows 重新启用按钮）
        self._insert_rows(list(self._filtered_indices), 0, self.load_token)

        extra = []
        if mismatch_count:
            extra.append(f"{mismatch_count} 个扩展名与实际格式不符（已标灰、默认未勾选）")
        if low_unchecked:
            extra.append(f"{low_unchecked} 个低置信度（默认未勾选，请核对备注后再决定）")
        if fs_unchecked:
            extra.append(f"{fs_unchecked} 个仅靠文件系统时间推断（默认未勾选）")
        if folder_unchecked:
            extra.append(f"{folder_unchecked} 个使用文件夹日期（00:00 占位，默认未勾选）")
        if uncertain_unchecked:
            extra.append(f"{uncertain_unchecked} 个 10 位裸时间戳可能只是编号（默认未勾选）")
        if raw_unchecked:
            extra.append(f"{raw_unchecked} 个 RAW 格式（默认未勾选，需备份后手动确认）")
        if issues:
            extra.append(f"{len(issues)} 个文件读取失败或未返回结果，未计入缺时统计")
        if extra:
            self.info_var.set(self.info_var.get() + "\n注：其中 " + "；".join(extra))
        if issues:
            detail = "\n".join(
                f"{os.path.basename(it.get('path') or '')}: {it.get('reason')}"
                for it in issues[:12])
            if len(issues) > 12:
                detail += f"\n……其余 {len(issues) - 12} 个略"
            messagebox.showwarning(
                "部分文件读取异常",
                f"共有 {len(issues)} 个文件读取失败或未返回结果：\n\n{detail}")

    def _row_values(self, idx):
        """按当前 entries / checked 状态生成一行显示值。

        不再使用 _scan_done 预生成的 rows：分批插入期间用户可能全选/反选/
        右键改来源，如果继续插入旧 rows，会出现“显示未勾但后台已勾”的脱节。
        """
        e = self.entries[idx]
        chosen = e.get("chosen")
        chosen_s = (chosen.strftime("%Y-%m-%d %H:%M:%S")
                    if chosen else (e.get("_note") or "无法解析"))
        kind_s = "视频" if e.get("kind") == "video" else "图片"
        conf = e.get("confidence") or ""
        conf_note = e.get("confidence_note") or ""
        conf_s = f"{conf} · {conf_note}" if conf else ""
        dir_name = e.get("dir_name") or ""
        parent_name = e.get("parent_name") or ""
        folders_s = f"{parent_name} / {dir_name}" if parent_name else dir_name
        size_s = format_size(e.get("size", 0))
        nametime_s, create_s, modify_s, source_s = _time_cells(e)
        if e.get("_written"):
            in_checked = False
            mark = "✔"
            source_s = "已写入"
            tag = "written"
        else:
            in_checked = idx in self.checked
            mark = "☑" if in_checked else "☐"
            if e.get("ext_mismatch") or not e.get("write_supported", True):
                tag = "mismatch"
            elif conf == "低":
                tag = "low"
            else:
                tag = {"高": "high", "中": "mid"}.get(conf, "")
        values = (mark, e["name"], kind_s, conf_s, source_s,
                  nametime_s, create_s, modify_s,
                  chosen_s, size_s, folders_s,
                  note_short(e, in_checked))
        return values, tag

    def _insert_rows(self, indices, start, token, chunk=500):
        """分批把行插入 Treeview，保持界面响应。

        indices 是 entries 索引列表；每一行在插入时通过 _row_values() 读取
        当前勾选/来源状态，避免分批加载期间“全选/反选/右键改来源”导致
        界面与 self.checked / self.entries 脱节。

        token 用于防止「用户重复点击扫描」时的竞态：
        清空树后旧的 after 任务若仍在队列，会插入旧数据造成 iid 冲突
        （TclError: Item 0 already exists）。token 变了就立即终止旧任务。
        """
        if token != self.load_token:
            return
        end = min(start + chunk, len(indices))
        for idx in indices[start:end]:
            try:
                values, tag = self._row_values(idx)
            except (IndexError, KeyError, TypeError):
                continue
            # iid 用真实列表索引，免疫任何排序/过滤造成的错位
            try:
                self.tree.insert("", "end", iid=str(idx), values=values,
                                 tags=(tag,) if tag else ())
            except tk.TclError:
                # 极端情况下 iid 已存在，先删再插，保证不中断整表加载
                try:
                    self.tree.delete(str(idx))
                    self.tree.insert("", "end", iid=str(idx), values=values,
                                     tags=(tag,) if tag else ())
                except tk.TclError:
                    continue
        if end < len(indices):
            self.progress_var.set(f"加载列表 {end}/{len(indices)}")
            self.root.after(10, lambda: self._insert_rows(indices, end, token, chunk))
        else:
            self.loading = False
            self.progress_var.set("已取消" if self.scan_cancelled else "完成")
            # 全部行插入完毕后再恢复当前排序并启用按钮
            try:
                if self._sort_col:
                    self._apply_current_sort()
                self._refresh_exiftool_ui_state()
                self._update_checked_label()
                self._draw_header_band()
            except tk.TclError:
                pass

    # ------------------------------------------------------------------
    # 筛选与搜索
    # ------------------------------------------------------------------
    def _is_filter_active(self):
        mode = (self.filter_var.get() or "全部").strip()
        kw = (self.search_var.get() or "").strip()
        return mode != "全部" or bool(kw)

    def _entry_matches_filter(self, idx):
        e = self.entries[idx]
        mode = (self.filter_var.get() or "全部").strip()
        if mode == "未勾选（待确认）":
            if e.get("_written") or idx in self.checked:
                return False
        elif mode == "已勾选":
            if idx not in self.checked:
                return False
        elif mode == "低置信/年份冲突":
            if e.get("confidence") != "低" and not has_year_conflict(e):
                return False
        elif mode == "扩展名/格式异常":
            if not (e.get("ext_mismatch") or not e.get("write_supported", True)):
                return False
        elif mode == "无可用时间":
            if e.get("chosen") is not None or e.get("_written"):
                return False
        elif mode == "仅图片":
            if e.get("kind") == "video":
                return False
        elif mode == "仅视频":
            if e.get("kind") != "video":
                return False
        elif mode == "已写入":
            if not e.get("_written"):
                return False

        kw = (self.search_var.get() or "").strip().lower()
        if kw:
            haystack = " ".join([
                e.get("name") or "",
                e.get("dir_name") or "",
                e.get("parent_name") or "",
                e.get("path") or "",
                e.get("_source") or "",
                e.get("confidence_note") or "",
                note_short(e, idx in self.checked),
            ]).lower()
            for tok in kw.split():
                if tok not in haystack:
                    return False
        return True

    def _on_search_var_changed(self, *args):
        if self._suppress_filter_trace:
            return
        if self._filter_after_id is not None:
            try:
                self.root.after_cancel(self._filter_after_id)
            except tk.TclError:
                pass
            self._filter_after_id = None
        try:
            self._filter_after_id = self.root.after(180, self._apply_filter)
        except tk.TclError:
            pass

    def _reset_filter(self):
        if self.scan_active or self.write_active:
            return
        self._suppress_filter_trace = True
        try:
            if self._filter_after_id is not None:
                try:
                    self.root.after_cancel(self._filter_after_id)
                except tk.TclError:
                    pass
                self._filter_after_id = None
            self.filter_var.set("全部")
            self.search_var.set("")
        finally:
            self._suppress_filter_trace = False
        self._apply_filter()

    def _apply_filter(self, event=None):
        if self._filter_after_id is not None:
            try:
                self.root.after_cancel(self._filter_after_id)
            except tk.TclError:
                pass
            self._filter_after_id = None
        if self.scan_active or self.write_active:
            return
        if not self.entries:
            self._filtered_indices = []
            self._clear_tree()
            self._update_checked_label()
            self._set_detail_hint()
            return

        self.load_token += 1
        self._filtered_indices = [
            i for i in range(len(self.entries))
            if self._entry_matches_filter(i)
        ]
        self._clear_tree()
        self._set_detail_hint()
        if self._filtered_indices:
            self.loading = True
            try:
                self.scan_btn.config(state="disabled")
                self.write_btn.config(state="disabled")
            except tk.TclError:
                pass
            self._insert_rows(list(self._filtered_indices), 0, self.load_token)
        else:
            self.loading = False
            self._refresh_exiftool_ui_state()
            self._update_checked_label()

    def _target_check_scope(self):
        """返回全选/全不选/反选/推荐勾选的作用域（有筛选时仅作用于当前显示条目）。"""
        if self._is_filter_active():
            return [i for i in self._filtered_indices
                    if 0 <= i < len(self.entries)]
        return list(range(len(self.entries)))

    # ------------------------------------------------------------------
    # 复选
    # ------------------------------------------------------------------
    def _sync_note(self, idx, update_detail=True):
        """把备注列刷新为最新的勾选状态（勾选/取消后调用）"""
        if not (0 <= idx < len(self.entries)):
            return
        try:
            self.tree.set(str(idx), "note",
                          note_short(self.entries[idx], idx in self.checked))
        except tk.TclError:
            pass
        if update_detail:
            try:
                if str(idx) in self.tree.selection():
                    self._update_detail()
            except tk.TclError:
                pass

    def _set_check(self, iid, checked):
        """设置某行勾选状态并刷新显示（保护已写入 ✔ 行）"""
        if self.write_active:
            return False
        try:
            idx = int(iid)
        except (TypeError, ValueError):
            return False
        if not (0 <= idx < len(self.entries)):
            return False
        if self.entries[idx].get("_written"):
            self.checked.discard(idx)
            return False
        if checked and not self._is_checkable(idx):
            return False
        if checked:
            self.checked.add(idx)
        else:
            self.checked.discard(idx)
        try:
            self.tree.set(iid, "sel", "☑" if checked else "☐")
        except tk.TclError:
            pass
        self._sync_note(idx)
        return True

    def _toggle_check(self, iid):
        if self.write_active:
            return
        try:
            idx = int(iid)
        except (TypeError, ValueError):
            return
        if self._set_check(iid, idx not in self.checked):
            self._update_checked_label()

    def _on_space_key(self, event=None):
        """空格键：切换当前选中行的勾选状态（保留已写入 ✔ 状态）。"""
        if self.write_active:
            return "break"
        sel = self.tree.selection()
        if not sel:
            return "break"
        idxs = []
        for iid in sel:
            try:
                idx = int(iid)
            except (TypeError, ValueError):
                continue
            if 0 <= idx < len(self.entries):
                idxs.append(idx)
        if not idxs:
            return "break"
        if len(idxs) == 1:
            self._toggle_check(str(idxs[0]))
            return "break"
        checkable_idxs = [i for i in idxs if self._is_checkable(i)]
        if not checkable_idxs:
            return "break"
        target = any(i not in self.checked for i in checkable_idxs)
        mark = "☑" if target else "☐"
        for idx in idxs:
            if self.entries[idx].get("_written"):
                self.checked.discard(idx)
                continue
            if target:
                if not self._is_checkable(idx):
                    continue
                self.checked.add(idx)
            else:
                self.checked.discard(idx)
            try:
                self.tree.set(str(idx), "sel", mark)
            except tk.TclError:
                pass
            self._sync_note(idx, update_detail=False)
        self._update_checked_label()
        self._update_detail()
        return "break"

    def _on_select_all_rows(self, event=None):
        """Ctrl+A：选中表格中全部行。"""
        children = self.tree.get_children()
        if children:
            self.tree.selection_set(children)
        return "break"

    def _is_checkable(self, idx):
        """该条目是否允许被「全选/反选/勾选同类」批量勾上。

        三类必须排除（与扫描时的默认勾选策略保持一致）：
          · 已写入（_written）——重复写入没有意义
          · 伪扩展名（ext_mismatch）——写入必然报错
          · 无可用时间（chosen is None）——没有值可写
        """
        try:
            e = self.entries[idx]
        except (IndexError, KeyError, TypeError):
            return False
        if e.get("_written") or e.get("ext_mismatch"):
            return False
        if not e.get("write_supported", True):
            return False
        return e.get("chosen") is not None

    def _sync_visible_check_marks(self, old_checked):
        """把 checked 变更同步到当前显示的 Treeview 行（跳过已写入 ✔ 行）。"""
        for iid in self.tree.get_children():
            try:
                idx = int(iid)
            except (TypeError, ValueError):
                continue
            if not (0 <= idx < len(self.entries)) or self.entries[idx].get("_written"):
                continue
            now = idx in self.checked
            if now == (idx in old_checked):
                continue
            self.tree.set(iid, "sel", "☑" if now else "☐")
            self._sync_note(idx, update_detail=False)

    def _check_all(self, checked):
        """全选/全不选（有筛选时仅作用于当前筛选显示的条目）。"""
        if self.write_active:
            return
        old = set(self.checked)
        scope = self._target_check_scope()
        if checked:
            for i in scope:
                if self._is_checkable(i):
                    self.checked.add(i)
        else:
            self.checked.difference_update(scope)
        self._sync_visible_check_marks(old)
        self._update_checked_label()
        self._update_detail()

    def _check_invert(self):
        """反选（有筛选时仅在当前筛选显示的条目内反选，仅限可勾选条目）。"""
        if self.write_active:
            return
        old = set(self.checked)
        scope = self._target_check_scope()
        for i in scope:
            if not self._is_checkable(i):
                self.checked.discard(i)
            elif i in old:
                self.checked.discard(i)
            else:
                self.checked.add(i)
        self._sync_visible_check_marks(old)
        self._update_checked_label()
        self._update_detail()

    def _check_recommended(self):
        """一键恢复「只勾可靠项（推荐）」，有筛选时仅重置当前显示条目。"""
        if self.write_active:
            return
        old = set(self.checked)
        scope = self._target_check_scope()
        rec = {
            i for i in scope
            if self._is_checkable(i)
            and is_safe_auto_source(self.entries[i])
            and not has_year_conflict(self.entries[i])
        }
        self.checked.difference_update(scope)
        self.checked.update(rec)
        self._sync_visible_check_marks(old)
        self._update_checked_label()
        self._update_detail()

    def _update_checked_label(self):
        total = len(self.entries) if self.entries else len(self.tree.get_children())
        if self.entries and self._is_filter_active():
            shown = len(self._filtered_indices)
            shown_checked = sum(1 for i in self._filtered_indices if i in self.checked)
            self.checked_var.set(
                f"已勾选 {len(self.checked)}/{total}（当前显示 {shown} 条，已勾 {shown_checked} 条）")
            self.filter_count_var.set(f"显示 {shown} / 共 {total} 条")
        else:
            self.checked_var.set(f"已勾选 {len(self.checked)}/{total}")
            self.filter_count_var.set(f"共 {total} 条" if total else "")

    # ------------------------------------------------------------------
    # 详情区 / 表头色带
    # ------------------------------------------------------------------
    def _detail_key(self, event):
        """详情区只读：允许复制/全选/移动光标，拦截其它编辑按键"""
        if (event.state & 0x4) and event.keysym.lower() in ("c", "a", "insert"):
            return None
        if event.keysym in ("Left", "Right", "Up", "Down", "Home", "End",
                            "Prior", "Next", "Shift_L", "Shift_R",
                            "Control_L", "Control_R"):
            return None
        return "break"

    def _clear_preview(self, text="暂无预览"):
        self._preview_token += 1
        self._preview_path = None
        if self._preview_after_id is not None:
            try:
                self.root.after_cancel(self._preview_after_id)
            except tk.TclError:
                pass
            self._preview_after_id = None
        self._preview_photo = None
        try:
            self.preview_label.config(image="", text=text)
        except (AttributeError, tk.TclError):
            pass

    def _schedule_thumbnail(self, entry):
        path = entry.get("path") or ""
        kind = entry.get("kind") or "image"
        eff_ext = _effective_ext(entry)
        self._preview_token += 1
        token = self._preview_token
        self._preview_path = path
        if self._preview_after_id is not None:
            try:
                self.root.after_cancel(self._preview_after_id)
            except tk.TclError:
                pass
            self._preview_after_id = None

        if not path:
            self._clear_preview("暂无预览")
            return

        cache_key = os.path.normcase(os.path.normpath(path))
        if cache_key in self._thumb_cache:
            self._apply_preview_result(token, path, self._thumb_cache[cache_key])
            return

        if self.write_active:
            self._preview_photo = None
            try:
                self.preview_label.config(image="", text="写入中...")
            except (AttributeError, tk.TclError):
                pass
            return

        self._preview_photo = None
        try:
            self.preview_label.config(image="", text="加载预览...")
        except (AttributeError, tk.TclError):
            pass
        try:
            self._preview_after_id = self.root.after(
                120, lambda: self._start_thumbnail_load(token, path, kind, eff_ext))
        except tk.TclError:
            pass

    def _start_thumbnail_load(self, token, path, kind, eff_ext):
        self._preview_after_id = None
        if token != self._preview_token or self.write_active:
            return

        def worker():
            res = _load_thumbnail_pil_or_bytes(path, kind=kind, eff_ext=eff_ext)
            self._post_ui(self._apply_preview_result, token, path, res)

        threading.Thread(target=worker, daemon=True).start()

    def _apply_preview_result(self, token, path, res):
        if token != self._preview_token:
            return
        cache_key = os.path.normcase(os.path.normpath(path))
        kind_tag, payload = res if isinstance(res, tuple) and len(res) == 2 else ("none", "暂无预览")
        if kind_tag in ("pil", "tk_bytes"):
            if len(self._thumb_cache) >= 64:
                self._thumb_cache.clear()
            self._thumb_cache[cache_key] = res

        try:
            if kind_tag == "pil" and PIL_AVAILABLE and ImageTk is not None:
                photo = ImageTk.PhotoImage(payload, master=self.root)
                self._preview_photo = photo
                self.preview_label.config(image=photo, text="")
                return
            if kind_tag == "tk_bytes":
                photo = tk.PhotoImage(data=payload, master=self.root)
                self._preview_photo = photo
                self.preview_label.config(image=photo, text="")
                return
        except Exception:
            pass

        self._preview_photo = None
        try:
            self.preview_label.config(image="", text=str(payload or "暂无预览"))
        except (AttributeError, tk.TclError):
            pass

    def _open_selected_file(self, event=None):
        """通过系统默认程序打开当前选中文件（供双击与点击缩略图复用）。"""
        if self.write_active:
            return
        path = self._preview_path
        if not path:
            sel = self.tree.selection()
            if sel:
                try:
                    path = self.entries[int(sel[0])].get("path")
                except (ValueError, IndexError, TypeError):
                    path = None
        if not path:
            return
        if not os.path.exists(path):
            messagebox.showerror("打开失败", "文件不存在（可能已被移动、改名或删除）：\n" + str(path))
            return
        try:
            os.startfile(path)
        except (OSError, AttributeError) as ex:
            messagebox.showerror("打开失败", f"{ex}\n\n{path}")

    def _set_detail_hint(self):
        """详情区空闲时的说明文字"""
        self._clear_preview("暂无预览")
        try:
            t = self.detail
            t.delete("1.0", "end")
            t.insert("end", "在上方点击任意一行，这里显示：\n"
                            "① 左侧显示文件缩略图预览（单击缩略图可打开原文件）\n"
                            "② 三个候选时间的彩色对照（绿=文件名 / 蓝=创建 / 橙=修改），★ 表示本次采用哪一项\n"
                            "③ 完整备注：采用原因、剔除项、目录核对、同目录已知参考时间、下一步建议", "hint")
        except tk.TclError:
            pass

    def _draw_header_band(self):
        """在表格上方绘制与三时间列对齐的彩色色带（随水平滚动同步）"""
        try:
            c = self.hdr_canvas
            c.delete("all")
            x = 0
            for col in self.tree["columns"]:
                w = int(self.tree.column(col, "width"))
                if col in _TIME_COLORS:
                    c.create_rectangle(x, 0, x + w, 5, fill=_TIME_COLORS[col], outline="")
                x += w
            c.configure(scrollregion=(0, 0, max(x, 1), 5))
            # 窗口缩放/重绘后恢复当前水平滚动位置，否则色带会跳回最左边
            try:
                c.xview_moveto(self.tree.xview()[0])
            except (tk.TclError, IndexError):
                pass
        except tk.TclError:
            pass

    def _update_detail(self, event=None):
        """选中行时，把「三时间彩色对照 + 完整备注」显示到详情区并异步加载缩略图"""
        if not getattr(self, "entries", None):
            self._set_detail_hint()
            return
        sel = self.tree.selection()
        if not sel:
            self._set_detail_hint()
            return
        try:
            idx = int(sel[0])
            e = self.entries[idx]
        except (ValueError, IndexError, KeyError):
            self._set_detail_hint()
            return

        self._schedule_thumbnail(e)
        t = self.detail
        try:
            t.delete("1.0", "end")

            nt = e.get("name_time")
            src = e.get("_source") or ""
            name_label = e.get("name_time_kind") or "文件名时间"
            rows = [
                ("nametime", name_label, nt.strftime("%Y-%m-%d %H:%M:%S") if nt else "（无）",
                 "文件名" in src or src == "大疆实况拍摄时间"),
                ("create", "创建时间", _fmt_time_str(e.get("fs_create", "")) or "（无）",
                 "创建" in src),
                ("modify", "修改时间", _fmt_time_str(e.get("fs_modify", "")) or "（无）",
                 "修改" in src),
            ]
            for tag, label, val, used in rows:
                t.insert("end", f"{label}：", (tag, "bold"))
                t.insert("end", ("★ " if used else "   ") + val
                         + ("   ← 本次采用" if used else "") + "\n", tag)
            if src and not any(r[3] for r in rows):
                t.insert("end", "本次采用：", ("note", "bold"))
                t.insert("end", src + "\n", "note")

            t.insert("end", "\n")
            t.insert("end", note_text(e, idx in self.checked), "note")
            t.yview_moveto(0.0)
        except tk.TclError:
            pass


    # ------------------------------------------------------------------
    # 事件
    # ------------------------------------------------------------------
    def _on_click(self, event):
        """单击「选择」列时切换勾选"""
        region = self.tree.identify_region(event.x, event.y)
        if region != "cell":
            return
        col = self.tree.identify_column(event.x)
        if col != "#1":      # 第 1 列是「选择」
            return
        iid = self.tree.identify_row(event.y)
        if iid:
            self._toggle_check(iid)

    def _on_double_click(self, event):
        """双击行：用系统默认程序打开该文件（图片预览/视频播放）"""
        if self.write_active:
            # 写入期间文件可能正被 ExifTool 替换，打开它容易造成锁定/半写状态
            return
        region = self.tree.identify_region(event.x, event.y)
        if region != "cell":
            return
        if self.tree.identify_column(event.x) == "#1":
            # 第 1 列是勾选列；双击勾选框不应打开文件
            return
        iid = self.tree.identify_row(event.y)
        if not iid:
            return
        try:
            idx = int(iid)
            e = self.entries[idx]
        except (ValueError, IndexError):
            return
        path = e.get("path")
        if not path or not os.path.exists(path):
            messagebox.showerror("打开失败", "文件不存在（可能已被移动、改名或删除）：\n" + str(path))
            return
        try:
            os.startfile(path)   # Windows 默认关联程序打开（SMB 路径同样有效）
        except (OSError, AttributeError) as ex:
            messagebox.showerror("打开失败", f"{ex}\n\n{path}")

    def _on_right_click(self, event):
        """右键：支持单选和多选批量操作。

        若右键落在已选中的多行之一，则对全部选中行生效；
        否则先选中被右键的那一行，再对单行生效。
        """
        if self.write_active:
            return
        iid = self.tree.identify_row(event.y)
        if not iid:
            return

        sel = self.tree.selection()
        if iid not in sel:
            # 右键的是未选中的行 → 只操作这一行
            self.tree.selection_set(iid)
            sel = (iid,)

        self._ctx_iids = list(sel)

        # 判断是否有可用来源，动态启用菜单项
        has_name = False
        has_dir = False
        has_neighbor = False
        has_chosen = False
        has_mismatch = False
        for s in sel:
            try:
                e = self.entries[int(s)]
            except (ValueError, IndexError):
                continue
            if e.get("name_time"):
                has_name = True
            if e.get("_neighbor_dt") is not None:
                has_neighbor = True
            if e.get("chosen") is not None:
                has_chosen = True
            if e.get("ext_mismatch"):
                has_mismatch = True
            ctx = extract_dir_context(e["path"], self.scan_root)
            if ctx.get("year") is not None and ctx.get("month") is not None:
                has_dir = True
        try:
            self.menu.entryconfig(self._menu_idx_name, state="normal" if has_name else "disabled")
            self.menu.entryconfig(self._menu_idx_dir, state="normal" if has_dir else "disabled")
            self.menu.entryconfig(self._menu_idx_dir_seq, state="normal" if has_dir else "disabled")
            self.menu.entryconfig(self._menu_idx_neighbor, state="normal" if has_neighbor else "disabled")
            self.menu.entryconfig(self._menu_idx_offset, state="normal" if has_chosen else "disabled")
            self.menu.entryconfig(self._menu_idx_fix, state="normal" if has_mismatch else "disabled")
        except tk.TclError:
            pass

        try:
            self.menu.tk_popup(event.x_root, event.y_root)
        finally:
            self.menu.grab_release()

    def _open_in_explorer(self):
        """在资源管理器中打开文件所在目录并选中文件。"""
        idxs = self._ctx_indices()
        if not idxs:
            return
        e = self.entries[idxs[0]]
        path = e.get("path")
        if not path:
            return
        path = os.path.normpath(path)
        try:
            if os.path.exists(path):
                # explorer /select, 会把文件选中；路径作为独立参数传，避免引号问题
                subprocess.Popen(["explorer", "/select,", path])
            else:
                folder = os.path.dirname(path)
                if os.path.isdir(folder):
                    subprocess.Popen(["explorer", folder])
                else:
                    messagebox.showerror(
                        "打开失败", f"路径不存在：\n{path}")
        except OSError as ex:
            messagebox.showerror("打开失败", f"{ex}\n\n{path}")

    def _ctx_indices(self):
        """把右键时的 iid 列表转成 entries 索引列表"""
        out = []
        for iid in getattr(self, "_ctx_iids", []):
            try:
                idx = int(iid)
            except (TypeError, ValueError):
                continue
            if 0 <= idx < len(self.entries):
                out.append(idx)
        return out

    def _check_selected(self, checked):
        """勾选 / 取消勾选当前右键选中的所有行（保护已写入 ✔ 状态）"""
        if self.write_active:
            return
        idxs = self._ctx_indices()
        if not idxs:
            return
        mark = "☑" if checked else "☐"
        for idx in idxs:
            if self.entries[idx].get("_written"):
                self.checked.discard(idx)
                continue
            if checked:
                if not self._is_checkable(idx):
                    continue
                self.checked.add(idx)
            else:
                self.checked.discard(idx)
            try:
                self.tree.set(str(idx), "sel", mark)
            except tk.TclError:
                pass
            self._sync_note(idx, update_detail=False)
        self._update_checked_label()
        self._update_detail()

    def _check_selected_same_type(self):
        """勾选「同目录 + 同类型（图片/视频）」的所有行，便于批量处理一类"""
        if self.write_active:
            return
        idxs = self._ctx_indices()
        if not idxs:
            return
        keys = set()
        for idx in idxs:
            e = self.entries[idx]
            keys.add((os.path.dirname(e["path"]).lower(), e.get("kind", "")))
        count = 0
        for i, e in enumerate(self.entries):
            k = (os.path.dirname(e["path"]).lower(), e.get("kind", ""))
            if k in keys and self._is_checkable(i):
                self.checked.add(i)
                count += 1
                try:
                    self.tree.set(str(i), "sel", "☑")
                except tk.TclError:
                    pass
                self._sync_note(i, update_detail=False)
        self._update_checked_label()
        self._update_detail()
        messagebox.showinfo("已勾选", f"已勾选 {count} 个同类文件（同目录 + 同类型）")

    def _pick_source(self, source):
        """把右键选中的所有行切换到指定的时间来源（支持批量）"""
        if self.write_active:
            return
        idxs = self._ctx_indices()
        if not idxs:
            return

        changed = 0
        changed_idxs = []
        skipped = []

        for idx in idxs:
            e = self.entries[idx]

            # 取对应来源的时间
            if source == "文件名时间戳":
                t = e.get("name_time")
            elif source == "文件修改时间":
                t = parse_exif_time(e.get("fs_modify", ""))
            elif source == "文件创建时间":
                t = parse_exif_time(e.get("fs_create", ""))
            else:
                t = None

            if t is None or not is_writable_target_time(t, e.get("kind", "image")):
                skipped.append(e.get("name") or e.get("path"))
                continue

            e["chosen"] = t
            e["_source"] = source
            # 用户重新指定时间后，之前的「已写入」标记要清掉，否则无法再次勾选写入
            e["_written"] = False
            e["_picked_detail"] = f"用户右键指定使用【{source}】"
            e["_dji_export_mismatch"] = False
            e["_folder_date_auto"] = False
            e["_folder_date_manual"] = False
            e["_pair"] = False
            e["_pair_auto_safe"] = False
            e["_dropped_detail"] = []
            e["_date_from_name"] = (source == "文件名时间戳")
            e["_time_placeholder"] = (
                source == "文件名时间戳" and not e.get("name_has_hms"))
            # 重算置信度
            ctx = extract_dir_context(e["path"], self.scan_root)
            conf, conf_note = calc_confidence(
                t, ctx, source=source, has_hms=e.get("name_has_hms"))
            e["confidence"] = conf
            e["confidence_note"] = conf_note
            self._check_external_partner_conflict(idx)
            self._refresh_row(idx, t, source, conf, conf_note, update_detail=False)
            self._auto_check(idx, update_summary=False)
            changed += 1
            changed_idxs.append(idx)

        sync_total = sum(self._sync_live_pair(i) for i in changed_idxs)
        ext_conflicts = sum(
            1 for i in changed_idxs
            if self.entries[i].get("_unsynced_external_partner"))
        self._update_checked_label()
        self._update_detail()
        if skipped and changed == 0:
            messagebox.showwarning("提示", f"所选的 {len(skipped)} 个文件都没有可用的「{source}」")
        else:
            msg = f"已切换 {changed} 个文件到「{source}」。"
            if skipped:
                msg += f"\n另有 {len(skipped)} 个文件该来源不可用，已跳过。"
            if sync_total:
                msg += f"\n已把 {sync_total} 个同名实况照片的另一半同步为同一时间。"
            if ext_conflicts:
                msg += (f"\n注意：有 {ext_conflicts} 个文件的同名实况另一半已有内部时间"
                        "（不在待修复列表），两端时间不一致可能导致相册无法合并。")
            if skipped or ext_conflicts:
                messagebox.showwarning(
                    "完成（需留意）" if ext_conflicts and not skipped else "完成（有跳过）",
                    msg)
            else:
                self.info_var.set(msg)

    def _compute_sequential_seconds(self, idxs, per_directory=False):
        """按「目录 + 自然文件名顺序」分配 +0, +1, +2... 秒偏移，同组实况共享同一秒。"""
        idx_set = set(idxs)

        def _sort_key(idx):
            e = self.entries[idx]
            p = e.get("path") or ""
            d_norm = os.path.normcase(os.path.normpath(os.path.dirname(p)))
            name = e.get("name") or os.path.basename(p)
            stem = os.path.splitext(name)[0]
            return (
                d_norm,
                natural_sort_key(_canonical_live_stem(stem)),
                natural_sort_key(name),
                0 if e.get("kind") == "image" else 1,
                idx,
            )

        ordered = sorted(idxs, key=_sort_key)
        offsets = {}
        dir_counters = {}
        global_counter = 0
        for idx in ordered:
            if idx in offsets:
                continue
            p = self.entries[idx].get("path") or ""
            d_norm = os.path.normcase(os.path.normpath(os.path.dirname(p)))
            if per_directory:
                off = dir_counters.get(d_norm, 0)
                dir_counters[d_norm] = off + 1
            else:
                off = global_counter
                global_counter += 1
            offsets[idx] = off
            for partner_idx in self._live_counterparts(idx):
                if partner_idx in idx_set:
                    offsets.setdefault(partner_idx, off)
        return offsets

    def _pick_dir_date(self, sequential_inc=False):
        """把所选行的时间改为「文件夹日期」，可选按自然文件名顺序递增 1 秒。

        典型场景：`2019-08-29 泰国旅游` 目录下的 `IMG_0001.JPG`——文件名无时间、
        文件系统时间被网盘下载刷新成今天，只有目录名保留了真实日期。
        时间默认取当天 00:00:00（递增模式为 00:00:00, 00:00:01, ...）；
        目录只到年月时，日取 1 号。
        """
        if self.write_active:
            return
        idxs = self._ctx_indices()
        if not idxs:
            return
        base_map = {}
        skipped = []
        bad_date = 0
        for idx in idxs:
            e = self.entries[idx]
            ctx = extract_dir_context(e["path"], self.scan_root)
            y, mo, d = ctx.get("year"), ctx.get("month"), ctx.get("day")
            if y is None or mo is None:
                skipped.append(e.get("name") or e.get("path"))
                continue
            try:
                base_t = datetime.datetime(y, mo, d or 1, 0, 0, 0)
            except ValueError:
                skipped.append(e.get("name") or e.get("path"))
                bad_date += 1
                continue
            base_map[idx] = (y, mo, d, base_t)

        offsets = (
            self._compute_sequential_seconds(list(base_map), per_directory=True)
            if sequential_inc else {})

        changed = 0
        changed_idxs = []
        for idx in idxs:
            if idx not in base_map:
                continue
            e = self.entries[idx]
            y, mo, d, base_t = base_map[idx]
            sec_off = offsets.get(idx, 0)
            t = base_t + datetime.timedelta(seconds=sec_off)
            if not is_writable_target_time(t, e.get("kind", "image")):
                # 例如目录名写成 2099-01-01 或视频早于 1904 年：拦截不合理/容器不支持的时间
                skipped.append(e.get("name") or e.get("path"))
                bad_date += 1
                continue

            # 目录日期作来源时，置信度按「目录信息完整度」给；
            # 不能再用 calc_confidence 与目录自我比对（那会恒为「高」，失去意义）
            time_note = f"按文件名递增 +{sec_off} 秒（{t:%H:%M:%S}）" if sequential_inc else "时间固定为 00:00:00"
            if d is not None:
                conf, conf_note = "中", (
                    f"日期取自目录（{y}-{mo:02d}-{d:02d}）；"
                    f"{time_note}，属于推断")
            else:
                conf, conf_note = "低", (
                    f"取自目录年月（{y}-{mo:02d}）；"
                    f"日按 1 号、{time_note}，属于推断")

            e["chosen"] = t
            e["_source"] = "文件夹日期"
            e["_note"] = ("用户指定使用文件夹日期（按顺序递增1秒）"
                         if sequential_inc else "用户指定使用文件夹日期")
            e["_folder_date_auto"] = False
            e["_folder_date_manual"] = True
            e["_pair"] = False
            e["_pair_auto_safe"] = False
            e["_dji_export_mismatch"] = False
            e["_date_from_name"] = False
            e["_time_placeholder"] = True
            e["_dropped_detail"] = []
            e["folder_exact_date"] = (
                datetime.datetime(y, mo, d, 0, 0, 0)
                if d is not None else None)
            e["_written"] = False          # 允许重新勾选写入
            e["_picked_detail"] = (
                f"用户右键指定使用文件夹日期（{y}-{mo:02d}"
                + (f"-{d:02d}" if d is not None else "，日按 1 号")
                + f"，{time_note}）")
            e["confidence"] = conf
            e["confidence_note"] = conf_note
            self._check_external_partner_conflict(idx)
            self._refresh_row(idx, t, "文件夹日期", conf, conf_note, update_detail=False)
            self._auto_check(idx, update_summary=False)
            changed += 1
            changed_idxs.append(idx)

        sync_total = sum(self._sync_live_pair(i) for i in changed_idxs)
        ext_conflicts = sum(
            1 for i in changed_idxs
            if self.entries[i].get("_unsynced_external_partner"))
        self._update_checked_label()
        self._update_detail()
        if changed == 0:
            if bad_date:
                messagebox.showwarning(
                    "提示",
                    f"所选的 {len(skipped)} 个文件中，{bad_date} 个目录日期不合理"
                    "（未来、过早或日期无效），已跳过。")
            else:
                messagebox.showwarning(
                    "提示",
                    f"所选的 {len(skipped)} 个文件所在目录没有可识别的年月信息")
        else:
            extra = f"\n{len(skipped)} 个文件目录无可用日期，已跳过。" if skipped else ""
            if bad_date:
                extra += f"\n其中 {bad_date} 个目录日期不合理（未来、过早或日期无效）。"
            if sync_total:
                extra += f"\n已把 {sync_total} 个同名实况照片的另一半同步为同一时间。"
            if ext_conflicts:
                extra += (f"\n注意：有 {ext_conflicts} 个文件的同名实况另一半已有内部时间"
                          "（不在待修复列表），两端时间不一致可能导致相册无法合并。")
            mode_tip = "（按文件名递增 1 秒）" if sequential_inc else ""
            msg = f"已把 {changed} 个文件的时间改为文件夹日期{mode_tip}。{extra}"
            if skipped or bad_date or ext_conflicts:
                messagebox.showwarning(
                    "完成（需留意）" if ext_conflicts and not (skipped or bad_date) else "完成（有跳过）",
                    msg)
            else:
                self.info_var.set(msg)

    def _pick_neighbor_time(self):
        """借用同目录下自然文件名最相邻已知文件的拍摄时间。"""
        if self.write_active:
            return
        idxs = self._ctx_indices()
        if not idxs:
            return
        changed = 0
        changed_idxs = []
        skipped = []
        for idx in idxs:
            e = self.entries[idx]
            nb_dt = e.get("_neighbor_dt")
            nb_name = e.get("_neighbor_name") or ""
            if nb_dt is None or not is_writable_target_time(nb_dt, e.get("kind", "image")):
                skipped.append(e.get("name") or e.get("path"))
                continue
            e["chosen"] = nb_dt
            e["_source"] = "同目录相邻文件"
            e["_note"] = f"借用相邻文件 {nb_name} 的拍摄时间" if nb_name else "借用同目录相邻文件时间"
            e["_written"] = False
            e["_picked_detail"] = (
                f"借用同目录相邻文件 {nb_name} 的时间 {nb_dt:%Y-%m-%d %H:%M:%S}")
            e["_dji_export_mismatch"] = False
            e["_folder_date_auto"] = False
            e["_folder_date_manual"] = False
            e["_pair"] = False
            e["_pair_auto_safe"] = False
            e["_date_from_name"] = False
            e["_time_placeholder"] = False
            e["_dropped_detail"] = []
            ctx = extract_dir_context(e["path"], self.scan_root)
            conf, conf_note = calc_confidence(
                nb_dt, ctx, source="同目录相邻文件", has_hms=True)
            e["confidence"] = conf
            e["confidence_note"] = conf_note
            self._check_external_partner_conflict(idx)
            self._refresh_row(idx, nb_dt, "同目录相邻文件", conf, conf_note, update_detail=False)
            self._auto_check(idx, update_summary=False)
            changed += 1
            changed_idxs.append(idx)

        sync_total = sum(self._sync_live_pair(i) for i in changed_idxs)
        ext_conflicts = sum(
            1 for i in changed_idxs
            if self.entries[i].get("_unsynced_external_partner"))
        self._update_checked_label()
        self._update_detail()
        if changed == 0:
            messagebox.showwarning("提示", "所选文件所在目录没有可用的相邻已知拍摄时间")
            return
        msg = f"已为 {changed} 个文件借用同目录相邻文件拍摄时间。"
        if skipped:
            msg += f"\n另有 {len(skipped)} 个文件无可用相邻时间或超出限制，已跳过。"
        if sync_total:
            msg += f"\n已把 {sync_total} 个同名实况照片的另一半同步为同一时间。"
        if ext_conflicts:
            msg += (f"\n注意：有 {ext_conflicts} 个文件的同名实况另一半已有内部时间"
                    "（不在待修复列表），两端时间不一致可能导致相册无法合并。")
        if skipped or ext_conflicts:
            messagebox.showwarning("完成（需留意）", msg)
        else:
            self.info_var.set(msg)

    def _ask_manual_time_dialog(self, init_str, count):
        """弹窗输入手动拍摄时间，并可选「按文件名递增 1 秒」。返回 (str, seq_bool) 或 None。"""
        dlg = tk.Toplevel(self.root)
        dlg.title("手动指定拍摄时间")
        dlg.transient(self.root)
        dlg.resizable(False, False)

        res = {"val": None}
        frm = ttk.Frame(dlg, padding=12)
        frm.pack(fill="both", expand=True)
        ttk.Label(
            frm,
            text=f"请输入拍摄时间（将赋给所选的 {count} 个文件）：\n"
                 "支持格式：YYYY-MM-DD HH:MM:SS、YYYY/MM/DD HH:MM、YYYY-MM-DD（仅填日期按 00:00:00）",
            justify="left",
        ).pack(anchor="w")

        time_var = tk.StringVar(value=init_str or "")
        entry = ttk.Entry(frm, textvariable=time_var, width=38)
        entry.pack(fill="x", pady=(8, 8))
        seq_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            frm,
            text="按文件名自然顺序每张递增 1 秒（保持相册顺序，同组实况照片共用同一秒）",
            variable=seq_var,
        ).pack(anchor="w", pady=(0, 10))

        btns = ttk.Frame(frm)
        btns.pack(fill="x")

        def _ok(ev=None):
            res["val"] = (time_var.get().strip(), bool(seq_var.get()))
            dlg.destroy()

        def _cancel(ev=None):
            res["val"] = None
            dlg.destroy()

        ttk.Button(btns, text="取消", command=_cancel).pack(side="right", padx=(6, 0))
        ttk.Button(btns, text="确定", command=_ok).pack(side="right")
        dlg.bind("<Return>", _ok)
        dlg.bind("<Escape>", _cancel)
        dlg.protocol("WM_DELETE_WINDOW", _cancel)
        entry.focus_set()
        entry.select_range(0, "end")
        dlg.grab_set()
        self.root.wait_window(dlg)
        return res["val"]

    def _apply_manual_time(self, idxs, raw_str, sequential_inc=False):
        """校验并批量应用手动指定时间（可选按文件名顺序递增 1 秒）。"""
        t0, has_hms = parse_manual_time_input(raw_str)
        if t0 is None:
            messagebox.showerror(
                "格式错误",
                "无法识别的时间格式，请使用如 2023-05-01 14:30:25、"
                "2023/05/01 14:30 或 2023-05-01")
            return False
        if not is_reasonable_time(t0, min_year=MIN_ARCHIVE_YEAR):
            messagebox.showerror(
                "时间不合理",
                f"时间超出合理范围（{MIN_ARCHIVE_YEAR} 年 ~ 今天）")
            return False
        if t0 < MIN_VIDEO_DATETIME and all(
                self.entries[i].get("kind") == "video" for i in idxs):
            messagebox.showerror(
                "时间不适用",
                "MP4/MOV 视频受 QuickTime 格式限制，拍摄时间不能早于 1904-01-02")
            return False

        offsets = (
            self._compute_sequential_seconds(idxs, per_directory=False)
            if sequential_inc else {})

        changed = 0
        changed_idxs = []
        skipped_invalid = []
        for idx in idxs:
            e = self.entries[idx]
            sec_off = offsets.get(idx, 0)
            t = t0 + datetime.timedelta(seconds=sec_off)
            if not is_writable_target_time(t, e.get("kind", "image")):
                skipped_invalid.append(e.get("name") or e.get("path"))
                continue
            e["chosen"] = t
            e["_source"] = "手动指定"
            e["_note"] = "用户手动指定时间（按顺序递增1秒）" if sequential_inc else "用户手动指定时间"
            e["_written"] = False          # 允许重新勾选写入
            seq_txt = f"（按文件名递增 +{sec_off} 秒）" if sequential_inc else ""
            date_txt = "（仅日期，时间按 00:00:00）" if (not has_hms and not sequential_inc) else ""
            e["_picked_detail"] = f"用户手动输入 {t:%Y-%m-%d %H:%M:%S}{seq_txt}{date_txt}"
            e["_dji_export_mismatch"] = False
            e["_folder_date_auto"] = False
            e["_folder_date_manual"] = False
            e["_pair"] = False
            e["_pair_auto_safe"] = False
            e["_date_from_name"] = False
            e["_time_placeholder"] = (not has_hms and not sequential_inc)
            e["_dropped_detail"] = []
            ctx = extract_dir_context(e["path"], self.scan_root)
            conf, conf_note = calc_confidence(
                t, ctx, source="手动指定", has_hms=(has_hms or sequential_inc))
            e["confidence"] = conf
            e["confidence_note"] = conf_note
            self._check_external_partner_conflict(idx)
            self._refresh_row(idx, t, "手动指定", conf, conf_note, update_detail=False)
            self._auto_check(idx, update_summary=False)
            changed += 1
            changed_idxs.append(idx)

        sync_total = sum(self._sync_live_pair(i) for i in changed_idxs)
        ext_conflicts = sum(
            1 for i in changed_idxs
            if self.entries[i].get("_unsynced_external_partner"))
        self._update_checked_label()
        self._update_detail()
        if sequential_inc and changed > 1:
            msg = f"已从 {t0:%Y-%m-%d %H:%M:%S} 起，按文件名顺序为 {changed} 个文件递增设置拍摄时间"
        else:
            msg = f"已把 {changed} 个文件的时间设为 {t0:%Y-%m-%d %H:%M:%S}"
        if skipped_invalid:
            msg += (f"\n另有 {len(skipped_invalid)} 个文件超出时间范围或 QuickTime 1904-01-02 "
                    "限制，已跳过。")
        if sync_total:
            msg += f"\n已把 {sync_total} 个同名实况照片的另一半同步为同一时间。"
        if ext_conflicts:
            msg += (f"\n注意：有 {ext_conflicts} 个文件的同名实况另一半已有内部时间"
                    "（不在待修复列表），两端时间不一致可能导致相册无法合并。")
        if ext_conflicts or skipped_invalid:
            messagebox.showwarning("完成（需留意）", msg)
        else:
            self.info_var.set(msg)
        return True

    def _pick_manual_time(self):
        """手动输入时间，批量赋给所选行（支持按文件名顺序递增 1 秒）"""
        if self.write_active:
            return
        idxs = self._ctx_indices()
        if not idxs:
            return

        init = ""
        try:
            cur = self.entries[idxs[0]].get("chosen")
            if cur:
                init = cur.strftime("%Y-%m-%d %H:%M:%S")
        except (IndexError, KeyError):
            pass

        ans = self._ask_manual_time_dialog(init, len(idxs))
        if not ans:
            return
        raw_str, sequential_inc = ans
        if not raw_str:
            return
        self._apply_manual_time(idxs, raw_str, sequential_inc=sequential_inc)

    def _ask_time_offset_dialog(self, count):
        """弹窗输入时间整体偏移表达式（如 +8h / -1d 2h）。"""
        dlg = tk.Toplevel(self.root)
        dlg.title("时间整体偏移")
        dlg.transient(self.root)
        dlg.resizable(False, False)

        res = {"val": None}
        frm = ttk.Frame(dlg, padding=12)
        frm.pack(fill="both", expand=True)
        ttk.Label(
            frm,
            text=f"对所选的 {count} 个文件在当前目标时间基础上整体加减偏移：\n"
                 "支持格式：+8h（加8小时）、-8h（减8小时）、+1d（加1天）、\n"
                 "-1d 2h（减1天2小时）、+30m（加30分钟）、-05:30",
            justify="left",
        ).pack(anchor="w")

        off_var = tk.StringVar(value="+8h")
        entry = ttk.Entry(frm, textvariable=off_var, width=36)
        entry.pack(fill="x", pady=(8, 6))

        presets = ttk.Frame(frm)
        presets.pack(fill="x", pady=(0, 10))
        ttk.Label(presets, text="常用:").pack(side="left")
        for label, expr in (
            ("-1天", "-1d"), ("-8小时", "-8h"), ("-1小时", "-1h"),
            ("+1小时", "+1h"), ("+8小时", "+8h"), ("+1天", "+1d"),
        ):
            ttk.Button(
                presets, text=label, width=6,
                command=lambda v=expr: off_var.set(v),
            ).pack(side="left", padx=(4, 0))

        btns = ttk.Frame(frm)
        btns.pack(fill="x")

        def _ok(ev=None):
            res["val"] = off_var.get().strip()
            dlg.destroy()

        def _cancel(ev=None):
            res["val"] = None
            dlg.destroy()

        ttk.Button(btns, text="取消", command=_cancel).pack(side="right", padx=(6, 0))
        ttk.Button(btns, text="确定", command=_ok).pack(side="right")
        dlg.bind("<Return>", _ok)
        dlg.bind("<Escape>", _cancel)
        dlg.protocol("WM_DELETE_WINDOW", _cancel)
        entry.focus_set()
        entry.select_range(0, "end")
        dlg.grab_set()
        self.root.wait_window(dlg)
        return res["val"]

    def _apply_time_offset(self, idxs, delta, expr_label=""):
        """对所选条目的当前 chosen 时间整体应用 timedelta 偏移（实况配对不二次叠加）。"""
        if delta is None or delta.total_seconds() == 0:
            return False
        base_times = {}
        skipped = []
        for idx in idxs:
            e = self.entries[idx]
            cur = e.get("chosen")
            if cur is None:
                skipped.append(e.get("name") or e.get("path"))
                continue
            base_times[idx] = cur

        label_s = expr_label or f"{int(delta.total_seconds()):+d}s"
        changed = 0
        changed_idxs = []
        for idx in idxs:
            if idx not in base_times:
                continue
            e = self.entries[idx]
            old_t = base_times[idx]
            new_t = old_t + delta
            if not is_writable_target_time(new_t, e.get("kind", "image")):
                skipped.append(e.get("name") or e.get("path"))
                continue
            old_placeholder = bool(e.get("_time_placeholder"))
            has_hms = not old_placeholder or (delta.seconds != 0)
            e["chosen"] = new_t
            e["_source"] = "手动指定（时间偏移）"
            e["_note"] = f"时间整体偏移 {label_s}"
            e["_written"] = False
            e["_picked_detail"] = (
                f"原时间 {old_t:%Y-%m-%d %H:%M:%S} 整体偏移 {label_s} "
                f"→ {new_t:%Y-%m-%d %H:%M:%S}")
            e["_dji_export_mismatch"] = False
            e["_folder_date_auto"] = False
            e["_folder_date_manual"] = False
            e["_pair"] = False
            e["_pair_auto_safe"] = False
            e["_date_from_name"] = False
            e["_time_placeholder"] = not has_hms
            e["_dropped_detail"] = []
            ctx = extract_dir_context(e["path"], self.scan_root)
            conf, conf_note = calc_confidence(
                new_t, ctx, source="手动指定", has_hms=has_hms)
            e["confidence"] = conf
            e["confidence_note"] = conf_note
            self._check_external_partner_conflict(idx)
            self._refresh_row(idx, new_t, "手动指定（时间偏移）", conf, conf_note, update_detail=False)
            self._auto_check(idx, update_summary=False)
            changed += 1
            changed_idxs.append(idx)

        sync_total = sum(self._sync_live_pair(i) for i in changed_idxs)
        ext_conflicts = sum(
            1 for i in changed_idxs
            if self.entries[i].get("_unsynced_external_partner"))
        self._update_checked_label()
        self._update_detail()
        if changed == 0:
            messagebox.showwarning("无法应用偏移", "所选文件没有可偏移的当前时间，或偏移后时间超出合理范围。")
            return False
        msg = f"已对 {changed} 个文件应用时间偏移（{label_s}）。"
        if skipped:
            msg += f"\n另有 {len(skipped)} 个文件无基准时间或偏移后超出合理范围，已跳过。"
        if sync_total:
            msg += f"\n已把 {sync_total} 个同名实况照片的另一半同步为同一时间。"
        if ext_conflicts:
            msg += (f"\n注意：有 {ext_conflicts} 个文件的同名实况另一半已有内部时间"
                    "（不在待修复列表），两端时间不一致可能导致相册无法合并。")
        if skipped or ext_conflicts:
            messagebox.showwarning("完成（需留意）", msg)
        else:
            self.info_var.set(msg)
        return True

    def _offset_selected_time(self):
        """对当前选中文件统一应用时间偏移（修复时区错误或相机时间设置偏差）。"""
        if self.write_active:
            return
        idxs = self._ctx_indices()
        if not idxs:
            return
        raw = self._ask_time_offset_dialog(len(idxs))
        if not raw:
            return
        delta = parse_time_offset_input(raw)
        if delta is None:
            messagebox.showerror(
                "格式错误",
                "无法识别的时间偏移格式，请使用如 +8h、-8h、+1d、-1d 2h、+30m 或 -05:30")
            return
        self._apply_time_offset(idxs, delta, expr_label=raw)

    def _refresh_row(self, idx, t, source, conf, conf_note, update_detail=True):
        """刷新单行的时间/来源/置信度/三时间对照/备注显示"""
        iid = str(idx)
        e = self.entries[idx]
        conf_s = f"{conf} · {conf_note}" if conf else ""
        if e.get("ext_mismatch"):
            tag = "mismatch"
        else:
            tag = {"高": "high", "中": "mid", "低": "low"}.get(conf, "")
        nametime_s, create_s, modify_s, source_s = _time_cells(e)
        try:
            self.tree.set(iid, "chosen", t.strftime("%Y-%m-%d %H:%M:%S"))
            self.tree.set(iid, "source", source_s)
            self.tree.set(iid, "confidence", conf_s)
            self.tree.set(iid, "nametime", nametime_s)
            self.tree.set(iid, "create", create_s)
            self.tree.set(iid, "modify", modify_s)
            self.tree.set(iid, "note", note_short(e, idx in self.checked))
            self.tree.item(iid, tags=(tag,) if tag else ())
        except tk.TclError:
            pass
        # 若当前详情区正显示这一行，同步刷新
        if update_detail:
            try:
                if str(idx) in self.tree.selection():
                    self._update_detail()
            except tk.TclError:
                pass

    def _auto_check(self, idx, update_summary=True):
        """手动改过时间的行自动勾上（省得用户再点一次），已写入/伪扩展名的除外"""
        if self.write_active:
            return
        if not self._is_checkable(idx):
            return
        self.checked.add(idx)
        try:
            self.tree.set(str(idx), "sel", "☑")
        except tk.TclError:
            pass
        self._sync_note(idx, update_detail=update_summary)
        if update_summary:
            self._update_checked_label()

    # ------------------------------------------------------------------
    # 实况照片联动 / 修正扩展名
    # ------------------------------------------------------------------
    @staticmethod
    def _pair_index_key(path, name):
        return (os.path.normcase(os.path.normpath(os.path.dirname(path))),
                _canonical_live_stem(os.path.splitext(name)[0]))

    def _rebuild_pair_index(self):
        """按「目录 + 归一化主文件名」和「目录 + ContentIdentifier」重建实况查找索引。"""
        idx_map = {}
        cid_map = {}
        for i, e in enumerate(self.entries):
            p = e.get("path")
            n = e.get("name") or (os.path.basename(p) if p else "")
            if not p or not n:
                continue
            d_norm = os.path.normcase(os.path.normpath(os.path.dirname(p)))
            idx_map.setdefault(self._pair_index_key(p, n), []).append(i)
            cid = (e.get("content_id") or "").strip().lower()
            if cid:
                cid_map.setdefault((d_norm, cid), []).append(i)
        self._pair_index = idx_map
        self._cid_pair_index = cid_map

    def _check_external_partner_conflict(self, idx):
        """检查条目当前时间是否与不在待修复列表里的实况另一半冲突。"""
        try:
            e = self.entries[idx]
        except (IndexError, KeyError):
            return False
        ext_p = e.get("_external_live_partner")
        chosen = e.get("chosen")
        if not ext_p or chosen is None:
            e["_unsynced_external_partner"] = None
            return False
        _, p_dt = ext_p
        if chosen.replace(microsecond=0) != p_dt.replace(microsecond=0):
            e["_unsynced_external_partner"] = ext_p
            return True
        e["_unsynced_external_partner"] = None
        return False

    def _live_counterparts(self, idx):
        """返回实况照片的另一类型条目索引（优先同目录 ContentIdentifier，其次归一化主名）。"""
        try:
            e = self.entries[idx]
        except (IndexError, KeyError):
            return []
        e_cid = (e.get("content_id") or "").strip().lower()
        if e.get("kind") == "video" and not _is_live_video(
                _effective_ext(e), e.get("size"), e_cid):
            return []
        if not self._pair_index and self.entries:
            self._rebuild_pair_index()

        d_norm = os.path.normcase(os.path.normpath(os.path.dirname(e["path"])))
        key = self._pair_index_key(e["path"], e["name"])
        cand_indices = []
        seen_idx = set()
        if e_cid:
            for j in self._cid_pair_index.get((d_norm, e_cid), ()):
                if j not in seen_idx:
                    seen_idx.add(j)
                    cand_indices.append(j)
        for j in self._pair_index.get(key, ()):
            if j not in seen_idx:
                seen_idx.add(j)
                cand_indices.append(j)

        out = []
        for j in cand_indices:
            if j == idx or not (0 <= j < len(self.entries)):
                continue
            other = self.entries[j]
            if other.get("kind") == e.get("kind"):
                continue
            other_cid = (other.get("content_id") or "").strip().lower()
            if e_cid and other_cid and e_cid != other_cid:
                continue
            if not (e_cid and other_cid and e_cid == other_cid):
                if self._pair_index_key(other["path"], other["name"]) != key:
                    continue
            if other.get("kind") == "video" and not _is_live_video(
                    _effective_ext(other), other.get("size"), other_cid):
                continue
            out.append(j)
        return out

    def _sync_live_pair(self, idx):
        """手动改了某行时间后，把同名的实况照片另一半也改成同一时间，避免相册裂开"""
        try:
            e = self.entries[idx]
            t = e.get("chosen")
        except (IndexError, KeyError):
            return 0
        if t is None:
            return 0
        placeholder = bool(e.get("_time_placeholder"))
        synced = 0
        for j in self._live_counterparts(idx):
            other = self.entries[j]
            other_chosen = other.get("chosen")
            if (other_chosen is not None
                    and other_chosen.replace(microsecond=0) == t.replace(microsecond=0)
                    and bool(other.get("_time_placeholder")) == placeholder):
                continue
            label = ("实况照片配对（跟随同名图片）" if other.get("kind") == "video"
                     else "实况照片配对（跟随同名视频）")
            partner = "图片" if other.get("kind") == "video" else "视频"
            other["chosen"] = t
            other["_source"] = label
            other["_note"] = f"与同名{partner}时间对齐（手动联动）"
            other["_pair"] = True
            other["_pair_auto_safe"] = (not placeholder
                                        and _source_rank(e) >= 6)
            other["_written"] = False
            other["_dji_export_mismatch"] = False
            other["_folder_date_auto"] = False
            other["_folder_date_manual"] = False
            other["_date_from_name"] = False
            other["_time_placeholder"] = placeholder
            other["_dropped_detail"] = []
            other["_picked_detail"] = (f"因同名实况照片{partner}被手动改为 "
                                       f"{t:%Y-%m-%d %H:%M:%S}，自动同步")
            ctx = extract_dir_context(other["path"], self.scan_root)
            conf, conf_note = calc_confidence(
                t, ctx, source=label, has_hms=not placeholder)
            other["confidence"] = conf
            other["confidence_note"] = conf_note
            self._check_external_partner_conflict(j)
            self._refresh_row(j, t, label, conf, conf_note, update_detail=False)
            self._auto_check(j, update_summary=False)
            synced += 1
        return synced

    def _fix_extensions(self):
        """把伪扩展名文件重命名为真实格式（如 .jpg 实为 .png）"""
        if self.write_active:
            return
        idxs = self._ctx_indices()
        if not idxs:
            return
        targets = []
        for idx in idxs:
            e = self.entries[idx]
            real = e.get("real_ext")
            if e.get("ext_mismatch") and real and real not in ("", "."):
                targets.append(idx)

        if not targets:
            messagebox.showinfo("无需修正", "所选文件的扩展名与实际格式一致。")
            return

        lines = []
        for i in targets[:20]:
            e = self.entries[i]
            lines.append(f"{e['name']}  →  {os.path.splitext(e['name'])[0]}{e['real_ext']}")
        preview = "\n".join(lines)
        if len(targets) > 20:
            preview += f"\n… 其余 {len(targets) - 20} 个"
        unsupported_after = sum(
            1 for i in targets
            if self.entries[i].get("real_ext") not in IMAGE_EXTS
            and self.entries[i].get("real_ext") not in VIDEO_EXTS)
        unsupported_note = (
            f"\n其中 {unsupported_after} 个真实格式暂不支持写入，改名后不会自动勾选。\n"
            if unsupported_after else "")
        if not messagebox.askyesno(
                "确认改名",
                f"将把 {len(targets)} 个文件改为真实扩展名：\n\n{preview}\n\n"
                + unsupported_note +
                "改名只改后缀、不改内容。目标文件已存在时会跳过并在结束后统一报告，"
                "不会自动加 _1，避免破坏同事实况照片的配对。\n\n确定吗？"):
            return

        ok = fail = 0
        auto_checked = 0
        failures = []
        conflicts = []
        for idx in targets:
            e = self.entries[idx]
            old = e["path"]
            stem = os.path.splitext(old)[0]
            real = e["real_ext"]
            if not real.startswith("."):
                real = "." + real
            new = stem + real
            if os.path.exists(new):
                conflicts.append(
                    f"{e['name']} → {os.path.basename(new)} 已存在")
                continue
            try:
                os.rename(old, new)
            except OSError as ex:
                failures.append(f"{e['name']}: {ex}")
                fail += 1
                continue
            e["path"] = new
            e["name"] = os.path.basename(new)
            e["ext"] = real
            e["kind"] = _kind_for_ext(real)
            e["ext_mismatch"] = False
            e["real_ext"] = real
            e["write_supported"] = real in IMAGE_EXTS or real in VIDEO_EXTS
            e["name_time_kind"] = name_time_semantics(e["name"])
            if e.get("chosen") is None:
                e["_note"] = "无可用的合理时间"
            else:
                notes = [
                    s for s in (e.get("_note") or "").split("；")
                    if s and "扩展名(" not in s and "暂不支持写入" not in s
                ]
                if not e["write_supported"]:
                    notes.append(f"真实格式 {real} 暂不支持写入")
                e["_note"] = "；".join(notes)
            _refresh_entry_fs_meta(e)
            try:
                self.tree.set(str(idx), "name", e["name"])
                self.tree.set(str(idx), "kind",
                              "视频" if e["kind"] == "video" else "图片")
                self.tree.set(str(idx), "size", format_size(e.get("size", 0)))
                self.tree.set(str(idx), "modify", _time_cells(e)[2])
                if not e["write_supported"]:
                    tag = "mismatch"
                else:
                    conf = e.get("confidence") or ""
                    tag = {"高": "high", "中": "mid", "低": "low"}.get(conf, "")
                self.tree.item(str(idx), tags=(tag,) if tag else ())
            except tk.TclError:
                pass
            self._sync_note(idx, update_detail=False)
            if (self._is_checkable(idx) and is_safe_auto_source(e)
                    and not has_year_conflict(e)):
                self._auto_check(idx, update_summary=False)
                auto_checked += 1
            ok += 1

        if ok:
            self._thumb_cache.clear()
            self._rebuild_pair_index()
            self._update_checked_label()
            self._update_detail()

        unsupported = sum(
            1 for idx in targets
            if 0 <= idx < len(self.entries)
            and not self.entries[idx].get("write_supported", True))
        msg = f"成功 {ok} 个，失败 {fail} 个，目标已存在跳过 {len(conflicts)} 个。"
        if unsupported:
            msg += f"\n其中 {unsupported} 个真实格式暂不支持写入，未自动勾选。"
        not_auto = max(0, ok - auto_checked)
        if not_auto:
            msg += (f"\n另有 {not_auto} 个不是默认安全来源（如纯文件系统时间、"
                    "年份冲突），未自动勾选，请核对后手动勾选。")
        if auto_checked:
            msg += f"\n{auto_checked} 个可用文件已自动勾选，可直接批量写入。"

        problems = []
        if failures:
            problems.append("改名失败：\n" + "\n".join(failures[:10]))
            if len(failures) > 10:
                problems[-1] += f"\n……其余 {len(failures) - 10} 个略"
        if conflicts:
            problems.append("目标已存在，未改名：\n" + "\n".join(conflicts[:10]))
            if len(conflicts) > 10:
                problems[-1] += f"\n……其余 {len(conflicts) - 10} 个略"
        if problems:
            messagebox.showwarning("改名完成（有跳过）", msg + "\n\n" + "\n\n".join(problems))
        else:
            messagebox.showinfo("改名完成", msg)

    # ------------------------------------------------------------------
    # 排序
    # ------------------------------------------------------------------
    def _sort_by(self, col):
        """点击表头排序（在 Treeview 视图层排序，不影响 entries 与 iid 的绑定）"""
        if self.loading:
            # 分批插入期间排序，后续插入的行会追加到末尾，界面会显示“已排序”
            # 但实际不是；等全部行加载完再允许排序。
            return
        asc = True
        if self._sort_col == col:
            asc = not self._sort_asc
        self._sort_col = col
        self._sort_asc = asc
        self._apply_current_sort()

    def _apply_current_sort(self):
        """按 self._sort_col / self._sort_asc 重排当前 Treeview 中的行。"""
        col = self._sort_col
        if not col:
            return
        asc = self._sort_asc

        # 置信度语义权重：高 > 中 > 低 > 空（按汉字排会得到错误的顺序）
        conf_weight = {"高": 3, "中": 2, "低": 1, "": 0}

        def key_of(iid):
            if col == "sel":
                try:
                    idx = int(iid)
                    e = self.entries[idx]
                except (ValueError, IndexError, TypeError):
                    return 4
                if idx in self.checked:
                    return 0
                if self._is_checkable(idx):
                    return 1
                if e.get("_written"):
                    return 3
                return 2
            if col == "size":
                try:
                    return int(self.entries[int(iid)].get("size", 0))
                except (ValueError, IndexError, TypeError):
                    return 0
            if col == "confidence":
                try:
                    c = self.entries[int(iid)].get("confidence") or ""
                except (ValueError, IndexError, TypeError):
                    c = ""
                return conf_weight.get(c, 0)
            if col in ("create", "modify", "chosen", "nametime"):
                # 时间列：空值返回 None，排序时统一沉底；去掉 ★ 前缀再比较
                if col == "chosen":
                    try:
                        if self.entries[int(iid)].get("chosen") is None:
                            return None
                    except (ValueError, IndexError, TypeError):
                        return None
                v = self.tree.set(iid, col)
                if v.startswith("★ "):
                    v = v[2:]
                return v or None
            if col == "source":
                v = self.tree.set(iid, col)
                return v[2:] if v.startswith("★ ") else v
            return str(self.tree.set(iid, col))

        items = [(key_of(iid), iid) for iid in self.tree.get_children()]
        if col in ("create", "modify", "chosen", "nametime"):
            # 空值不参与 reverse 排序，永远放在最后
            nonempty = [(k, iid) for k, iid in items if k is not None]
            empty = [iid for k, iid in items if k is None]
            nonempty.sort(key=lambda x: x[0], reverse=not asc)
            ordered = [iid for _, iid in nonempty] + empty
        else:
            items.sort(key=lambda x: x[0], reverse=not asc)
            ordered = [iid for _, iid in items]

        # 按新顺序重排（move 不改 iid，只改显示顺序，因此勾选/写入映射不受影响）
        for pos, iid in enumerate(ordered):
            self.tree.move(iid, "", pos)

        # 更新表头箭头
        for c, txt in COLUMN_HEADERS.items():
            if c == col:
                self.tree.heading(c, text=f"{txt} {'▲' if asc else '▼'}")
            else:
                self.tree.heading(c, text=txt)

    def _scan_error(self, e):
        self.scan_active = False
        self.loading = False
        self.scan_cancelled = False
        self._refresh_exiftool_ui_state()
        self.export_btn.config(state="disabled")
        self.progress_var.set("出错")
        messagebox.showerror("扫描出错", str(e) + "\n" + traceback.format_exc())

    def _clear_tree(self):
        for i in self.tree.get_children():
            self.tree.delete(i)

    def _start_write(self):
        if self.write_active or self.scan_active:
            return
        # 以「勾选状态」为准（勾选即写入），而不是列表选中行
        chosen_entries = []
        skipped_invalid = 0
        for idx in sorted(self.checked):
            if not (0 <= idx < len(self.entries)):
                continue
            if not self._is_checkable(idx):
                skipped_invalid += 1
                continue
            entry = self.entries[idx]
            # 使用浅拷贝形成后台快照，写入期间 UI 改动不会改变本批目标时间。
            chosen_entries.append(dict(entry))

        if not chosen_entries:
            messagebox.showinfo("提示", "没有勾选任何文件。\n\n请先在「选择」列勾选要写入的文件。")
            return
        if skipped_invalid:
            messagebox.showwarning(
                "已跳过不可写项目",
                f"有 {skipped_invalid} 个勾选项已写入、扩展名异常或格式不支持，已自动跳过。")

        # 统计视频数量和总体积，给出时间预估
        vid = [e for e in chosen_entries if e.get("kind") == "video"]
        total_bytes = sum(int(e.get("size") or 0) for e in chosen_entries)
        est_note = ""
        if vid:
            est_note = (f"\n其中视频 {len(vid)} 个（视频需整体重写，大文件较慢，将单独分批处理）。")
        if total_bytes > 0:
            est_note += f"\n总大小约 {format_size(total_bytes)}。"

        # 二次确认，明确风险与写入方式
        sync_mtime = bool(self.sync_mtime_var.get())
        if self.scan_cancelled:
            if not messagebox.askyesno(
                    "扫描未完成",
                    "上次扫描被取消，列表只包含部分文件，实况照片配对也可能不完整。\n\n"
                    "仍要继续写入吗？建议先重新扫描。"):
                return
        mtime_note = (
            "③ 同时把文件“修改时间”同步为拍摄时间。\n"
            "   复制到 Windows 时通常能保留修改时间，但“创建时间”仍是复制当天。\n"
            if sync_mtime else
            "③ 仅写元数据，保留文件“修改时间”。\n"
            "   若 Windows 按“修改日期”排序，仍可能显示原下载时间。\n")
        fs_inferred = sum(
            e.get("_source") in ("文件创建时间", "文件修改时间")
            for e in chosen_entries)
        raw_count = sum(
            1 for e in chosen_entries
            if (e.get("real_ext") or e.get("ext") or "").lower() in RAW_EXTS)
        inference_note = ""
        if fs_inferred:
            inference_note = (
                f"\n注意：其中有 {fs_inferred} 个使用文件系统时间推断，"
                "通常不如截图时间、文件名时间或原始元数据可靠。\n")
        if raw_count:
            inference_note += (
                f"\n注意：其中有 {raw_count} 个 RAW 格式，"
                "RAW 的 MakerNotes/预览/校验和更敏感，建议先备份再处理。\n")
        if not messagebox.askyesno(
                "确认写入",
                f"将把拍摄时间写入已勾选的 {len(chosen_entries)} 个文件的元数据。{est_note}\n\n"
                "写入方式：\n"
                "① 图片：写 EXIF 拍摄时间\n"
                f"② 视频：写 QuickTime/Keys/XMP 时间（按 {LOCAL_TZ_STR} 与 UTC 转换）\n"
                + mtime_note +
                "④ 不保留原始文件备份；ExifTool 用临时文件替换原文件。\n"
                + inference_note +
                "\n写入完成后会按元数据组校验，未通过的项目会列出。\n"
                "此操作不改动画面像素。\n\n"
                "确定继续吗？"):
            return

        self.cancel_flag = threading.Event()
        self.write_active = True
        self._thumb_cache.clear()
        self.last_write_result = None
        self.write_btn.config(state="disabled")
        self.scan_btn.config(state="disabled")
        self.progress.config(value=0, maximum=max(len(chosen_entries), 1))
        self.progress_var.set("检查文件中...")

        def work():
            try:
                ready_entries = []
                changed_skips = []
                check_total = len(chosen_entries)
                self._check_progress(0, check_total)
                for idx_c, entry in enumerate(chosen_entries, 1):
                    if self.cancel_flag.is_set():
                        self._post_ui(self._write_done, {
                            "ok": 0, "fails": [], "ok_paths": set(),
                            "cancelled": check_total - idx_c + 1,
                            "utime_fails": [],
                            "changed_skips": changed_skips,
                        })
                        return
                    if _file_changed_since_scan(entry):
                        changed_skips.append(
                            entry.get("path") or entry.get("name"))
                    else:
                        ready_entries.append(entry)
                    if idx_c % 20 == 0 or idx_c == check_total:
                        self._check_progress(idx_c, check_total)

                if not ready_entries:
                    self._post_ui(self._write_done, {
                        "ok": 0, "fails": [], "ok_paths": set(),
                        "cancelled": 0, "utime_fails": [],
                        "changed_skips": changed_skips,
                    })
                    return

                def _prep_write():
                    self.progress.config(
                        maximum=max(len(ready_entries), 1), value=0)
                    self.progress_var.set("写入中...")
                self._post_ui(_prep_write)

                result = write_times(
                    ready_entries,
                    progress_cb=self._write_progress,
                    cancel_flag=self.cancel_flag,
                    verify_cb=self._verify_start,
                    verify_progress_cb=self._verify_progress,
                    sync_progress_cb=self._sync_progress,
                    sync_mtime=sync_mtime)
                result["changed_skips"] = changed_skips
                self._post_ui(self._write_done, result)
            except Exception as e:
                self._post_ui(self._write_error, e)

        self.worker = threading.Thread(target=work, daemon=True)
        self.worker.start()

    def _check_progress(self, cur, total):
        def cb():
            self.progress.config(maximum=max(total, 1), value=cur)
            self.progress_var.set(f"检查文件 {cur}/{total}")
        self._post_ui(cb)

    def _verify_start(self, total):
        """写入阶段结束、进入读回校验时更新状态（避免进度 100% 后静默卡顿）"""
        def cb():
            self.progress.config(maximum=max(total, 1), value=0)
            self.progress_var.set(f"正在校验 0/{total}")
        self._post_ui(cb)

    def _verify_progress(self, cur, total):
        def cb():
            self.progress.config(maximum=max(total, 1), value=cur)
            self.progress_var.set(f"校验 {cur}/{total}")
        self._post_ui(cb)

    def _sync_progress(self, cur, total):
        def cb():
            self.progress.config(maximum=max(total, 1), value=cur)
            self.progress_var.set(f"同步修改时间 {cur}/{total}")
        self._post_ui(cb)

    def _write_progress(self, cur, total):
        def cb():
            self.progress.config(value=cur)
            self.progress_var.set(f"{cur}/{total}")
        self._post_ui(cb)

    def _write_done(self, result):
        self.write_active = False
        self.last_write_result = result
        self._refresh_exiftool_ui_state()
        self.export_btn.config(state="normal")
        self.progress_var.set("完成")

        ok = result.get("ok", 0)
        fails = result.get("fails") or []
        ok_paths = result.get("ok_paths") or set()
        cancelled_n = result.get("cancelled", 0)
        utime_fails = result.get("utime_fails") or []
        utime_cancelled = result.get("utime_cancelled", 0)
        changed_skips = result.get("changed_skips") or []
        fs_snapshots = result.get("fs_snapshots") or {}
        history_log = result.get("history_log")

        # 已成功写入的：标记「已写入」并取消勾选，防止重复写入。
        # 优先使用后台线程顺带采集的文件快照，避免在主线程对 SMB 逐个 os.stat 卡顿。
        marked = 0
        refresh_paths = set(ok_paths)
        refresh_paths.update(p for p, _ in fails)
        if refresh_paths:
            for idx, e in enumerate(self.entries):
                if e["path"] not in refresh_paths:
                    continue
                nk = os.path.normcase(os.path.normpath(e["path"]))
                snap = fs_snapshots.get(nk)
                if snap is not None:
                    e["size"], snap_modify = snap
                    if snap_modify:
                        e["fs_modify"] = snap_modify
                else:
                    _refresh_entry_fs_meta(e)
                iid = str(idx)
                if e["path"] not in ok_paths:
                    try:
                        self.tree.set(iid, "size", format_size(e.get("size", 0)))
                        self.tree.set(iid, "modify", _time_cells(e)[2])
                    except tk.TclError:
                        pass
                    continue
                e["_written"] = True
                self.checked.discard(idx)
                try:
                    self.tree.set(iid, "sel", "✔")
                    self.tree.set(iid, "source", "已写入")
                    self.tree.set(iid, "size", format_size(e.get("size", 0)))
                    self.tree.set(iid, "modify", _fmt_time_str(e.get("fs_modify", "")))
                    self.tree.set(iid, "note", note_short(e, False))
                    self.tree.item(iid, tags=("written",))
                except tk.TclError:
                    pass
                marked += 1
            self.tree.tag_configure("written", background="#d9d9d9", foreground="#777777")
            self._update_checked_label()
            # 列表显示“已写入”后，详情区也要刷新，避免仍显示旧状态/旧来源
            try:
                if self.tree.selection():
                    self._update_detail()
            except tk.TclError:
                pass

        msg = f"写入完成：成功 {ok} 个，失败 {len(fails)} 个。"
        if cancelled_n:
            msg += f"\n取消生效：{cancelled_n} 个文件未处理（已处理的已按校验结果统计）。"
        if marked:
            msg += f"\n\n已把成功的 {marked} 个标记为「已写入」并取消勾选，\n再次写入不会重复处理它们。"
        if history_log:
            msg += f"\n已自动追加修改历史审计日志：\n{history_log}"
        if utime_cancelled:
            msg += f"\n\n另有 {utime_cancelled} 个已写入文件因取消未同步文件修改时间。"
        if changed_skips:
            msg += (
                f"\n\n另有 {len(changed_skips)} 个文件在扫描后大小或修改时间发生变化，"
                "为避免写入错误时间已跳过（请重新扫描）：")
            preview = "\n".join(changed_skips[:10])
            if len(changed_skips) > 10:
                preview += f"\n... 其余 {len(changed_skips) - 10} 个略"
            msg += "\n" + preview
        if utime_fails:
            msg += f"\n\n另有 {len(utime_fails)} 个文件「修改时间同步」失败（元数据已写入成功）。"
            detail = "\n".join(f"{p}\n    {err}" for p, err in utime_fails[:10])
            if len(utime_fails) > 10:
                detail += f"\n    ... 其余 {len(utime_fails) - 10} 个略"
            msg += "\n" + detail
        if fails:
            detail = "\n".join([f"{p}\n    {err}" for p, err in fails[:20]])
            if len(fails) > 20:
                detail += f"\n    ... 其余 {len(fails) - 20} 个略"
            messagebox.showwarning("部分失败", msg + "\n\n" + detail)
        elif changed_skips:
            messagebox.showwarning("部分文件已发生变化", msg)
        else:
            messagebox.showinfo("完成", msg)

    def _write_error(self, e):
        self.write_active = False
        self._refresh_exiftool_ui_state()
        self.export_btn.config(state="normal")
        self.progress_var.set("出错")
        messagebox.showerror("写入出错", str(e) + "\n" + traceback.format_exc())

    def _cancel_pending_afters(self):
        ids = [
            getattr(self, "_filter_after_id", None),
            getattr(self, "_preview_after_id", None),
            getattr(self, "_drain_after_id", None),
            *getattr(self, "_pending_after_ids", ()),
        ]
        for aid in ids:
            if aid is not None:
                try:
                    self.root.after_cancel(aid)
                except tk.TclError:
                    pass
        self._filter_after_id = None
        self._preview_after_id = None
        self._drain_after_id = None
        self._pending_after_ids = []

    def _on_root_destroy(self, event=None):
        if event is None or getattr(event, "widget", None) is self.root:
            self._cancel_pending_afters()

    def _on_close(self):
        """避免用户直接关闭窗口时中断正在运行的 ExifTool 批次。"""
        if self.write_active or self.scan_active:
            action = "写入" if self.write_active else "扫描"
            if messagebox.askyesno(
                    "任务正在进行",
                    f"{action}仍在进行。是否请求取消并等待当前批次结束？\n\n"
                    "当前批次结束后可再次关闭窗口。"):
                self._cancel()
            return
        self._cancel_pending_afters()
        self.root.destroy()


def main():
    if not TK_AVAILABLE:
        print("未安装 tkinter，无法启动界面")
        return
    if not EXIFTOOL:
        print("警告：未找到可用的 exiftool.exe")
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
