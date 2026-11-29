import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout

from wudrivers import chid, cli

# An IdeaPad 5 2-in-1 14Q8X9 as `fwupdtool hwids` prints it, with the CHIDs Windows derives
HWIDS = """BiosVendor: LENOVO
BiosVersion: Q1CN25WW
BiosMajorRelease: 1
BiosMinorRelease: 25
Manufacturer: LENOVO
Family: IdeaPad 5 2-in-1 14Q8X9
ProductName: 83GH
ProductSku: LENOVO_MT_83GH_BU_idea_FM_IdeaPad 5 2-in-1 14Q8X9
EnclosureKind: 1f
BaseboardManufacturer: LENOVO
BaseboardProduct: LNVNB161216
"""
EXPECTED = [
    "db0cb253-2dc7-5164-8ce7-6ed312c1dd9b", "72fe9329-cc32-5032-8714-d7ec08a9d441", "aa4cb99b-c4ff-56a4-8b63-ab59db887972",
    "d622845f-0305-5b33-b081-b7519488ed65", "9b723570-d493-5541-ae58-49087512f816", "eb458c6d-45b2-5299-95b7-87723235240e",
    "920bf110-b027-51fc-97e5-bb9b46e78c75", "9276913a-a9da-5237-b4e8-c8502197264a", "a8a28ecb-200f-59c6-8fe3-62fa670fb80d",
    "24248bed-dbd2-5e4f-ba41-4e03a09b904a", "68320834-1316-5dad-babf-ae31cc3ff58c", "d15b437b-55bf-5bd8-8a88-eb4b9e54cb97",
    "32b7e294-a252-5a72-b3c6-6197f08c64f1",
]

SURFACE_PRO_11_LCD = """Manufacturer: Microsoft Corporation
Family: Surface
ProductName: Microsoft Surface Pro, 11th Edition
ProductSku: Surface_Pro_11th_Edition_2076
BaseboardManufacturer: Microsoft Corporation
BaseboardProduct: Microsoft Surface Pro, 11th Edition
EDID: LGD077b
"""


def _make_edid(manuf: str, product_code: int) -> bytes:
    encoded = (
        ((ord(manuf[0]) - ord("A") + 1) << 10)
        | ((ord(manuf[1]) - ord("A") + 1) << 5)
        | (ord(manuf[2]) - ord("A") + 1)
    )
    return (
        chid.EDID_FIXED_HEADER
        + encoded.to_bytes(2, "big")
        + product_code.to_bytes(2, "little")
        + b"\x00" * (128 - 12)
    )


class ChidTest(unittest.TestCase):
    def test_from_text(self):
        fields, _ = chid.from_text(HWIDS)
        got = [c for n, c in chid.chids(fields) if n != 13 and n != 14]
        self.assertEqual(got, EXPECTED)

    def test_sysfs_numbers(self):
        # sysfs gives the chassis type and BIOS release in decimal
        fields, _ = chid.from_text(HWIDS)
        fields.update(EnclosureKind="1f")
        decimal = dict(fields, BiosMajorRelease="1", BiosMinorRelease="25")
        self.assertEqual(chid.chids(fields), chid.chids(decimal))

    def test_parse_edid_and_sysfs_preference(self):
        lgd = _make_edid("LGD", 0x077B)
        sdc = _make_edid("SDC", 0x4195)
        self.assertEqual(chid.parse_edid(lgd), "LGD077b")
        self.assertEqual(chid.parse_edid(sdc), "SDC4195")
        self.assertIsNone(chid.parse_edid(b"\x00" * 128))
        self.assertIsNone(chid.parse_edid(lgd[:64]))

        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "card0-eDP-1"))
            os.makedirs(os.path.join(tmp, "card0-DP-1"))
            with open(os.path.join(tmp, "card0-eDP-1", "edid"), "wb") as f:
                f.write(lgd)
            with open(os.path.join(tmp, "card0-DP-1", "edid"), "wb") as f:
                f.write(sdc)
            # Prefers internal eDP panel even when an external DP monitor is connected
            self.assertEqual(chid.edid_from_sysfs(tmp), "LGD077b")

        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "card0-DP-1"))
            os.makedirs(os.path.join(tmp, "card0-HDMI-A-1"))
            with open(os.path.join(tmp, "card0-DP-1", "edid"), "wb") as f:
                f.write(lgd)
            with open(os.path.join(tmp, "card0-HDMI-A-1", "edid"), "wb") as f:
                f.write(sdc)
            # Ambiguous non-internal panels return None
            self.assertIsNone(chid.edid_from_sysfs(tmp))

    def test_edid_chids_and_stubble_format(self):
        fields, _ = chid.from_text(SURFACE_PRO_11_LCD)
        self.assertEqual(fields["EDID"], "LGD077b")

        # Default Windows Update CHID list excludes non-Windows EDID CHIDs (#15-#17)
        default_nums = [n for n, _ in chid.chids(fields)]
        self.assertNotIn(15, default_nums)
        self.assertNotIn(16, default_nums)
        self.assertNotIn(17, default_nums)

        with_edid = dict(chid.chids(fields, include_edid=True))
        self.assertEqual(with_edid[15], "26f0f85f-48fb-5d0b-b671-9e70dc8e83d5")
        self.assertEqual(with_edid[16], "dac465e6-ddc3-5777-a3f7-a0ce47d41e1d")
        self.assertEqual(with_edid[17], "3ae5702b-a1d9-50d5-83d8-4aa34e371123")

        text = chid.format_stubble(fields)
        self.assertIn("EDID: LGD077b\n", text)
        self.assertIn("{26f0f85f-48fb-5d0b-b671-9e70dc8e83d5}   <- Manufacturer + Family + ProductName + EDID\n", text)
        self.assertIn("{dac465e6-ddc3-5777-a3f7-a0ce47d41e1d}   <- Manufacturer + Family + EDID\n", text)
        self.assertIn("{3ae5702b-a1d9-50d5-83d8-4aa34e371123}   <- Manufacturer + ProductSku + EDID\n", text)
        # Round-trip through from_text
        reparsed_fields, listed = chid.from_text(text)
        self.assertEqual(reparsed_fields["EDID"], "LGD077b")
        self.assertIn("26f0f85f-48fb-5d0b-b671-9e70dc8e83d5", listed)

        with tempfile.TemporaryDirectory() as tmp:
            hw = os.path.join(tmp, "sp11.txt")
            with open(hw, "w") as f:
                f.write(SURFACE_PRO_11_LCD)
            buf = io.StringIO()
            with redirect_stdout(buf):
                cli.main(["chids", "--hwids", hw, "--stubble"])
            self.assertEqual(buf.getvalue(), text)


if __name__ == "__main__":
    unittest.main()
