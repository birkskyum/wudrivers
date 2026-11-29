import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from wudrivers import initramfs


class InitramfsTest(unittest.TestCase):
    def test_detect_backends(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(initramfs.detect(root, which=lambda _: None), "none")

            (root / "etc/dracut.conf.d").mkdir(parents=True)
            self.assertEqual(
                initramfs.detect(root, which=lambda cmd: "/usr/bin/dracut" if cmd == "dracut" else None),
                "dracut",
            )

            (root / "etc/initramfs-tools").mkdir(parents=True)
            self.assertEqual(
                initramfs.detect(root, which=lambda cmd: "/usr/sbin/update-initramfs" if cmd == "update-initramfs" else None),
                "initramfs-tools",
            )

            (root / "etc/mkinitcpio.conf").write_text("", encoding="utf-8")
            self.assertEqual(
                initramfs.detect(root, which=lambda cmd: "/usr/bin/mkinitcpio" if cmd == "mkinitcpio" else None),
                "mkinitcpio",
            )

    def test_mkinitcpio_dracut_and_initramfs_tools_configs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fw_root = root / "usr/lib/firmware"
            shader = fw_root / "updates/qcom/x1e80100/zap.mbn"
            shaders = [("qcom/x1e80100/zap.mbn", shader)]

            # mkinitcpio
            changed = initramfs.update_config(
                shaders, fw_root=fw_root, suffixes=("", ".zst"), root=root, mode="mkinitcpio"
            )
            self.assertTrue(changed)
            self.assertFalse(
                initramfs.update_config(
                    shaders, fw_root=fw_root, suffixes=("", ".zst"), root=root, mode="mkinitcpio"
                )
            )
            mk_conf = initramfs.config_path("mkinitcpio", root)
            self.assertEqual(subprocess.run(["bash", "-n", str(mk_conf)]).returncode, 0)
            self.assertTrue(initramfs.update_config([], fw_root=fw_root, suffixes=("",), root=root, mode="mkinitcpio"))
            self.assertFalse(mk_conf.exists())

            # dracut
            changed = initramfs.update_config(
                shaders, fw_root=fw_root, suffixes=("",), root=root, mode="dracut"
            )
            self.assertTrue(changed)
            dr_conf = initramfs.config_path("dracut", root)
            self.assertIn('install_optional_items+=" /usr/lib/firmware/updates/qcom/x1e80100/zap.mbn "', dr_conf.read_text())
            self.assertTrue(initramfs.update_config([], fw_root=fw_root, suffixes=("",), root=root, mode="dracut"))
            self.assertFalse(dr_conf.exists())

            # initramfs-tools
            changed = initramfs.update_config(
                shaders, fw_root=fw_root, suffixes=("",), root=root, mode="initramfs-tools"
            )
            self.assertTrue(changed)
            hook = initramfs.config_path("initramfs-tools", root)
            self.assertTrue(os.access(hook, os.X_OK))
            self.assertEqual(subprocess.run(["sh", "-n", str(hook)]).returncode, 0)
            self.assertIn("copy_file firmware /usr/lib/firmware/updates/qcom/x1e80100/zap.mbn", hook.read_text())
            self.assertTrue(initramfs.update_config([], fw_root=fw_root, suffixes=("",), root=root, mode="initramfs-tools"))
            self.assertFalse(hook.exists())

    def test_rebuild_commands(self):
        calls = []

        class DummyProc:
            returncode = 0

        def fake_run(cmd):
            calls.append(cmd)
            return DummyProc()

        initramfs.rebuild(mode="dracut", runner=fake_run)
        initramfs.rebuild(mode="initramfs-tools", runner=fake_run)
        initramfs.rebuild(mode="mkinitcpio", which=lambda _: None, runner=fake_run)
        initramfs.rebuild(
            mode="mkinitcpio",
            which=lambda c: "/usr/bin/limine-update" if c == "limine-update" else None,
            runner=fake_run,
        )
        self.assertEqual(
            calls,
            [
                ["dracut", "--regenerate-all", "--force"],
                ["update-initramfs", "-u"],
                ["mkinitcpio", "-P"],
                ["limine-update"],
            ],
        )


if __name__ == "__main__":
    unittest.main()
