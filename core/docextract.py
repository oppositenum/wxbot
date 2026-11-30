"""从上传的文件里抽取纯文本,给知识库导入用。

支持(容器里现成能力):
  - 文本:txt / md / csv / tsv / json / log / htm/html(去标签)
  - Word:docx(标准库 zipfile 解 word/document.xml,无需第三方库)
  - 图片:png/jpg/jpeg/gif/webp/bmp → tesseract OCR(chi_sim+eng)出文字
PDF 没有解析库,返回提示让用户转成 Word/文本或直接粘贴。
"""
import html
import io
import os
import re
import subprocess
import tempfile
import zipfile

TEXT_EXT = {"txt", "md", "markdown", "csv", "tsv", "json", "log", "text"}
HTML_EXT = {"htm", "html"}
IMG_EXT = {"png", "jpg", "jpeg", "gif", "webp", "bmp"}
IMG_MAGIC = (b"\x89PNG", b"\xff\xd8\xff", b"GIF8", b"RIFF", b"BM")


class ExtractError(Exception):
    pass


def _ext(name):
    return (os.path.splitext(name or "")[1].lstrip(".") or "").lower()


def _decode(data):
    for enc in ("utf-8", "gb18030", "utf-16", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "ignore")


def _strip_html(s):
    s = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", s)
    s = re.sub(r"(?s)<[^>]+>", " ", s)
    return html.unescape(re.sub(r"[ \t]+", " ", s))


def _docx_text(data):
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            xml = z.read("word/document.xml").decode("utf-8", "ignore")
    except (zipfile.BadZipFile, KeyError):
        raise ExtractError("这个 Word 文件打不开(可能是旧的 .doc,请另存为 .docx)")
    xml = xml.replace("<w:tab/>", "\t").replace("<w:br/>", "\n")
    out = []
    for para in re.split(r"</w:p>", xml):                      # 按段落拆,保留段落换行
        texts = re.findall(r"<w:t[^>]*>(.*?)</w:t>", para, re.S)
        if texts:
            out.append(html.unescape("".join(texts)))
    return "\n".join(out).replace("\u0000", "")


def _ocr_image(data, ext):
    if not any(data.startswith(m) for m in IMG_MAGIC):
        raise ExtractError("这不是支持的图片格式")
    with tempfile.NamedTemporaryFile(suffix="." + (ext or "png"), delete=False) as f:
        f.write(data)
        path = f.name
    try:
        r = subprocess.run(["tesseract", path, "stdout", "-l", "chi_sim+eng", "--psm", "3"],
                           capture_output=True, timeout=60)
        text = r.stdout.decode("utf-8", "ignore")
    except FileNotFoundError:
        raise ExtractError("容器里没有 OCR(tesseract),图片识别不了")
    except subprocess.TimeoutExpired:
        raise ExtractError("图片识别超时")
    finally:
        try:
            os.remove(path)
        except OSError:
            pass
    text = re.sub(r"[ \t]+\n", "\n", text).strip()
    if len(re.sub(r"\s", "", text)) < 4:
        raise ExtractError("图片里没识别出文字(可能是纯图或字太小)。要让机器人命中后把这张图发给对方,请用「业务词库」给词条挂图。")
    return text


def extract(filename, data):
    """返回 (纯文本, 类型标签)。抽不出来抛 ExtractError。"""
    if not data:
        raise ExtractError("空文件")
    ext = _ext(filename)
    if ext == "docx":
        return _docx_text(data), "word"
    if ext == "pdf" or data[:5] == b"%PDF-":
        raise ExtractError("暂不支持 PDF(容器没装解析库)。请把它转成 Word/txt,或复制文字粘贴进来。")
    if ext in IMG_EXT or any(data.startswith(m) for m in IMG_MAGIC):
        return _ocr_image(data, ext or "png"), "ocr"
    if ext in HTML_EXT:
        return _strip_html(_decode(data)), "html"
    if ext in TEXT_EXT or not ext:
        return _decode(data), "text"
    # 未知扩展名:当文本试一把
    text = _decode(data)
    if sum(c == "�" or ord(c) < 9 for c in text[:2000]) > 40:
        raise ExtractError(f"不支持的文件类型(.{ext})。支持:txt/md/csv/json、Word(.docx)、图片")
    return text, "text"
