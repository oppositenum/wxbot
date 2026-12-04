"""头像读取（head_image.db，image_buffer 是明文 JPEG）。

本地库没有时,按联系人里的 head_url 拉一次腾讯图床,存进本账号 avatars/。
之后直接发这份缓存,不再把浏览器转去 wx.qlogo.cn。
"""
import hashlib
import os
import sys
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core import db  # noqa: E402

_MAX = 512 * 1024


def _cache_dir():
    import config
    d = os.path.join(config.account_dir(), "avatars")
    os.makedirs(d, exist_ok=True)
    return d


def cached(username):
    """之前拉过的远程头像。(bytes, mime) 或 (None, None)。"""
    if not username:
        return None, None
    path = os.path.join(_cache_dir(), hashlib.sha256(username.encode()).hexdigest()[:32])
    try:
        data = open(path, "rb").read()
    except OSError:
        return None, None
    if data[:3] == b"\xff\xd8\xff":
        return data, "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return data, "image/png"
    return data, "application/octet-stream"


def fetch_remote(username, url):
    """只拉腾讯图床,存下来。其它地址不拉。失败返回 (None, None)。"""
    from urllib.parse import urlsplit
    try:
        host = urlsplit(url).hostname or ""
    except ValueError:
        return None, None
    if not host.endswith(("qlogo.cn", "qpic.cn", "weixin.qq.com")):
        return None, None
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            data = r.read(_MAX + 1)
            mime = (r.headers.get("Content-Type") or "image/jpeg").split(";")[0].strip()
    except Exception:  # noqa: BLE001 图床超时或拒绝:用占位图
        return None, None
    if not data or len(data) > _MAX or not mime.startswith("image/"):
        return None, None
    path = os.path.join(_cache_dir(), hashlib.sha256(username.encode()).hexdigest()[:32])
    tmp = path + ".tmp"
    try:
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except OSError:
        return data, mime
    return data, mime


def get_avatar(username):
    """返回 (bytes, mimetype) 或 (None, None)。"""
    try:
        con = db.connect("head_image")
    except FileNotFoundError:
        return None, None
    try:
        if not db.table_exists(con, "head_image"):
            return None, None
        row = con.execute(
            "SELECT image_buffer FROM head_image WHERE username=?", (username,)
        ).fetchone()
    finally:
        con.close()
    if not row or not row["image_buffer"]:
        return None, None
    buf = row["image_buffer"]
    if isinstance(buf, str):
        buf = buf.encode("latin1", "ignore")
    return bytes(buf), "image/jpeg"
