import io
import struct
import tempfile
import unittest
import zipfile
import zlib
from pathlib import Path
from PIL import Image

from kompas_mcp24.common import CadError
from kompas_mcp24.saved_preview import read_saved


class SavedPreviewTests(unittest.TestCase):
    def test_region_reports_only_observed_segments_and_keeps_format_incomplete(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            marker=bytes.fromhex("090000183c00001800000000")
            segment=lambda flags,coords:marker+b"\x02"+struct.pack("<H",flags)+b"G\x08"+struct.pack("<4d",*coords)
            block=segment(0,[1,2,7,2])+segment(1,[1,2,7,2])+segment(0,[90,90,91,91])
            with zipfile.ZipFile(root/"copy.cdw","w") as z:
                z.writestr("FileInfo","AppVersion=KOMPAS_24.0".encode("utf-16"))
                z.writestr("Contents",b"KF"+zlib.compress(block))
            result=read_saved(root,"copy.cdw",{"bounds":[0,0,10,10]})
            scoped=result["direct_segments"]
            self.assertEqual((scoped["candidates_in_region"],scoped["excluded_flagged"]),(1,1))
            self.assertEqual(scoped["segments"][0]["end"],[7,2])
            self.assertFalse(result["scope_complete"])

    def test_auxiliary_preview_reports_facts_from_real_archive_members(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            preview=io.BytesIO()
            Image.new("RGB",(24,16),"white").save(preview, format="TIFF")
            with zipfile.ZipFile(root/"copy.cdw","w") as z:
                z.writestr("FileInfo","[FileInfo]\nAppName=КОМПАС-3D v24\nAppVersion=KOMPAS_24.0".encode("utf-16"))
                z.writestr("Preview",b"KF"+bytes(16)+preview.getvalue())
            result=read_saved(root,"copy.cdw")
            self.assertEqual(result["preview"]["source"],"embedded_saved_preview")
            self.assertEqual(result["preview"]["size_px"],[24,16])
            self.assertEqual(result["application_version"],"KOMPAS_24.0")
            self.assertFalse(result["scope_complete"])
            self.assertEqual(len(result["sha256"]),64)
            with self.assertRaises(CadError):
                read_saved(root, "../foreign.cdw")
