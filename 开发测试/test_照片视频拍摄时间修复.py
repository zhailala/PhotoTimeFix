# -*- coding: utf-8 -*-
"""开发回归测试，不是普通用户入口；正常使用请双击上一级的 .pyw 主程序。"""

import sys

# 双击或直接运行时不要在主目录生成 __pycache__。
sys.dont_write_bytecode = True

import datetime
import importlib.util
import json
import os
import tempfile
import time
import tkinter as tk
import unittest
from unittest import mock


PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MODULE_PATH = os.path.join(PROJECT_DIR, "照片视频拍摄时间修复.pyw")


def load_module():
    spec = importlib.util.spec_from_file_location("nas_time_fix_test", MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TimeFixTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = load_module()

    def test_common_names_and_multi_date_in_filename(self):
        utc_expected = (
            datetime.datetime(2023, 5, 1, 14, 30, 25)
            .replace(tzinfo=datetime.timezone.utc)
            .astimezone()
            .replace(tzinfo=None)
        )
        cases = {
            "Screenshot_2024-01-02-13-14-15-123_com.android.chrome.jpg":
                (datetime.datetime(2024, 1, 2, 13, 14, 15), True),
            "Screenshot_20240102_131415.png":
                (datetime.datetime(2024, 1, 2, 13, 14, 15), True),
            "微信图片_20240102131415.jpg":
                (datetime.datetime(2024, 1, 2, 13, 14, 15), True),
            "mmexport1693960461000.jpg":
                (datetime.datetime(2023, 9, 6, 8, 34, 21), True),
            "2099_01_01_IMG_20230501_143025.jpg":
                (datetime.datetime(2023, 5, 1, 14, 30, 25), True),
            "20881212000000_20230501143025.jpg":
                (datetime.datetime(2023, 5, 1, 14, 30, 25), True),
            "2099-01-01.jpg":
                (datetime.datetime(2099, 1, 1, 0, 0, 0), False),
            "20230501_143025000_iOS.heic":
                (utc_expected, True),
        }
        for name, expected in cases.items():
            with self.subTest(name=name):
                self.assertEqual(self.mod.extract_time_from_name(name), expected)

        self.assertEqual(
            self.mod.name_time_semantics("20230501_143025000_iOS.heic"),
            "OneDrive拍摄时间")

        meta = {
            "SourceFile": r"C:\test\2099-01-01.jpg",
            "File:FileTypeExtension": "jpg",
            "System:FileSize": 100,
            "System:FileCreateDate": "2024:01:02 03:04:05+08:00",
            "System:FileModifyDate": "2024:01:02 03:04:05+08:00",
        }
        entry = self.mod._classify(meta)
        self.assertTrue(any("晚于今天" in d for d in entry["_dropped_detail"]))

    def test_future_hms_not_truncated_to_valid_midnight(self):
        # 明晚某时刻 > now + 1 天，但当天 00:00:00 <= now + 1 天：不能丢掉时分秒
        future_dt = (datetime.datetime.now() + datetime.timedelta(days=1, hours=2)).replace(microsecond=0)
        name = f"{future_dt:%Y-%m-%d_%H-%M-%S}.jpg"
        parsed, has_hms = self.mod.extract_time_from_name(name)
        self.assertEqual(parsed, future_dt)
        self.assertTrue(has_hms)
        self.assertFalse(self.mod.is_reasonable_name_time(parsed))

    def test_dji_fly_live_photo_and_duplicate_suffix(self):
        for name in (
            "dji_fly_20261027_150816_0008_1793089867156_photo.JPG",
            "dji_fly_20261027_150816_0008_1793089867156_photo(1).JPG",
        ):
            info = self.mod.parse_dji_fly_photo_name(name)
            self.assertIsNotNone(info)
            self.assertEqual(info["capture"], datetime.datetime(2026, 10, 27, 15, 8, 16))
            actual, has_hms = self.mod.extract_time_from_name(name)
            self.assertEqual(actual, info["capture"])
            self.assertTrue(has_hms)

        meta = {
            "SourceFile": r"C:\test\dji_fly_20261027_150816_0008_1793089867156_photo.MOV",
            "File:FileTypeExtension": "mov",
            "System:FileSize": 100,
            "QuickTime:CreateDate": "2026:10:27 16:31:05+08:00",
            "Keys:ContentIdentifier": "BB381C7A-5D8B-4ADB-8AC5-34C4D99B00A7",
            "System:FileCreateDate": "2026:11:12 10:23:12+08:00",
            "System:FileModifyDate": "2026:11:12 10:23:13+08:00",
        }
        entry = self.mod._classify(meta)
        self.assertTrue(entry["_missing"])
        self.assertTrue(entry["_dji_export_mismatch"])
        self.assertEqual(entry["_source"], "大疆实况拍摄时间")
        self.assertEqual(entry["chosen"], datetime.datetime(2026, 10, 27, 15, 8, 16))

    def test_wechatimage_dotnet_ticks_strict_and_local(self):
        name = "WeChatImage636037687966295163.jpg"
        expected = datetime.datetime(2016, 7, 10, 17, 33, 16, 629516)
        info = self.mod.parse_wechatimage_ticks_name(name)
        self.assertIsNotNone(info)
        self.assertEqual(info["datetime"], expected)
        self.assertEqual(self.mod.extract_time_from_name(name), (expected, True))

        self.assertIsNone(self.mod.parse_wechatimage_ticks_name("RandomImage636037687966295163.jpg"))
        self.assertIsNone(self.mod.parse_wechatimage_ticks_name("WeChatImage63603768796629516.jpg"))
        self.assertIsNone(self.mod.parse_wechatimage_ticks_name("WeChatImage636037687966295163X.jpg"))

    def test_parse_exif_time_supports_date_only_and_rejects_junk(self):
        self.assertEqual(self.mod.parse_exif_time("2023:05:01"), datetime.datetime(2023, 5, 1))
        self.assertEqual(self.mod.parse_exif_time("2023-05-01"), datetime.datetime(2023, 5, 1))
        self.assertIsNone(self.mod.parse_exif_time("abc 2023-05-01 xyz"))
        self.assertIsNone(self.mod.parse_exif_time("0000:00:00"))

    def test_pre_1970_old_photos_and_video_1904_limit(self):
        dt_1965, has_hms = self.mod.extract_time_from_name("1965-05-01_scan.jpg")
        self.assertEqual(dt_1965, datetime.datetime(1965, 5, 1, 0, 0, 0))
        self.assertFalse(has_hms)
        self.assertTrue(self.mod.is_writable_target_time(dt_1965, "image"))
        self.assertTrue(self.mod.is_writable_target_time(dt_1965, "video"))

        dt_1903 = datetime.datetime(1903, 5, 1, 12, 0, 0)
        self.assertTrue(self.mod.is_writable_target_time(dt_1903, "image"))
        self.assertFalse(self.mod.is_writable_target_time(dt_1903, "video"))

        vid_meta = {
            "SourceFile": r"C:\test\1903-05-01_clip.mp4",
            "File:FileTypeExtension": "mp4",
            "System:FileSize": 100,
            "System:FileCreateDate": "2024:01:02 03:04:05+08:00",
            "System:FileModifyDate": "2024:01:02 03:04:05+08:00",
        }
        vid_entry = self.mod._classify(vid_meta)
        self.assertIsNone(vid_entry["chosen"])
        self.assertTrue(any("1904" in d for d in vid_entry["_dropped_detail"]))

        # 1965 年文件修改时间与 _file_changed_since_scan 往返校验
        with tempfile.NamedTemporaryFile(delete=False) as f:
            p = f.name
        try:
            ts_ns = self.mod._epoch_ns_for_local(dt_1965)
            self.assertIsNotNone(ts_ns)
            try:
                os.utime(p, ns=(ts_ns, ts_ns))
            except OSError:
                self.skipTest("当前文件系统不支持 1970 年以前的文件时间戳")
            snap = self.mod._stat_fs_meta_snapshot(p)
            self.assertIsNotNone(snap)
            entry = {"path": p, "size": snap[0], "fs_modify": snap[1]}
            self.assertFalse(self.mod._file_changed_since_scan(entry))
        finally:
            if os.path.exists(p):
                os.remove(p)

    def test_parse_manual_time_input(self):
        valid = {
            "2023-05-01 14:30:25": (datetime.datetime(2023, 5, 1, 14, 30, 25), True),
            "2023/5/1 14:30": (datetime.datetime(2023, 5, 1, 14, 30, 0), True),
            "2023-05-01": (datetime.datetime(2023, 5, 1, 0, 0, 0), False),
            "2023/05/01": (datetime.datetime(2023, 5, 1, 0, 0, 0), False),
            "2023.05.01": (datetime.datetime(2023, 5, 1, 0, 0, 0), False),
            "20230501": (datetime.datetime(2023, 5, 1, 0, 0, 0), False),
            "2023年5月1日": (datetime.datetime(2023, 5, 1, 0, 0, 0), False),
            "1965-05-01": (datetime.datetime(1965, 5, 1, 0, 0, 0), False),
        }
        for raw, expected in valid.items():
            with self.subTest(raw=raw):
                self.assertEqual(self.mod.parse_manual_time_input(raw), expected)

        for bad in ("", "2023-05-01 abc", "2023-02-30", "not-a-date"):
            with self.subTest(bad=bad):
                self.assertEqual(self.mod.parse_manual_time_input(bad), (None, False))

    def test_directory_context_and_multi_day_range(self):
        root = r"D:\2024备份"
        self.assertEqual(
            self.mod.extract_dir_context(root + r"\2023\05\3日游泰国\a.jpg", root),
            {"year": 2023, "month": 5, "day": None})
        self.assertEqual(
            self.mod.extract_dir_context(root + r"\2023\05\10号楼装修\a.jpg", root),
            {"year": 2023, "month": 5, "day": None})
        self.assertEqual(
            self.mod.extract_dir_context(root + r"\2023\6月龄宝宝\a.jpg", root),
            {"year": 2023, "month": None, "day": None})
        self.assertEqual(
            self.mod.extract_dir_context(root + r"\2023\05\15日 宝宝百天\a.jpg", root),
            {"year": 2023, "month": 5, "day": 15})
        self.assertEqual(
            self.mod.extract_dir_context(root + r"\2023\05\15号聚餐\a.jpg", root),
            {"year": 2023, "month": 5, "day": 15})
        self.assertEqual(
            self.mod.extract_dir_context(root + r"\家庭照片\2023年5月20日\IMG_0001.JPG", root),
            {"year": 2023, "month": 5, "day": 20})
        self.assertEqual(
            self.mod.extract_dir_context(root + r"\家庭照片\IMG_0001.JPG", root),
            {"year": None, "month": None, "day": None})

        p_root = r"D:\Photos"
        self.assertTrue(
            self.mod._folder_date_range_hint(p_root + r"\2023-05-01到05-05\DCIM\a.jpg", p_root))
        self.assertTrue(
            self.mod._folder_date_range_hint(p_root + r"\2023-05-01\泰国5日游\a.jpg", p_root))
        self.assertFalse(
            self.mod._folder_date_range_hint(p_root + r"\2023-05-01\5月3日游西湖\a.jpg", p_root))
        self.assertFalse(
            self.mod._folder_date_range_hint(p_root + r"\2023-05-01\一日游\a.jpg", p_root))
        self.assertFalse(
            self.mod._folder_date_range_hint(
                p_root + r"\2023-05-01到05-05\2023-05-03\a.jpg", p_root))

        meta = {
            "SourceFile": p_root + r"\2023-05-01到05-05\DCIM\a.jpg",
            "File:FileTypeExtension": "jpg",
            "System:FileSize": 100,
            "System:FileCreateDate": "2023:05:03 14:20:10+08:00",
            "System:FileModifyDate": "2023:05:03 14:20:10+08:00",
        }
        entry = self.mod._classify(meta, p_root)
        self.assertTrue(entry["_folder_date_range"])
        self.assertEqual(entry["chosen"], datetime.datetime(2023, 5, 3, 14, 20, 10))
        self.assertNotEqual(entry["_source"], "文件夹日期")

    def test_xmp_internal_and_missing_filetype_extension(self):
        xmp_vid = self.mod._classify({
            "SourceFile": r"C:\test\xmp_only.mp4",
            "File:FileTypeExtension": "mp4",
            "System:FileSize": 100,
            "QuickTime:CreateDate": "0000:00:00 00:00:00",
            "XMP-xmp:CreateDate": "2020:01:02 03:04:05+08:00",
            "System:FileCreateDate": "2025:01:01 00:00:00+08:00",
            "System:FileModifyDate": "2025:01:01 00:00:00+08:00",
        })
        self.assertTrue(xmp_vid["_missing"])
        self.assertEqual(xmp_vid["_source"], "视频内部时间")

        good_vid = self.mod._classify({
            "SourceFile": r"C:\test\good.mp4",
            "File:FileTypeExtension": "mp4",
            "System:FileSize": 100,
            "QuickTime:CreateDate": "2020:01:02 03:04:05+08:00",
        })
        self.assertFalse(good_vid["_missing"])

        # FileTypeExtension 缺失时 real_ext 应为 "" 而非 "."
        no_ftype_gif = self.mod._classify({
            "SourceFile": r"C:\test\anim.gif",
            "System:FileSize": 100,
            "XMP-exif:DateTimeOriginal": "2022:03:04 05:06:07+08:00",
        })
        self.assertEqual(no_ftype_gif["real_ext"], "")
        self.assertEqual(self.mod._effective_ext(no_ftype_gif), ".gif")
        self.assertFalse(no_ftype_gif["_missing"])

        avi_as_mp4 = self.mod._classify({
            "SourceFile": r"C:\test\actual.avi.mp4",
            "File:FileTypeExtension": "avi",
            "System:FileSize": 100,
            "System:FileCreateDate": "2024:01:02 03:04:05+08:00",
            "System:FileModifyDate": "2024:01:02 03:04:05+08:00",
        })
        self.assertEqual(avi_as_mp4["kind"], "video")
        self.assertTrue(avi_as_mp4["ext_mismatch"])
        self.assertFalse(avi_as_mp4["write_supported"])

    def test_folder_date_only_fallback_and_safe_auto_selection(self):
        root = r"D:\Photos"
        meta = {
            "SourceFile": root + r"\2024-05-20\IMG_20240521_120000.JPG",
            "File:FileTypeExtension": "jpg",
            "System:FileSize": 100,
            "System:FileCreateDate": "2025:01:01 00:00:00+08:00",
            "System:FileModifyDate": "2025:01:01 00:00:00+08:00",
        }
        entry = self.mod._classify(meta, root)
        # 精确文件名不被文件夹日期覆盖
        self.assertEqual(entry["_source"], "文件名时间戳")
        self.assertEqual(entry["chosen"], datetime.datetime(2024, 5, 21, 12, 0, 0))

        self.assertTrue(self.mod.is_safe_auto_source({"_source": "文件名时间戳", "name_has_hms": True}))
        self.assertFalse(self.mod.is_safe_auto_source({"_source": "文件名时间戳", "name_has_hms": False}))
        self.assertFalse(self.mod.is_safe_auto_source({"_source": "文件创建时间"}))
        self.assertFalse(self.mod.is_safe_auto_source({"_source": "文件夹日期", "_folder_date_auto": True}))
        self.assertFalse(self.mod.is_safe_auto_source({
            "_source": "文件名时间戳", "name_has_hms": True, "ext": ".dng",
        }))

    def test_live_pair_handles_none_chosen_and_caps_fs_confidence(self):
        root = r"D:\Photos"
        img_none = {
            "path": root + r"\IMG_0001.HEIC",
            "name": "IMG_0001.HEIC",
            "kind": "image",
            "ext": ".heic",
            "size": 2_000_000,
            "chosen": None,
            "_source": "",
            "_missing": True,
            "content_id": "",
        }
        vid_time = datetime.datetime(2023, 5, 1, 14, 30, 25)
        key = ("name", os.path.normcase(os.path.normpath(root)), "img_0001")
        self.mod._pair_live_photos(
            [img_none],
            known_img_times={},
            known_vid_times={key: (vid_time, ".mov", 3_000_000, "")},
            root_dir=root)
        self.assertEqual(img_none["chosen"], vid_time)
        self.assertIn("实况照片配对", img_none["_source"])
        self.assertEqual(img_none.get("_external_live_partner"), ("视频", vid_time))

        img_fs = {
            "path": root + r"\2023-05-01\IMG_0002.HEIC",
            "name": "IMG_0002.HEIC",
            "kind": "image",
            "ext": ".heic",
            "size": 2_000_000,
            "chosen": datetime.datetime(2023, 5, 1, 9, 0, 0),
            "_source": "文件修改时间",
            "_missing": True,
            "content_id": "",
        }
        vid_none = {
            "path": root + r"\2023-05-01\IMG_0002.MOV",
            "name": "IMG_0002.MOV",
            "kind": "video",
            "ext": ".mov",
            "size": 3_000_000,
            "chosen": None,
            "_source": "",
            "_missing": True,
            "content_id": "",
        }
        self.mod._pair_live_photos([img_fs, vid_none], root_dir=root)
        self.assertEqual(vid_none["chosen"], datetime.datetime(2023, 5, 1, 9, 0, 0))
        self.assertEqual(vid_none["confidence"], "低")
        self.assertFalse(vid_none["_pair_auto_safe"])

    def test_cleanup_exiftool_tmp_safety(self):
        with tempfile.TemporaryDirectory() as td:
            ok_orig = os.path.join(td, "ok.jpg")
            ok_tmp = ok_orig + "_exiftool_tmp"
            with open(ok_orig, "wb") as f:
                f.write(b"jpegdata")
            with open(ok_tmp, "wb") as f:
                f.write(b"tmpdata")

            self.mod._cleanup_exiftool_tmp([{"path": ok_orig}], stale_only=True)
            self.assertTrue(os.path.exists(ok_tmp))

            old_ts = time.time() - 120
            os.utime(ok_tmp, (old_ts, old_ts))
            self.mod._cleanup_exiftool_tmp([{"path": ok_orig}], stale_only=True)
            self.assertFalse(os.path.exists(ok_tmp))

            with open(ok_tmp, "wb") as f:
                f.write(b"tmpdata")
            self.mod._cleanup_exiftool_tmp([{"path": ok_orig}], stale_only=False)
            self.assertFalse(os.path.exists(ok_tmp))

            missing_orig = os.path.join(td, "missing.jpg")
            missing_tmp = missing_orig + "_exiftool_tmp"
            with open(missing_tmp, "wb") as f:
                f.write(b"tmpdata")
            empty_orig = os.path.join(td, "empty.jpg")
            empty_tmp = empty_orig + "_exiftool_tmp"
            with open(empty_orig, "wb"):
                pass
            with open(empty_tmp, "wb") as f:
                f.write(b"tmpdata")

            self.mod._cleanup_exiftool_tmp(
                [{"path": missing_orig}, {"path": empty_orig}],
                stale_only=False)
            self.assertTrue(os.path.exists(missing_tmp))
            self.assertTrue(os.path.exists(empty_tmp))

    def test_scan_files_skips_macos_appledouble(self):
        with tempfile.TemporaryDirectory() as td:
            dot_img = os.path.join(td, "._IMG_0001.JPG")
            dot_mov = os.path.join(td, "._IMG_0001.MOV")
            real_img = os.path.join(td, "IMG_20230501_120000.JPG")
            for p in (dot_img, dot_mov, real_img):
                with open(p, "wb") as f:
                    f.write(b"data")

            seen_batches = []

            def fake_read_meta(paths, tags=None, timeout=600):
                seen_batches.extend(paths)
                rows = [{
                    "SourceFile": p,
                    "File:FileTypeExtension": "jpg",
                    "System:FileSize": 4,
                    "System:FileCreateDate": "2024:01:01 00:00:00+08:00",
                    "System:FileModifyDate": "2024:01:01 00:00:00+08:00",
                } for p in paths]
                return 0, json.dumps(rows), ""

            with mock.patch.object(self.mod, "_read_meta", side_effect=fake_read_meta):
                missing, total, has_time, issues, cancelled = self.mod.scan_files(td)

            self.assertFalse(cancelled)
            self.assertEqual(total, 1)
            self.assertEqual(len(missing), 1)
            self.assertEqual(issues, [])
            self.assertEqual([os.path.basename(p) for p in seen_batches],
                             ["IMG_20230501_120000.JPG"])

    def test_app_index_sort_space_key_and_fix_extensions(self):
        orig_exe = self.mod.EXIFTOOL
        orig_ver = self.mod.EXIFTOOL_VERSION
        self.mod.EXIFTOOL = "fake.exe"
        self.mod.EXIFTOOL_VERSION = "12.70"
        root = tk.Tk()
        root.withdraw()
        try:
            app = self.mod.App(root)
            ext_dt = datetime.datetime(2023, 5, 1, 10, 0, 0)
            with tempfile.TemporaryDirectory() as td:
                bad_avi = os.path.join(td, "clip.mp4")
                no_time_jpg = os.path.join(td, "notime.png")
                with open(bad_avi, "wb") as f:
                    f.write(b"avi")
                with open(no_time_jpg, "wb") as f:
                    f.write(b"jpg")

                app.entries = [
                    {
                        "path": r"D:\Photos\IMG_0001.JPG",
                        "name": "IMG_0001.JPG",
                        "kind": "image",
                        "ext": ".jpg",
                        "size": 1000,
                        "content_id": "",
                        "chosen": ext_dt,
                        "_source": "实况照片配对（跟随同名视频）",
                        "_external_live_partner": ("视频", ext_dt),
                    },
                    {
                        "path": r"D:\Photos\MOVIE_01.JPG",
                        "name": "MOVIE_01.JPG",
                        "kind": "image",
                        "ext": ".jpg",
                        "size": 1000,
                        "content_id": "",
                        "chosen": ext_dt,
                        "_source": "文件修改时间",
                    },
                    {
                        "path": r"D:\Photos\MOVIE_01.MP4",
                        "name": "MOVIE_01.MP4",
                        "kind": "video",
                        "ext": ".mp4",
                        "size": 300 * 1024 * 1024,
                        "content_id": "",
                        "chosen": ext_dt,
                        "_source": "文件修改时间",
                    },
                    {
                        "path": bad_avi,
                        "name": "clip.mp4",
                        "kind": "video",
                        "ext": ".mp4",
                        "real_ext": ".avi",
                        "ext_mismatch": True,
                        "write_supported": True,
                        "size": 3,
                        "chosen": ext_dt,
                        "confidence": "高",
                        "_source": "文件名时间戳",
                    },
                    {
                        "path": no_time_jpg,
                        "name": "notime.png",
                        "kind": "image",
                        "ext": ".png",
                        "real_ext": ".jpg",
                        "ext_mismatch": True,
                        "write_supported": True,
                        "size": 3,
                        "chosen": None,
                        "_note": "无可用的合理时间",
                    },
                ]
                app._rebuild_pair_index()

                # 普通大 MP4 不联动同名 JPG
                self.assertEqual(app._live_counterparts(1), [])
                self.assertEqual(app._live_counterparts(2), [])

                # 外部实况同伴冲突告警
                self.assertFalse(app._check_external_partner_conflict(0))
                app.entries[0]["chosen"] = datetime.datetime(2023, 5, 2, 12, 0, 0)
                self.assertTrue(app._check_external_partner_conflict(0))
                txt = self.mod.note_text(app.entries[0], True)
                self.assertIn("不在待修复列表中", txt)

                # 插入 Treeview 测试选择列排序与空格键切换
                app.checked = {1}
                for i in range(len(app.entries)):
                    vals, tag = app._row_values(i)
                    app.tree.insert("", "end", iid=str(i), values=vals, tags=(tag,) if tag else ())
                app._sort_by("sel")
                children = app.tree.get_children()
                self.assertEqual(children[0], "1")  # 已勾选排最前

                app.tree.selection_set("0")
                app._on_space_key()
                self.assertIn(0, app.checked)
                app._on_space_key()
                self.assertNotIn(0, app.checked)

                # _fix_extensions：不支持格式保持 mismatch 标签；chosen=None 保留无可用时间提示
                app._ctx_iids = ["3", "4"]
                with mock.patch.object(self.mod.messagebox, "askyesno", return_value=True), \
                     mock.patch.object(self.mod.messagebox, "showinfo"), \
                     mock.patch.object(self.mod.messagebox, "showwarning"):
                    app._fix_extensions()
                self.assertEqual(app.entries[3]["ext"], ".avi")
                self.assertFalse(app.entries[3]["write_supported"])
                self.assertEqual(app.tree.item("3", "tags"), ("mismatch",))
                self.assertEqual(app.entries[4]["_note"], "无可用的合理时间")
        finally:
            try:
                root.destroy()
            finally:
                self.mod.EXIFTOOL = orig_exe
                self.mod.EXIFTOOL_VERSION = orig_ver

    def test_custom_exiftool_select_and_persist(self):
        orig_cfg = self.mod.CONFIG_PATH
        orig_exe = self.mod.EXIFTOOL
        orig_ver = self.mod.EXIFTOOL_VERSION
        orig_src = self.mod.EXIFTOOL_SOURCE
        orig_bad = self.mod._INVALID_SAVED_EXIFTOOL

        with tempfile.TemporaryDirectory() as td:
            self.mod.CONFIG_PATH = os.path.join(td, "settings.json")
            gui_exe = os.path.join(td, "ExifToolGui_X64.exe")
            k_exe = os.path.join(td, "exiftool(-k).exe")
            real_exe = os.path.join(td, "custom_bin", "exiftool.exe")
            os.makedirs(os.path.dirname(real_exe), exist_ok=True)
            for p in (gui_exe, k_exe, real_exe):
                with open(p, "wb") as f:
                    f.write(b"MZ")

            # 1) 拦截 ExifToolGUI 与 (-k)
            ok_g, _, _, err_g = self.mod.probe_exiftool(gui_exe)
            self.assertFalse(ok_g)
            self.assertIn("ExifToolGUI", err_g)
            ok_k, _, _, err_k = self.mod.probe_exiftool(k_exe)
            self.assertFalse(ok_k)
            self.assertIn("(-k)", err_k)

            fake_proc = mock.Mock(returncode=0, stdout=b"13.10\r\n", stderr=b"")
            try:
                with mock.patch.object(
                        self.mod.subprocess, "run", return_value=fake_proc):
                    # 2) 手动设置并持久化，find_exiftool 优先读取手动路径
                    ok, norm_p, ver, _ = self.mod.probe_exiftool(real_exe)
                    self.assertTrue(ok)
                    self.assertEqual(ver, "13.10")
                    saved_to = self.mod.set_custom_exiftool(norm_p, ver)
                    self.assertEqual(saved_to, self.mod.CONFIG_PATH)
                    self.assertEqual(
                        self.mod.load_settings().get("exiftool_path"),
                        os.path.normpath(real_exe))

                    self.mod.EXIFTOOL = None
                    self.mod.EXIFTOOL_VERSION = ""
                    self.mod.EXIFTOOL_SOURCE = ""
                    found = self.mod.find_exiftool()
                    self.assertEqual(found, os.path.normpath(real_exe))
                    self.assertEqual(self.mod.EXIFTOOL_SOURCE, "手动指定")

                    # 3) 已保存路径被删后不崩溃并记录失效路径
                    os.remove(real_exe)
                    self.mod.find_exiftool()
                    self.assertEqual(
                        self.mod._INVALID_SAVED_EXIFTOOL,
                        os.path.normpath(real_exe))

                    # 4) GUI 选 exiftool(-k).exe 自动重命名并免重启启用扫描
                    self.mod.EXIFTOOL = None
                    self.mod.EXIFTOOL_VERSION = ""
                    self.mod.EXIFTOOL_SOURCE = ""
                    self.mod._INVALID_SAVED_EXIFTOOL = ""
                    self.mod.save_settings({})

                    root = tk.Tk()
                    root.withdraw()
                    try:
                        app = self.mod.App(root)
                        self.assertEqual(str(app.scan_btn.cget("state")), "disabled")
                        with mock.patch.object(
                                self.mod.filedialog, "askopenfilename", return_value=k_exe), \
                             mock.patch.object(
                                self.mod.messagebox, "askyesno", return_value=True), \
                             mock.patch.object(
                                self.mod.messagebox, "showinfo"), \
                             mock.patch.object(
                                self.mod.messagebox, "showwarning"):
                            self.assertTrue(app._choose_exiftool())
                        renamed = os.path.join(td, "exiftool.exe")
                        self.assertTrue(os.path.isfile(renamed))
                        self.assertEqual(self.mod.EXIFTOOL, os.path.normpath(renamed))
                        self.assertEqual(self.mod.EXIFTOOL_SOURCE, "手动指定")
                        self.assertEqual(str(app.scan_btn.cget("state")), "normal")
                        self.assertIn("13.10", root.title())
                        self.assertIn("手动指定", root.title())

                        with mock.patch.object(self.mod.messagebox, "showinfo"), \
                             mock.patch.object(self.mod.messagebox, "showwarning"):
                            app._reset_exiftool_auto()
                        self.assertIsNone(self.mod.load_settings().get("exiftool_path"))
                        self.assertNotEqual(self.mod.EXIFTOOL_SOURCE, "手动指定")
                    finally:
                        root.destroy()
            finally:
                self.mod.CONFIG_PATH = orig_cfg
                self.mod.EXIFTOOL = orig_exe
                self.mod.EXIFTOOL_VERSION = orig_ver
                self.mod.EXIFTOOL_SOURCE = orig_src
                self.mod._INVALID_SAVED_EXIFTOOL = orig_bad

    def test_written_checkmark_preserved_on_uncheck_and_refilter(self):
        root = tk.Tk()
        root.withdraw()
        try:
            app = self.mod.App(root)
            dt = datetime.datetime(2023, 5, 1, 10, 0, 0)
            app.entries = [
                {
                    "path": r"D:\Photos\done.jpg",
                    "name": "done.jpg",
                    "kind": "image",
                    "ext": ".jpg",
                    "size": 100,
                    "chosen": dt,
                    "_source": "文件名时间戳",
                    "name_has_hms": True,
                    "_written": True,
                },
                {
                    "path": r"D:\Photos\todo.jpg",
                    "name": "todo.jpg",
                    "kind": "image",
                    "ext": ".jpg",
                    "size": 100,
                    "chosen": dt,
                    "_source": "文件名时间戳",
                    "name_has_hms": True,
                    "_written": False,
                },
            ]
            app.checked = {1}
            app._filtered_indices = [0, 1]
            for i in (0, 1):
                vals, tag = app._row_values(i)
                app.tree.insert("", "end", iid=str(i), values=vals, tags=(tag,) if tag else ())

            self.assertEqual(app.tree.set("0", "sel"), "✔")
            self.assertEqual(app.tree.set("0", "source"), "已写入")
            self.assertEqual(app.tree.item("0", "tags"), ("written",))

            app.tree.selection_set("0", "1")
            app._on_space_key()
            self.assertEqual(app.tree.set("0", "sel"), "✔")
            self.assertEqual(app.tree.set("1", "sel"), "☐")

            app._ctx_iids = ["0", "1"]
            app._check_selected(False)
            self.assertEqual(app.tree.set("0", "sel"), "✔")
            self.assertFalse(app._set_check("0", True))
            self.assertFalse(app._set_check("0", False))
            self.assertEqual(app.tree.set("0", "sel"), "✔")

            app._check_all(False)
            self.assertEqual(app.tree.set("0", "sel"), "✔")
            app._check_invert()
            self.assertEqual(app.tree.set("0", "sel"), "✔")
        finally:
            root.destroy()

    def test_two_pass_live_photo_pairing_cid_and_edited_stem(self):
        root_dir = r"D:\Photos\2023-05-01"
        t_img = datetime.datetime(2023, 5, 1, 14, 0, 0)
        # 1) 同目录不同文件名，依靠相同 ContentIdentifier 配对（第一遍）
        cid_img = {
            "path": root_dir + r"\ABCD1234.HEIC",
            "name": "ABCD1234.HEIC",
            "kind": "image",
            "ext": ".heic",
            "size": 2_000_000,
            "chosen": t_img,
            "_source": "图片内部时间",
            "_missing": True,
            "content_id": "CID-LIVE-001",
        }
        cid_mov = {
            "path": root_dir + r"\WXYZ9999.MOV",
            "name": "WXYZ9999.MOV",
            "kind": "video",
            "ext": ".mov",
            "size": 3_000_000,
            "chosen": None,
            "_source": "",
            "_missing": True,
            "content_id": "cid-live-001",
        }
        # 2) 无 CID 时，iOS 编辑图 IMG_E4001.HEIC 与 IMG_4001.MOV 配对（第二遍）
        edit_img = {
            "path": root_dir + r"\IMG_E4001.HEIC",
            "name": "IMG_E4001.HEIC",
            "kind": "image",
            "ext": ".heic",
            "size": 2_000_000,
            "chosen": t_img,
            "_source": "图片内部时间",
            "_missing": True,
            "content_id": "",
        }
        orig_mov = {
            "path": root_dir + r"\IMG_4001.MOV",
            "name": "IMG_4001.MOV",
            "kind": "video",
            "ext": ".mov",
            "size": 3_000_000,
            "chosen": None,
            "_source": "",
            "_missing": True,
            "content_id": "",
        }
        # 3) 主名一致但 CID 明确不同，禁止配对
        diff_img = {
            "path": root_dir + r"\IMG_E4002.HEIC",
            "name": "IMG_E4002.HEIC",
            "kind": "image",
            "ext": ".heic",
            "size": 2_000_000,
            "chosen": t_img,
            "_source": "图片内部时间",
            "_missing": True,
            "content_id": "CID-A",
        }
        diff_mov = {
            "path": root_dir + r"\IMG_4002.MOV",
            "name": "IMG_4002.MOV",
            "kind": "video",
            "ext": ".mov",
            "size": 3_000_000,
            "chosen": None,
            "_source": "",
            "_missing": True,
            "content_id": "CID-B",
        }

        all_entries = [cid_img, cid_mov, edit_img, orig_mov, diff_img, diff_mov]
        self.mod._pair_live_photos(all_entries, root_dir=root_dir)
        self.assertEqual(cid_mov["chosen"], t_img)
        self.assertEqual(orig_mov["chosen"], t_img)
        self.assertIsNone(diff_mov["chosen"])

        win = tk.Tk()
        win.withdraw()
        try:
            app = self.mod.App(win)
            app.entries = all_entries
            app._rebuild_pair_index()
            self.assertEqual(app._live_counterparts(0), [1])
            self.assertEqual(app._live_counterparts(2), [3])
            self.assertEqual(app._live_counterparts(4), [])
        finally:
            win.destroy()

    def test_exiftool_ui_guards_and_active_config_path(self):
        orig_exe = self.mod.EXIFTOOL
        orig_cfg = self.mod.CONFIG_PATH
        orig_fb = self.mod.FALLBACK_CONFIG_PATH
        orig_act = self.mod._ACTIVE_CONFIG_PATH
        with tempfile.TemporaryDirectory() as td:
            win = tk.Tk()
            win.withdraw()
            try:
                self.mod.EXIFTOOL = None
                app = self.mod.App(win)
                app.loading = True
                with mock.patch.object(self.mod.messagebox, "showinfo") as info_m:
                    self.assertFalse(app._choose_exiftool())
                    app._reset_exiftool_auto()
                self.assertEqual(info_m.call_count, 2)

                with mock.patch.object(self.mod.messagebox, "showerror"):
                    app._scan_error(RuntimeError("boom"))
                    self.assertEqual(str(app.scan_btn.cget("state")), "disabled")
                    app._write_error(RuntimeError("boom"))
                    self.assertEqual(str(app.scan_btn.cget("state")), "disabled")

                # 主配置路径不可写时，回退配置记录到 _ACTIVE_CONFIG_PATH
                self.mod.CONFIG_PATH = self.mod.DEFAULT_CONFIG_PATH
                fb_path = os.path.join(td, "fb_settings.json")
                self.mod.FALLBACK_CONFIG_PATH = fb_path
                blocker = os.path.join(td, "blocker_file")
                with open(blocker, "wb") as bf:
                    bf.write(b"x")
                with mock.patch.object(self.mod, "DEFAULT_CONFIG_PATH", os.path.join(blocker, "settings.json")):
                    self.mod.CONFIG_PATH = self.mod.DEFAULT_CONFIG_PATH
                    saved = self.mod.save_settings({"k": "v"})
                    self.assertEqual(saved, fb_path)
                    self.assertEqual(self.mod.get_active_config_path(), fb_path)
            finally:
                try:
                    win.destroy()
                finally:
                    self.mod.EXIFTOOL = orig_exe
                    self.mod.CONFIG_PATH = orig_cfg
                    self.mod.FALLBACK_CONFIG_PATH = orig_fb
                    self.mod._ACTIVE_CONFIG_PATH = orig_act

    def test_filter_search_and_recommended_selection(self):
        win = tk.Tk()
        win.withdraw()
        try:
            app = self.mod.App(win)
            dt = datetime.datetime(2023, 5, 1, 12, 0, 0)
            entries = [
                {
                    "path": r"D:\Photos\泰国\IMG_20230501_120000.jpg",
                    "name": "IMG_20230501_120000.jpg",
                    "dir_name": "泰国", "parent_name": "Photos",
                    "kind": "image", "ext": ".jpg", "size": 100,
                    "chosen": dt, "_source": "文件名时间戳",
                    "name_has_hms": True, "confidence": "高",
                    "confidence_note": "完全一致（2023-05-01）",
                },
                {
                    "path": r"D:\Photos\泰国\clip.mp4",
                    "name": "clip.mp4",
                    "dir_name": "泰国", "parent_name": "Photos",
                    "kind": "video", "ext": ".mp4", "size": 100,
                    "chosen": dt, "_source": "文件修改时间",
                    "confidence": "低", "confidence_note": "目录无日期信息",
                },
                {
                    "path": r"D:\Photos\日本\fake.jpg",
                    "name": "fake.jpg",
                    "dir_name": "日本", "parent_name": "Photos",
                    "kind": "image", "ext": ".jpg", "real_ext": ".png",
                    "ext_mismatch": True, "size": 100,
                    "chosen": None, "_note": "无可用的合理时间",
                },
            ]
            app._scan_done(entries, 3, 0, [])
            win.update()
            self.assertEqual(app.checked, {0})
            self.assertEqual(len(app.tree.get_children()), 3)

            # 筛选「仅视频」并全选 → 仅勾选视频 1，不影响已有逻辑
            app.filter_var.set("仅视频")
            app._apply_filter()
            win.update()
            self.assertEqual(app.tree.get_children(), ("1",))
            app._check_all(True)
            self.assertEqual(app.checked, {0, 1})

            # 清空筛选并点「只勾可靠项（推荐）」→ 回到 {0}
            app._reset_filter()
            win.update()
            self.assertEqual(len(app.tree.get_children()), 3)
            app._check_recommended()
            self.assertEqual(app.checked, {0})

            # 多词搜索
            app._suppress_filter_trace = True
            app.search_var.set("日本 fake")
            app._suppress_filter_trace = False
            app._apply_filter()
            win.update()
            self.assertEqual(app.tree.get_children(), ("2",))
        finally:
            win.destroy()

    def test_sequential_plus_1s_manual_and_folder_date(self):
        win = tk.Tk()
        win.withdraw()
        try:
            app = self.mod.App(win)
            app.scan_root = r"D:\Photos"
            app.entries = [
                {"path": r"D:\Photos\2023-05-01\IMG_10.JPG", "name": "IMG_10.JPG",
                 "kind": "image", "ext": ".jpg", "size": 100, "chosen": None, "content_id": ""},
                {"path": r"D:\Photos\2023-05-01\IMG_2.HEIC", "name": "IMG_2.HEIC",
                 "kind": "image", "ext": ".heic", "size": 100, "chosen": None, "content_id": "C2"},
                {"path": r"D:\Photos\2023-05-01\IMG_2.MOV", "name": "IMG_2.MOV",
                 "kind": "video", "ext": ".mov", "size": 100, "chosen": None, "content_id": "C2"},
                {"path": r"D:\Photos\2023-05-01\IMG_1.JPG", "name": "IMG_1.JPG",
                 "kind": "image", "ext": ".jpg", "size": 100, "chosen": None, "content_id": ""},
            ]
            app._rebuild_pair_index()
            for i in range(4):
                vals, tag = app._row_values(i)
                app.tree.insert("", "end", iid=str(i), values=vals, tags=(tag,) if tag else ())

            app._apply_manual_time([0, 1, 2, 3], "2023-05-01 10:00:00", sequential_inc=True)
            self.assertEqual(app.entries[3]["chosen"], datetime.datetime(2023, 5, 1, 10, 0, 0))
            self.assertEqual(app.entries[1]["chosen"], datetime.datetime(2023, 5, 1, 10, 0, 1))
            self.assertEqual(app.entries[2]["chosen"], datetime.datetime(2023, 5, 1, 10, 0, 1))
            self.assertEqual(app.entries[0]["chosen"], datetime.datetime(2023, 5, 1, 10, 0, 2))

            app._ctx_iids = ["3", "1", "0"]
            app._pick_dir_date(sequential_inc=True)
            self.assertEqual(app.entries[3]["chosen"], datetime.datetime(2023, 5, 1, 0, 0, 0))
            self.assertEqual(app.entries[1]["chosen"], datetime.datetime(2023, 5, 1, 0, 0, 1))
            self.assertEqual(app.entries[2]["chosen"], datetime.datetime(2023, 5, 1, 0, 0, 1))
            self.assertEqual(app.entries[0]["chosen"], datetime.datetime(2023, 5, 1, 0, 0, 2))
        finally:
            win.destroy()

    def test_recent_dirs_and_sync_mtime_persistence(self):
        orig_cfg = self.mod.CONFIG_PATH
        with tempfile.TemporaryDirectory() as td:
            self.mod.CONFIG_PATH = os.path.join(td, "settings.json")
            try:
                self.mod.save_settings({"exiftool_path": r"D:\Keep\exiftool.exe"})
                for idx in range(12):
                    self.mod.record_recent_dir(os.path.join(td, f"dir_{idx}"))
                self.mod.record_recent_dir(os.path.join(td, "DIR_5"))  # 大小写去重并提到最前
                self.mod.save_sync_mtime_setting(True)

                saved = self.mod.load_settings()
                self.assertEqual(saved.get("exiftool_path"), r"D:\Keep\exiftool.exe")
                self.assertTrue(saved.get("sync_mtime"))
                recent = self.mod.get_recent_dirs()
                self.assertEqual(len(recent), 10)
                self.assertTrue(recent[0].lower().endswith("dir_5"))

                win = tk.Tk()
                win.withdraw()
                try:
                    app = self.mod.App(win)
                    self.assertTrue(app.sync_mtime_var.get())
                    self.assertEqual(len(app.dir_combo.cget("values")), 10)
                finally:
                    win.destroy()
            finally:
                self.mod.CONFIG_PATH = orig_cfg

    def test_same_folder_neighbor_hint_and_borrow(self):
        with tempfile.TemporaryDirectory() as td:
            p1 = os.path.join(td, "IMG_1001.JPG")
            p2 = os.path.join(td, "IMG_1002.JPG")
            p3 = os.path.join(td, "IMG_1005.JPG")
            for p in (p1, p2, p3):
                with open(p, "wb") as f:
                    f.write(b"jpg")

            def fake_read_meta(paths, tags=None, timeout=600):
                rows = [
                    {
                        "SourceFile": p1, "File:FileTypeExtension": "jpg", "System:FileSize": 3,
                        "ExifIFD:DateTimeOriginal": "2023:05:01 10:15:00",
                    },
                    {
                        "SourceFile": p2, "File:FileTypeExtension": "jpg", "System:FileSize": 3,
                        "System:FileCreateDate": "1980:01:01 00:00:00+08:00",
                        "System:FileModifyDate": "1980:01:01 00:00:00+08:00",
                    },
                    {
                        "SourceFile": p3, "File:FileTypeExtension": "jpg", "System:FileSize": 3,
                        "ExifIFD:DateTimeOriginal": "2023:05:01 12:30:00",
                    },
                ]
                return 0, json.dumps(rows), ""

            with mock.patch.object(self.mod, "_read_meta", side_effect=fake_read_meta):
                missing, total, has_time, issues, cancelled = self.mod.scan_files(td)

            self.assertEqual(total, 3)
            self.assertEqual(has_time, 2)
            self.assertEqual(len(missing), 1)
            e = missing[0]
            self.assertEqual(e["_dir_known_count"], 2)
            self.assertEqual(e["_dir_known_min"], datetime.datetime(2023, 5, 1, 10, 15, 0))
            self.assertEqual(e["_dir_known_max"], datetime.datetime(2023, 5, 1, 12, 30, 0))
            self.assertEqual(e["_neighbor_name"], "IMG_1001.JPG")
            self.assertEqual(e["_neighbor_dt"], datetime.datetime(2023, 5, 1, 10, 15, 0))
            txt = self.mod.note_text(e, False)
            self.assertIn("【同目录】", txt)
            self.assertIn("借用同目录相邻文件时间", txt)

            win = tk.Tk()
            win.withdraw()
            try:
                app = self.mod.App(win)
                app.entries = missing
                app.tree.insert("", "end", iid="0", values=app._row_values(0)[0])
                app._ctx_iids = ["0"]
                app._pick_neighbor_time()
                self.assertEqual(app.entries[0]["chosen"], datetime.datetime(2023, 5, 1, 10, 15, 0))
                self.assertEqual(app.entries[0]["_source"], "同目录相邻文件")
                self.assertIn(0, app.checked)
            finally:
                win.destroy()

    def test_batch_time_offset_and_no_live_pair_double_shift(self):
        self.assertEqual(self.mod.parse_time_offset_input("+8h"), datetime.timedelta(hours=8))
        self.assertEqual(self.mod.parse_time_offset_input("-1d 2h"), -datetime.timedelta(days=1, hours=2))
        self.assertEqual(self.mod.parse_time_offset_input("+1天8小时30分"), datetime.timedelta(days=1, hours=8, minutes=30))
        self.assertEqual(self.mod.parse_time_offset_input("-05:30"), -datetime.timedelta(hours=5, minutes=30))
        for bad in ("", "8", "+0h", "abc"):
            self.assertIsNone(self.mod.parse_time_offset_input(bad))

        win = tk.Tk()
        win.withdraw()
        try:
            app = self.mod.App(win)
            base_t = datetime.datetime(2023, 5, 1, 10, 0, 0)
            app.entries = [
                {"path": r"D:\Photos\IMG_4001.HEIC", "name": "IMG_4001.HEIC",
                 "kind": "image", "ext": ".heic", "size": 100, "chosen": base_t,
                 "_source": "图片内部时间", "content_id": "CID1"},
                {"path": r"D:\Photos\IMG_4001.MOV", "name": "IMG_4001.MOV",
                 "kind": "video", "ext": ".mov", "size": 100, "chosen": base_t,
                 "_source": "实况照片配对（跟随同名图片）", "content_id": "CID1"},
            ]
            app._rebuild_pair_index()
            for i in (0, 1):
                app.tree.insert("", "end", iid=str(i), values=app._row_values(i)[0])

            delta = self.mod.parse_time_offset_input("+8h")
            self.assertTrue(app._apply_time_offset([0, 1], delta, "+8h"))
            expected = datetime.datetime(2023, 5, 1, 18, 0, 0)
            self.assertEqual(app.entries[0]["chosen"], expected)
            self.assertEqual(app.entries[1]["chosen"], expected)
        finally:
            win.destroy()

    def test_write_history_audit_log(self):
        orig_log_dir = self.mod.LOG_DIR
        with tempfile.TemporaryDirectory() as td:
            self.mod.LOG_DIR = os.path.join(td, "logs")
            img_p = os.path.join(td, "test_20230501_143025.jpg")
            with open(img_p, "wb") as f:
                f.write(b"jpgdata")
            chosen_dt = datetime.datetime(2023, 5, 1, 14, 30, 25)
            entry = {
                "path": img_p,
                "name": os.path.basename(img_p),
                "kind": "image",
                "ext": ".jpg",
                "real_ext": ".jpg",
                "size": 7,
                "chosen": chosen_dt,
                "_source": "文件名时间戳",
                "fs_modify": "2024:01:02 03:04:05+08:00",
            }
            verify_meta = {
                img_p: {
                    "SourceFile": img_p,
                    "ExifIFD:DateTimeOriginal": "2023:05:01 14:30:25",
                    "ExifIFD:OffsetTimeOriginal": self.mod._local_tz_str_for(chosen_dt),
                    "XMP-exif:DateTimeOriginal": "2023:05:01 14:30:25+08:00",
                    "XMP-photoshop:DateCreated": "2023:05:01 14:30:25+08:00",
                }
            }
            try:
                with mock.patch.object(self.mod, "_write_meta_commands", return_value=(0, "", "")), \
                     mock.patch.object(self.mod, "_read_meta_batch", return_value=verify_meta):
                    res = self.mod.write_times([entry], sync_mtime=False)
                self.assertEqual(res["ok"], 1)
                log_path = res.get("history_log")
                self.assertIsNotNone(log_path)
                self.assertTrue(os.path.isfile(log_path))
                with open(log_path, "rb") as f:
                    self.assertTrue(f.read(3) == b"\xef\xbb\xbf")
                with open(log_path, "r", encoding="utf-8-sig") as f:
                    text = f.read()
                self.assertIn("写入操作时间", text)
                self.assertIn("2023-05-01 14:30:25", text)
                self.assertIn("文件名时间戳", text)

                # 第二次追加写入不应重复写表头
                with mock.patch.object(self.mod, "_write_meta_commands", return_value=(0, "", "")), \
                     mock.patch.object(self.mod, "_read_meta_batch", return_value=verify_meta):
                    res2 = self.mod.write_times([entry], sync_mtime=False)
                with open(res2["history_log"], "r", encoding="utf-8-sig") as f:
                    lines = [ln for ln in f.read().splitlines() if ln.strip()]
                self.assertEqual(len(lines), 3)  # 1 表头 + 2 条记录
            finally:
                self.mod.LOG_DIR = orig_log_dir

    def test_thumbnail_loader_closes_file_and_handles_missing(self):
        with tempfile.TemporaryDirectory() as td:
            missing_p = os.path.join(td, "no_such_file.jpg")
            kind_m, msg_m = self.mod._load_thumbnail_pil_or_bytes(missing_p, "image", ".jpg")
            self.assertEqual(kind_m, "none")
            self.assertIn("不存在", msg_m)

            if self.mod.PIL_AVAILABLE:
                from PIL import Image as PilImage
                img_p = os.path.join(td, "sample.jpg")
                im = PilImage.new("RGB", (320, 200), color=(20, 120, 220))
                im.save(img_p, "JPEG")
                im.close()

                kind_ok, thumb = self.mod._load_thumbnail_pil_or_bytes(img_p, "image", ".jpg")
                self.assertEqual(kind_ok, "pil")
                self.assertLessEqual(thumb.width, self.mod.THUMB_MAX_W)
                self.assertLessEqual(thumb.height, self.mod.THUMB_MAX_H)
                # 验证文件句柄已释放：可立即删除
                os.remove(img_p)
                self.assertFalse(os.path.exists(img_p))


if __name__ == "__main__":
    unittest.main()
