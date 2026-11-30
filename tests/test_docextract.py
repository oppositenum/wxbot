"""知识库文件导入:从 txt/html/docx/图片 抽文字(core/docextract.py)。"""
import io
import unittest
import zipfile
from unittest.mock import patch

from core import docextract as dx


def make_docx(paras):
    body = "".join("<w:p><w:r><w:t>%s</w:t></w:r></w:p>" % p for p in paras)
    doc = '<w:document xmlns:w="x"><w:body>%s</w:body></w:document>' % body
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("word/document.xml", doc)
    return buf.getvalue()


class Extract(unittest.TestCase):
    def test_text_and_encoding(self):
        self.assertEqual(dx.extract("a.txt", "营业时间".encode())[0], "营业时间")
        self.assertEqual(dx.extract("a.txt", "报价".encode("gb18030"))[0], "报价")   # 非 utf-8 也能读

    def test_html_stripped(self):
        t, kind = dx.extract("a.html", "<p>退货 <b>7</b> 天</p><script>x</script>".encode())
        self.assertEqual(kind, "html")
        self.assertIn("退货", t); self.assertNotIn("<b>", t); self.assertNotIn("script", t)

    def test_docx_paragraphs(self):
        t, kind = dx.extract("x.docx", make_docx(["报价 100 元", "试用 7 天"]))
        self.assertEqual(kind, "word")
        self.assertEqual(t, "报价 100 元\n试用 7 天")

    def test_bad_docx(self):
        with self.assertRaises(dx.ExtractError):
            dx.extract("x.docx", b"not a zip")

    def test_pdf_rejected_by_ext_or_magic(self):
        for name, data in (("x.pdf", b"anything"), ("x.bin", b"%PDF-1.7 ...")):
            with self.assertRaises(dx.ExtractError) as c:
                dx.extract(name, data)
            self.assertIn("PDF", str(c.exception))

    def test_unknown_binary_rejected(self):
        with self.assertRaises(dx.ExtractError):
            dx.extract("x.xyz", bytes(range(256)) * 10)

    def test_image_runs_ocr(self):
        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 20

        class R:
            stdout = "门店地址:XX路1号\n营业 9-21".encode()
        with patch("subprocess.run", return_value=R()):
            t, kind = dx.extract("sign.png", png)
        self.assertEqual(kind, "ocr")
        self.assertIn("门店地址", t)

    def test_image_no_text_hints_faq(self):
        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 20

        class R:
            stdout = b"  \n "
        with patch("subprocess.run", return_value=R()):
            with self.assertRaises(dx.ExtractError) as c:
                dx.extract("photo.png", png)
        self.assertIn("业务词库", str(c.exception))


if __name__ == "__main__":
    unittest.main()
