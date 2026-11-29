import contextlib
import gzip
import io
import json
import lzma
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from wudrivers import cli, firmware


def _write(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, str):
        path.write_text(data, encoding="utf-8")
    else:
        path.write_bytes(data)
    return path


class FirmwareDiscoveryTest(unittest.TestCase):
    def test_dt_entries_and_path_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            dt = Path(tmp) / "dt"
            _write(
                dt / "soc@0/remoteproc@3000000/firmware-name",
                b"qcom/x1e80100/adsp.mbn\x00qcom/x1e80100/adsp_dtb.mbn\x00../escape.mbn\x00/abs.mbn\x00bad name.mbn\x00",
            )
            _write(dt / "soc@0/gpu@3d00000/zap-shader/firmware-name", b"qcom/x1e80100/qcdxkmsuc8380.mbn\x00")
            entries = firmware.dt_firmware_entries(dt)
            self.assertEqual(
                [(e.node, e.name) for e in entries],
                [
                    ("soc@0/gpu@3d00000/zap-shader", "qcom/x1e80100/qcdxkmsuc8380.mbn"),
                    ("soc@0/remoteproc@3000000", "qcom/x1e80100/adsp.mbn"),
                    ("soc@0/remoteproc@3000000", "qcom/x1e80100/adsp_dtb.mbn"),
                ],
            )

    def test_provided_lists_and_comments(self):
        with tempfile.TemporaryDirectory() as tmp:
            dt = Path(tmp) / "dt"
            pdir = Path(tmp) / "provided.d"
            _write(dt / "compatible", b"vendor,board\x00qcom,x1e80100\x00")
            _write(
                pdir / "vendor,board.list",
                "# boot firmware loads this\nqcom/x1e80100/soccp.mbn # inline comment\n\ninvalid name with space\n",
            )
            provided = firmware.load_provided_names(dt, (pdir,))
            self.assertEqual(list(provided.keys()), ["qcom/x1e80100/soccp.mbn"])

    def test_kernel_config_suffixes(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "config.gz"
            with gzip.open(cfg, "wt") as f:
                f.write("CONFIG_FW_LOADER_COMPRESS_XZ=y\n# CONFIG_FW_LOADER_COMPRESS_ZSTD is not set\n")
            suffixes, known = firmware.kernel_firmware_suffixes(cfg)
            self.assertTrue(known)
            self.assertEqual(suffixes, ("", ".xz"))

            suffixes_unk, known_unk = firmware.kernel_firmware_suffixes(Path(tmp) / "nonexistent")
            self.assertFalse(known_unk)
            self.assertEqual(suffixes_unk, ("", ".zst", ".xz"))


class CandidateSelectionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.fw_root = self.root / "usr/lib/firmware"
        self.fw_root.mkdir(parents=True)
        self.entries = [
            firmware.FirmwareEntry("soc/adsp", "qcom/x1e80100/adsp.mbn"),
            firmware.FirmwareEntry("soc/adsp", "qcom/x1e80100/adsp_dtb.mbn"),
        ]

    def tearDown(self):
        self.tmp.cleanup()

    def test_dtbs_elf_fallback_and_case_insensitive(self):
        src = self.root / "store"
        elf = _write(src / "pkg1/ADSP_DTBS.ELF", b"dtb-v1")
        cand, status = firmware.select_candidate(self.entries[1], self.entries, [src], self.fw_root)
        self.assertEqual(status, "ok")
        self.assertEqual(cand, elf)

    def test_identical_duplicates_accepted(self):
        src = self.root / "store"
        _write(src / "pkg1/adsp.mbn", b"same-bytes")
        _write(src / "pkg2/adsp.mbn", b"same-bytes")
        cand, status = firmware.select_candidate(self.entries[0], self.entries, [src], self.fw_root)
        self.assertEqual(status, "ok")
        self.assertEqual(cand.read_bytes(), b"same-bytes")

    def test_companion_hash_matches_compressed_installed_sibling(self):
        # Installed packaged adsp.mbn.xz matches pkg2, not pkg1
        _write(self.fw_root / "qcom/x1e80100/adsp.mbn.xz", lzma.compress(b"adsp-v2"))
        src = self.root / "store"
        _write(src / "pkg1/adsp.mbn", b"adsp-v1")
        _write(src / "pkg1/adsp_dtbs.elf", b"dtb-v1")
        _write(src / "pkg2/adsp.mbn", b"adsp-v2")
        want = _write(src / "pkg2/adsp_dtbs.elf", b"dtb-v2")
        cand, status = firmware.select_candidate(self.entries[1], self.entries, [src], self.fw_root)
        self.assertEqual(status, "ok")
        self.assertEqual(cand, want)

    def test_driverver_ranking_with_utf16_inf(self):
        src = self.root / "store"
        _write(src / "old/adsp.mbn", b"adsp-old")
        _write(src / "old/adsp_dtbs.elf", b"dtb-old")
        _write(src / "old/qcadsp.inf", "[Version]\r\nDriverVer = 01/10/2025,1.0.0.1\r\n")

        want = _write(src / "new/adsp.mbn", b"adsp-new")
        _write(src / "new/adsp_dtbs.elf", b"dtb-new")
        # UTF-16LE with BOM, as Windows INFs often are
        _write(src / "new/qcadsp.inf", "[Version]\r\nDriverVer = 06/15/2026,2.3.4.5\r\n".encode("utf-16"))

        # Incomplete newer package lacking adsp_dtbs.elf must be skipped
        _write(src / "incomplete/adsp.mbn", b"adsp-incomplete")
        _write(src / "incomplete/qcadsp.inf", "[Version]\r\nDriverVer = 12/01/2026,9.0.0.0\r\n")

        cand, status = firmware.select_candidate(self.entries[0], self.entries, [src], self.fw_root)
        self.assertEqual(status, "ok")
        self.assertEqual(cand, want)

    def test_ambiguous_without_inf_refused(self):
        src = self.root / "store"
        _write(src / "pkg1/adsp.mbn", b"adsp-v1")
        _write(src / "pkg1/adsp_dtbs.elf", b"dtb-v1")
        _write(src / "pkg2/adsp.mbn", b"adsp-v2")
        _write(src / "pkg2/adsp_dtbs.elf", b"dtb-v2")
        cand, status = firmware.select_candidate(self.entries[0], self.entries, [src], self.fw_root)
        self.assertEqual(status, "ambiguous")
        self.assertIsNone(cand)


class InstallAndRetireTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.dt = self.root / "dt"
        self.fw_root = self.root / "usr/lib/firmware"
        self.fw_root.mkdir(parents=True)
        self.cfg = self.root / "config"
        _write(self.cfg, "CONFIG_FW_LOADER_COMPRESS_XZ=y\n")
        _write(self.dt / "compatible", b"vendor,laptop\x00")
        _write(self.dt / "soc/adsp/firmware-name", b"qcom/board/adsp.mbn\x00qcom/board/adsp_dtb.mbn\x00")
        _write(self.dt / "soc/gpu/zap-shader/firmware-name", b"qcom/board/zap.mbn\x00")
        self.store = self.root / "store"
        _write(self.store / "adsp/adsp.mbn", b"ADSP-DATA")
        _write(self.store / "adsp/adsp_dtbs.elf", b"ADSP-DTB")
        _write(self.store / "gpu/zap.mbn", b"ZAP-SHADER")

    def tearDown(self):
        self.tmp.cleanup()

    def test_install_records_manifest_and_writes_dracut_config(self):
        (self.root / "etc/dracut.conf.d").mkdir(parents=True)
        rebuilt = []
        with mock.patch("wudrivers.initramfs.rebuild", side_effect=lambda **kw: rebuilt.append(kw) or True):
            res = firmware.install_firmware(
                dt_root=self.dt,
                fw_root=self.fw_root,
                sources=[self.store],
                kernel_config=self.cfg,
                root=self.root,
                initramfs_mode="dracut",
                rebuild=True,
            )
        self.assertEqual(
            sorted(res["installed"]),
            ["qcom/board/adsp.mbn", "qcom/board/adsp_dtb.mbn", "qcom/board/zap.mbn"],
        )
        self.assertEqual((self.fw_root / "updates/qcom/board/adsp_dtb.mbn").read_bytes(), b"ADSP-DTB")
        self.assertTrue(res["initramfs_changed"])
        self.assertEqual(len(rebuilt), 1)
        dracut_conf = (self.root / "etc/dracut.conf.d/90-wudrivers-firmware.conf").read_text()
        self.assertIn('install_optional_items+=" /usr/lib/firmware/updates/qcom/board/zap.mbn "', dracut_conf)

        # Partial packaged firmware must NOT retire any file of the adsp node
        _write(self.fw_root / "qcom/board/adsp.mbn.xz", lzma.compress(b"PACKAGED-ADSP"))
        ret1 = firmware.retire_firmware(
            dt_root=self.dt,
            fw_root=self.fw_root,
            kernel_config=self.cfg,
            root=self.root,
            initramfs_mode="dracut",
            rebuild=False,
        )
        self.assertEqual(ret1["retired"], [])
        self.assertTrue((self.fw_root / "updates/qcom/board/adsp.mbn").exists())

        # Once the entire adsp node is packaged, both copies retire together; zap remains
        _write(self.fw_root / "qcom/board/adsp_dtb.mbn", b"PACKAGED-DTB")
        ret2 = firmware.retire_firmware(
            dt_root=self.dt,
            fw_root=self.fw_root,
            kernel_config=self.cfg,
            root=self.root,
            initramfs_mode="dracut",
            rebuild=False,
        )
        self.assertEqual(sorted(ret2["retired"]), ["qcom/board/adsp.mbn", "qcom/board/adsp_dtb.mbn"])
        self.assertFalse((self.fw_root / "updates/qcom/board/adsp.mbn").exists())
        self.assertFalse((self.fw_root / "updates/qcom/board/adsp_dtb.mbn").exists())
        self.assertTrue((self.fw_root / "updates/qcom/board/zap.mbn").exists())

    def test_retire_refuses_modified_copy_and_propagates_across_shared_nodes(self):
        # Add a second node sharing adsp.mbn
        _write(self.dt / "soc/cdsp/firmware-name", b"qcom/board/adsp.mbn\x00qcom/board/cdsp.mbn\x00")
        _write(self.store / "cdsp/cdsp.mbn", b"CDSP-DATA")
        firmware.install_firmware(
            dt_root=self.dt,
            fw_root=self.fw_root,
            sources=[self.store],
            kernel_config=self.cfg,
            root=self.root,
            initramfs_mode="none",
            rebuild=False,
        )
        # Package everything, then tamper with adsp_dtb.mbn in updates/
        for name in ("adsp.mbn", "adsp_dtb.mbn", "cdsp.mbn"):
            _write(self.fw_root / f"qcom/board/{name}", b"PACKAGED")
        _write(self.fw_root / "updates/qcom/board/adsp_dtb.mbn", b"USER-EDITED")

        ret = firmware.retire_firmware(
            dt_root=self.dt,
            fw_root=self.fw_root,
            kernel_config=self.cfg,
            root=self.root,
            initramfs_mode="none",
            rebuild=False,
        )
        # Modified adsp_dtb blocks adsp node -> blocks shared adsp.mbn -> blocks cdsp node
        self.assertEqual(ret["retired"], [])
        self.assertIn("qcom/board/adsp_dtb.mbn", ret["kept"])
        self.assertTrue((self.fw_root / "updates/qcom/board/cdsp.mbn").exists())

    def test_staging_output_mode_and_cli(self):
        stage = self.root / "staged"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            cli.main([
                "firmware", "list", "--missing",
                "--dt-root", str(self.dt),
                "--firmware-root", str(self.fw_root),
            ])
        self.assertEqual(
            buf.getvalue().splitlines(),
            ["qcom/board/adsp.mbn", "qcom/board/adsp_dtb.mbn", "qcom/board/zap.mbn"],
        )

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            cli.main([
                "firmware", "install",
                "--dt-root", str(self.dt),
                "--firmware-root", str(self.fw_root),
                "--source", str(self.store),
                "-o", str(stage),
                "--json",
            ])
        summary = json.loads(buf.getvalue())
        self.assertEqual(len(summary["installed"]), 3)
        self.assertFalse(summary["initramfs_changed"])
        self.assertTrue((stage / "qcom/board/adsp_dtb.mbn").is_file())
        self.assertTrue((stage / "manifest.json").is_file())
        self.assertFalse((self.fw_root / "updates").exists())

    def test_fetch_missing_from_wu_filters_cabs_by_basename(self):
        entries = [firmware.FirmwareEntry("soc/adsp", "qcom/board/adsp_dtb.mbn")]
        bundle = {
            "update_id": "11111111-1111-1111-1111-111111111111",
            "revision": 1,
            "title": "Test Update",
            "product": "{aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa}_arm64",
            "version": "1.0.0.0",
            "files": [
                {"name": "match.cab", "sha1": "s1", "sha256": "h1"},
                {"name": "skip.cab", "sha1": "s2", "sha256": "h2"},
            ],
        }
        downloaded = []

        def fake_download(file_info, _url, cabs_dir):
            downloaded.append(file_info["name"])
            return str(_write(Path(cabs_dir) / file_info["name"], b"CAB"))

        def fake_unpack(_cab, bundle_dir):
            return str(_write(Path(bundle_dir) / "adsp/adsp_dtbs.elf", b"DTB").parent)

        with (
            mock.patch("wudrivers.wu.Client.bundles", return_value=[bundle]),
            mock.patch("wudrivers.wu.Client.file_urls", return_value={"s1": "http://u/1", "s2": "http://u/2"}),
            mock.patch(
                "wudrivers.fetch.cab_names",
                side_effect=lambda u: [r"arm64\ADSP_DTBS.ELF"] if u == "http://u/1" else ["other.sys"],
            ),
            mock.patch("wudrivers.fetch.download", side_effect=fake_download),
            mock.patch("wudrivers.fetch.unpack", side_effect=fake_unpack),
        ):
            roots = firmware.fetch_missing_from_wu(
                entries, ["aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"], self.root / "wu"
            )
        self.assertEqual(downloaded, ["match.cab"])
        self.assertEqual(len(roots), 1)
        self.assertTrue((roots[0] / "adsp/adsp_dtbs.elf").is_file())

    def test_unknown_kernel_config_refuses_retire_for_compressed_packaged(self):
        firmware.install_firmware(
            dt_root=self.dt,
            fw_root=self.fw_root,
            sources=[self.store],
            kernel_config=self.cfg,
            root=self.root,
            initramfs_mode="none",
            rebuild=False,
        )
        # Ship compressed packaged copies only, then run retire without kernel config
        _write(self.fw_root / "qcom/board/adsp.mbn.xz", lzma.compress(b"PACKAGED-ADSP"))
        _write(self.fw_root / "qcom/board/adsp_dtb.mbn.xz", lzma.compress(b"PACKAGED-DTB"))
        ret = firmware.retire_firmware(
            dt_root=self.dt,
            fw_root=self.fw_root,
            kernel_config=self.root / "missing-config",
            root=self.root,
            initramfs_mode="none",
            rebuild=False,
        )
        self.assertEqual(ret["retired"], [])
        self.assertTrue((self.fw_root / "updates/qcom/board/adsp.mbn").exists())

    def test_install_skips_chid_lookup_when_nothing_missing(self):
        # Install all files into fw_root first
        _write(self.fw_root / "qcom/board/adsp.mbn", b"A")
        _write(self.fw_root / "qcom/board/adsp_dtb.mbn", b"B")
        _write(self.fw_root / "qcom/board/zap.mbn", b"C")
        called = []
        res = firmware.install_firmware(
            dt_root=self.dt,
            fw_root=self.fw_root,
            chids=lambda: called.append(True) or [],
            kernel_config=self.cfg,
            root=self.root,
            initramfs_mode="none",
            rebuild=False,
        )
        self.assertEqual(res["installed"], [])
        self.assertEqual(called, [])


if __name__ == "__main__":
    unittest.main()
