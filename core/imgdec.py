"""解密微信本地图片 .dat (V2 格式) 并按消息定位文件。

V2: [\\x07\\x08V2\\x08\\x07][aes_size u32][xor_size u32][pad] + AES段 + 明文段 + XOR段
AES-128-ECB(图片密钥) 解前段；末尾 xor_size 字节每字节 ^0x88。
"""
import glob
import hashlib
import json
import os
import re
import sys

from Crypto.Cipher import AES

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import config  # noqa: E402
from core import db, messages  # noqa: E402

SIG = b"\x07\x08V2\x08\x07"


def img_key():
    try:
        return json.load(open(config.keys_json())).get("_img_key")
    except Exception:  # noqa: BLE001
        return None


def account_dir():
    d = config.db_storage_dir()          # 未登录时为 None
    return os.path.dirname(d) if d else None


def _key_bytes(key):
    if isinstance(key, bytes):
        return key
    if key.startswith("hex:"):
        return bytes.fromhex(key[4:])
    if len(key) == 32 and all(c in "0123456789abcdefABCDEF" for c in key):
        return bytes.fromhex(key)
    return key.encode()          # 16 字节 ASCII


# 各图片格式的明文末字节(用于反推单字节 XOR 密钥)
_FMT_TAIL = {
    b"\xff\xd8\xff": 0xD9,        # JPEG (尾 FF D9)
    b"\x89PNG": 0x82,            # PNG  (尾 IEND CRC ...60 82)
    b"GIF8": 0x3B,              # GIF  (尾 0x3B)
}


def _tail_byte(head):
    for sig, tail in _FMT_TAIL.items():
        if head.startswith(sig):
            return tail
    return 0xD9                                          # 默认按 JPEG


_XK = {}          # {账号目录: XOR 字节}。同一账号所有图片的 XOR 字节一样(实测),wxgf 靠它解尾


def _remember_xor_key(xk):
    _XK[account_dir()] = xk


def _xor_key():
    """本账号的 XOR 字节:已学到就直接用,否则随手解一个本地缩略图(JPEG)学一次。"""
    acc = account_dir()
    if acc in _XK:
        return _XK[acc]
    key = img_key()
    if not key:
        return None
    for root in _image_roots():
        try:
            names = [n for n in os.listdir(root) if n.endswith("_t.dat")][:5]
        except OSError:
            continue
        for n in names:
            try:
                decrypt_dat(open(os.path.join(root, n), "rb").read(), key)
            except (OSError, ValueError, TypeError):
                continue
            if acc in _XK:
                return _XK[acc]
    return None


_WXGF_CACHE = {}


def wxgf_to_jpeg(data):
    """微信的 wxgf 图(内部是 HEVC 单帧,原图/高清通常是这种)→ JPEG 字节;解不了返回 None。
    头里可能带 ICC 色彩配置(苹果设备的广色域图),一并写进 JPEG,保证颜色和微信里看到的一致。"""
    import io
    import shutil
    import struct
    import subprocess
    k = hashlib.md5(data).hexdigest()
    if k in _WXGF_CACHE:
        return _WXGF_CACHE[k]
    out = None
    ff = shutil.which("ffmpeg")
    i = data.find(b"\x00\x00\x00\x01\x40\x01")                 # HEVC VPS
    if ff and i > 0:
        try:
            icc = None
            a = data.find(b"acsp", 0, i)                          # ICC 签名在配置文件偏移 36
            if a >= 36:
                n = struct.unpack(">I", data[a - 36:a - 32])[0]
                if 128 <= n <= i - (a - 36):
                    icc = data[a - 36:a - 36 + n]
            r = subprocess.run([ff, "-v", "error", "-f", "hevc", "-i", "pipe:0", "-frames:v", "1",
                                "-f", "image2pipe", "-c:v", "png", "pipe:1"],
                               input=data[i:], capture_output=True, timeout=30)
            if r.returncode == 0 and r.stdout:
                from PIL import Image
                im = Image.open(io.BytesIO(r.stdout)).convert("RGB")
                buf = io.BytesIO()
                im.save(buf, "JPEG", quality=92, icc_profile=icc)
                out = buf.getvalue()
        except Exception:  # noqa: BLE001
            out = None
    if len(_WXGF_CACHE) >= 16:
        _WXGF_CACHE.pop(next(iter(_WXGF_CACHE)))
    _WXGF_CACHE[k] = out
    return out


def decrypt_dat(data, key):
    """Decode V2's padded AES prefix, plaintext middle and XOR tail.

    JPEG/PNG/GIF tail bytes determine the local per-file XOR byte. Unknown
    codecs remain unavailable unless WeChat has already produced plaintext.
    """
    if data[:6] != SIG:
        return None
    aes_size = int.from_bytes(data[6:10], "little")     # AES 段真实明文长度(去填充)
    xor_size = int.from_bytes(data[10:14], "little")
    body = data[15:]                                    # AES 段从文件偏移 15 开始
    # Only the padded prefix is AES-encrypted. A potentially large middle
    # section is plaintext and must survive intact (Agent Console uses the
    # same three-section V2 layout). The XOR byte varies across local files.
    n = (aes_size // 16 + 1) * 16
    middle_end = len(body) - xor_size
    if aes_size <= 0 or n > middle_end or xor_size > len(body):
        return None
    try:
        dec = AES.new(_key_bytes(key), AES.MODE_ECB).decrypt(body[:n])
    except (ValueError, TypeError):
        return None
    pad = n - aes_size
    if dec[aes_size:] != bytes([pad]) * pad:
        return None
    out = bytearray(dec[:aes_size])
    out += body[n:middle_end]
    if xor_size:
        if out[:4] == b"wxgf":
            # wxgf 的结尾字节不固定,没法像 JPEG 那样反推;同一账号的 XOR 字节是固定的,用从 JPEG 学到的
            xk = _xor_key()
            if xk is None:
                return bytes(out)
        else:
            xk = data[-1] ^ _tail_byte(out[:8])
            if out[:3] == b"\xff\xd8\xff" or out[:4] in (b"\x89PNG", b"GIF8"):
                _remember_xor_key(xk)
        out += bytes(b ^ xk for b in body[middle_end:])
    res = bytes(out)
    if res[:4] == b"wxgf":
        return wxgf_to_jpeg(res) or res
    return res


_MD5_RE = re.compile(r'md5\s*=\s*"([0-9a-fA-F]{32})"')


def _msg_img_md5(chat_username, local_id):
    table = "Msg_" + hashlib.md5(chat_username.encode()).hexdigest()
    con = db.connect("message")
    try:
        cols = set(db.columns(con, table))
        ctc = "WCDB_CT_message_content" if "WCDB_CT_message_content" in cols else None
        sel = "message_content" + (f",{ctc}" if ctc else "")
        r = con.execute(f"SELECT {sel} FROM {table} WHERE local_id=?", (local_id,)).fetchone()
    finally:
        con.close()
    if not r:
        return None
    content = messages._decompress(r[0], r[1] if ctc else None)
    _, content = messages._split_group_sender(content)
    mds = _MD5_RE.findall(content or "")
    return mds[0].lower() if mds else None


def _dat_filename(md5):
    """从 hardlink.db 查图片 md5 对应的本地 .dat 文件名。"""
    try:
        con = db.connect("hardlink")
    except FileNotFoundError:
        return None
    try:
        for tbl in ("image_hardlink_info_v4",):
            if not db.table_exists(con, tbl):
                continue
            r = con.execute(f"SELECT file_name FROM {tbl} WHERE md5=?", (md5,)).fetchone()
            if r and r[0]:
                return r[0]
    finally:
        con.close()
    return None


def _effective_basehash(chat_username, local_id):
    """图片本地文件hash：先查实时 DB 资源映射；撤回后映射被清则退回撤回前预存的 hash。"""
    h = _resource_basehash(chat_username, local_id)
    if h:
        return h
    try:
        return messages.revoked_img_hash(chat_username, local_id)
    except Exception:  # noqa: BLE001
        return None


def _resource_basehash(chat_username, local_id):
    """从 message_resource.db 的 MessageResourceInfo 取该图的本地文件名 hash。
    这是最全的映射(覆盖 1000+ 媒体消息)，远超 hardlink(仅百余条)。"""
    try:
        con = db.connect("msgres")
    except Exception:  # noqa: BLE001
        return None
    try:
        if not db.table_exists(con, "MessageResourceInfo"):
            return None
        cid = con.execute("SELECT rowid FROM ChatName2Id WHERE user_name=?",
                          (chat_username,)).fetchone()
        if not cid:
            return None
        r = con.execute(
            "SELECT packed_info FROM MessageResourceInfo "
            "WHERE chat_id=? AND message_local_id=? AND message_local_type=3",
            (cid[0], local_id)).fetchone()
        if not r or not r[0]:
            return None
        m = re.search(rb"[0-9a-f]{32}", bytes(r[0]))   # packed_info 里的文件名 hash
        return m.group().decode() if m else None
    except Exception:  # noqa: BLE001
        return None
    finally:
        con.close()


def _capture_dir():
    """Frida 秒抢目录：容器内 /root/wxbot_capture/<wxid>，宿主 = docker/wxdata/wxbot_capture/<wxid>。
    与账号数据同根(account_dir = <root>/xwechat_files/<wxid>)，故 capture = <root>/wxbot_capture/<wxid>。"""
    acc = account_dir()
    if not acc:
        return None
    wxid = os.path.basename(acc)                    # wxid_xxx_yyyy
    root = os.path.dirname(os.path.dirname(acc))    # 去掉 xwechat_files/<wxid>
    return os.path.join(root, "wxbot_capture", wxid)


def _capture_lookup(h):
    """按本地文件名 hash 在秒抢目录找。返回 (bytes, mime) 或 None。
    优先明文 .jpg/.png(色彩正确, = 微信自解); 无明文再解密抢到的 .dat(撤回删原图也不丢字节)。"""
    d = _capture_dir()
    if not d or not h or not os.path.isdir(d):
        return None
    # 明文优先(微信自己解出的 temp 明文被硬链走一份)
    for ext in (".jpg", ".png", ".jpeg"):
        p = os.path.join(d, h + ext)
        if os.path.isfile(p):
            try:
                data = open(p, "rb").read()
                if _valid_img(data):
                    return data, _mime(data)
            except Exception:  # noqa: BLE001
                pass
    # 明文无 → 解密抢到的加密 .dat(高清优先: _h 全分辨率PNG > _b 500px预览 > 原图 > 缩略)
    key = img_key()
    if key:
        for suf in ("_h.dat", "_b.dat", ".dat", "_t.dat"):
            p = os.path.join(d, h + suf)
            if os.path.isfile(p):
                try:
                    img = decrypt_dat(open(p, "rb").read(), key)
                    if _valid_img(img):
                        return img, _mime(img)
                except Exception:  # noqa: BLE001
                    pass
    return None


def capture_recent_for_chat(chat_username, around_ts, before=300, after=20, tail=4000):
    """撤回后映射没了,按「会话目录 md5 + 抢到的时间窗」从秒抢索引里捞图。
    返回 (bytes, is_thumb) 或 None。同一时间窗里取最清晰的一张(_h > _b > 原图 > _t),同级取最新。"""
    d = _capture_dir()
    idx = os.path.join(d, ".index.jsonl") if d else None
    if not idx or not os.path.isfile(idx):
        return None
    cmd5 = hashlib.md5(chat_username.encode()).hexdigest()
    try:
        with open(idx, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - tail * 120))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return None
    import json
    rank = {"_h.dat": 4, "_b.dat": 3, ".dat": 2, "_t.dat": 1}
    cands = []
    for ln in lines:
        try:
            r = json.loads(ln)
        except ValueError:
            continue
        if r.get("c") != cmd5 or not (around_ts - before <= r.get("t", 0) <= around_ts + after):
            continue
        n = r["n"]
        suf = next((x for x in ("_h.dat", "_b.dat", "_t.dat", ".dat") if n.endswith(x)), None)
        if suf:
            cands.append((rank[suf], r["t"], n))
    key = img_key()
    for _rk, _t, n in sorted(cands, reverse=True):
        p = os.path.join(d, n)
        try:
            data = open(p, "rb").read()
            img = decrypt_dat(data, key) if key else None
            if img and _valid_img(img):
                return img, n.endswith("_t.dat")
        except Exception:  # noqa: BLE001
            continue
    return None


def _is_thumb_path(path):
    """微信文件名：_t 是缩略图，无后缀的 attach/Img 原图也很小。Bubble 的 _b 才是能看清的图。"""
    base = os.path.basename(path or "")
    return base.endswith("_t.dat") or (
        "/Img/" in (path or "").replace("\\", "/") and base.endswith(".dat")
        and not base.endswith(("_b.dat", "_h.dat")))


def image_readable(chat_username, local_id, min_edge=400):
    """本地是否已有能看清内容的图。只有缩略图时返回 False，回复应再等原图下载。"""
    import io
    from PIL import Image
    data, _reason = get_msg_image(chat_username, local_id)
    if not data:
        return False
    try:
        with Image.open(io.BytesIO(data)) as im:
            w, h = im.size
    except Exception:
        return False
    return max(w, h) >= min_edge


_img_roots = None


def _image_roots():
    """图片只在这两个目录里。先记住它们，找不到就不要对整个账号目录做 ** 扫描。
    一次扫描要走几万个文件，消息页上一张不存在的图就会占住后台好几秒，
    这时再点定时任务、机器人规则，请求都排在它后面。"""
    global _img_roots
    acc = account_dir()
    if not acc:
        return []
    if _img_roots and _img_roots[0] == acc:
        return _img_roots[1]
    roots = []
    for rel in (("cache",), ("msg", "attach")):
        base = os.path.join(acc, *rel)
        if not os.path.isdir(base):
            continue
        for dirpath, dirnames, _files in os.walk(base):
            name = os.path.basename(dirpath)
            if name in ("Bubble", "Img"):
                roots.append(dirpath)
                dirnames.clear()
    _img_roots = (acc, roots)
    return roots


def _dat_paths(h):
    """按本地文件名 hash 找加密 .dat。优先大图 _b.dat，其次缩略图 _t.dat。"""
    if not h or not re.fullmatch(r'[a-zA-Z0-9_-]{1,96}', h):
        return []
    names = [h + suffix for suffix in ("_b.dat", ".dat", "_h.dat", "_t.dat")]
    paths = []
    for root in _image_roots():
        for name in names:
            path = os.path.join(root, name)
            if os.path.isfile(path):
                paths.append(path)
    return paths


def _find_dat_by_hash(h):
    paths=_dat_paths(h)
    return max(paths,key=os.path.getsize) if paths else None


def _find_dat(md5):
    """兜底：仅有 md5 时经 hardlink 映射找 .dat（覆盖少）。"""
    fn = _dat_filename(md5)
    if fn:
        h = re.sub(r"_[tbh]$", "", re.sub(r"\.dat$", "", os.path.basename(fn), flags=re.I))
        p = _find_dat_by_hash(h)
        if p:
            return p
    return _find_dat_by_hash(md5)


def is_image_msg(chat_username, local_id):
    """该消息在本地是否仍有可解密的图片 .dat 或已缓存(用于撤回图片的探测：能显示才认)。"""
    try:
        if os.path.exists(_revoke_cache_path(chat_username, local_id)):
            return True
        h = _effective_basehash(chat_username, local_id)
        if h and (_find_dat_by_hash(h) or _capture_lookup(h)):
            return True
        md5 = _msg_img_md5(chat_username, local_id)
        return bool(md5 and _capture_lookup(_basehash(md5) or md5))
    except Exception:  # noqa: BLE001
        return False


def _revoke_cache_path(chat_username, local_id):
    acc = account_dir() or "/tmp"
    d = os.path.join(acc, "revokecache")
    key = hashlib.md5(chat_username.encode()).hexdigest()[:12]
    return os.path.join(d, f"{key}_{local_id}.jpg")


def _decrypt_from_dat(chat_username, local_id):
    """走主路径(资源映射→.dat→解密)返回明文图 bytes，仅用于缓存(不含 temp 兜底)。"""
    key = img_key()
    if not key:
        return None
    path = _find_dat_by_hash(_effective_basehash(chat_username, local_id))
    if not path:
        md5 = _msg_img_md5(chat_username, local_id)
        if md5:
            path = _find_dat(md5)
    if not path:
        return None
    img = decrypt_dat(open(path, "rb").read(), key)
    if img and (img[:3] == b"\xff\xd8\xff" or img[:8] == b"\x89PNG\r\n\x1a\n"
                or img[:4] in (b"GIF8", b"RIFF")):
        return img
    return None


def _best_image(chat_username, local_id):
    """取本地【最保真】版本：**微信自解明文(temp/ImageUtils) 优先**(颜色正确),
    取其中最大(最清晰)的；仅当完全没有明文时才退回 .dat 离线解密(可能色偏)。
    temp 按 资源hash(fefee..) 命名, 故要按 资源basehash + md5basehash + md5 都查一遍。"""
    md5 = _msg_img_md5(chat_username, local_id)
    rb = _effective_basehash(chat_username, local_id)
    temps = []
    for name in (rb, _basehash(md5) if md5 else None, md5):
        p = _temp_jpg(name) if name else None
        if p:
            try:
                data = open(p, "rb").read()
                if data[:3] == b"\xff\xd8\xff" or data[:8] == b"\x89PNG\r\n\x1a\n":
                    temps.append(data)
            except Exception:  # noqa: BLE001
                pass
    if temps:
        return max(temps, key=len)
    # Frida 秒抢目录(明文优先, 否则解密抢到的 .dat) —— revoke-proof
    for name in (rb, _basehash(md5) if md5 else None, md5):
        if name:
            cap = _capture_lookup(name)
            if cap:
                return cap[0]
    return _decrypt_from_dat(chat_username, local_id)     # 无明文才用离线解密(兜底)


def _looks_thumb(data):
    """粗判是否只是缩略图(小)：优先按像素尺寸，缺 PIL 时按字节数。"""
    if not data:
        return True
    try:
        from PIL import Image
        import io
        w, h = Image.open(io.BytesIO(data)).size
        return max(w, h) < 400            # 微信正常图短边~500+，<400 基本是缩略图
    except Exception:  # noqa: BLE001
        return len(data) < 20000          # 无 PIL：<20KB 视为缩略图


def cache_image(chat_username, local_id, upgrade=False):
    """收到图片时先解密缓存一份到 revokecache/，即便之后被撤回、微信删了本地 .dat 仍能显示。
    已缓存则跳过；upgrade=True 时若现在能拿到更清晰(更大)的版本则覆盖旧缓存。
    返回 (是否已就绪, 是否仍是缩略图)。"""
    p = _revoke_cache_path(chat_username, local_id)
    existing = None
    if os.path.exists(p):
        if not upgrade:
            try:
                return True, _looks_thumb(open(p, "rb").read())
            except Exception:  # noqa: BLE001
                return True, False
        try:
            existing = open(p, "rb").read()
        except Exception:  # noqa: BLE001
            existing = None
    img = _best_image(chat_username, local_id)            # 取本地最大(最清晰)版
    if not img:
        return (existing is not None), _looks_thumb(existing) if existing else True
    # 已有缓存且新解出的不比旧的大，就别覆盖(避免用缩略图盖掉已缓存的大图)
    if existing is not None and len(img) <= len(existing):
        return True, _looks_thumb(existing)
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(img)
        return True, _looks_thumb(img)
    except Exception:  # noqa: BLE001
        return (existing is not None), True


def _display_name(chat_username):
    try:
        from core import contacts
        if chat_username.endswith("@chatroom"):
            for g in contacts.list_groups():
                if g["username"] == chat_username:
                    return g.get("name") or chat_username
        else:
            for c in contacts.list_contacts():
                if c["username"] == chat_username:
                    return c.get("name") or chat_username
    except Exception:  # noqa: BLE001
        pass
    return chat_username


def _fullres_enabled():
    return False


def schedule_fullres(chat_username, local_id):
    """Retired UI scheduler; new media is captured without navigating WeChat."""
    return


def images_available():
    """能否显示收到的图：有账号级图片密钥即可(离线解密)，或微信已解密到 temp。"""
    if img_key():
        return True
    acc = account_dir()
    if not acc:                          # 未登录/无数据
        return False
    base = os.path.join(acc, "temp", "ImageUtils")
    try:
        for _root, _dirs, files in os.walk(base):
            if any(f.endswith(".jpg") for f in files):
                return True
    except Exception:  # noqa: BLE001
        pass
    captured = _capture_dir()
    if captured and os.path.isdir(captured):
        return any(name.lower().endswith(('.jpg','.jpeg','.png','.gif','.webp'))
                   for name in os.listdir(captured))
    return False


def _mime(data):
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"GIF8":
        return "image/gif"
    if data[:4] == b"RIFF":
        return "image/webp"
    return "image/jpeg"


def _basehash(md5):
    """图片 md5 → 本地文件基名(hardlink 文件名去掉 .dat 和 _t/_b/_h 后缀)。"""
    fn = _dat_filename(md5)
    if not fn:
        return None
    b = os.path.basename(fn)
    b = re.sub(r"\.dat$", "", b, flags=re.I)
    b = re.sub(r"_[tbh]$", "", b)
    return b


def _temp_jpg(name):
    """在 temp/ImageUtils 里找微信已解密的明文图(它显示图片时会解密到这)。"""
    if not name:
        return None
    base = os.path.join(account_dir(), "temp")
    for pat in (name + ".jpg", name + "*.jpg", name + ".*"):
        hits = glob.glob(os.path.join(base, "**", pat), recursive=True)
        hits = [h for h in hits if os.path.isfile(h)]
        if hits:
            return max(hits, key=os.path.getsize)     # 取最大的(全图而非缩略)
    return None


def _valid_img(data):
    return bool(data) and (data[:3] == b"\xff\xd8\xff" or data[:8] == b"\x89PNG\r\n\x1a\n"
                           or data[:4] in (b"GIF8", b"RIFF"))


def _stored_image(chat_username, local_id):
    """Read existing plaintext, captured files, archives and encrypted fallback."""
    rb = _effective_basehash(chat_username, local_id)
    md5 = _msg_img_md5(chat_username, local_id)
    # 1: 微信已解密到 temp/ImageUtils 的明文图(最保真; temp 按 资源hash(fefee..) 命名)
    for name in (rb, _basehash(md5) if md5 else None, md5):
        p = _temp_jpg(name) if name else None
        if p:
            data = open(p, "rb").read()
            if _valid_img(data):
                return data, _mime(data)
    # 1b: Frida 秒抢目录(revoke-proof；明文优先, 否则解密抢到的 .dat)
    for name in (rb, _basehash(md5) if md5 else None, md5):
        if name:
            cap = _capture_lookup(name)
            if cap:
                return cap
    # 2: 永久存档(revoke-proof, 存的是历史最清晰版)
    try:
        from core import imgarchive
        ab = imgarchive.archived_bytes(chat_username, local_id)
        if _valid_img(ab):
            return ab, _mime(ab)
    except Exception:  # noqa: BLE001
        pass
    # 3: 撤回前预缓存的明文图(微信可能已删本地 .dat)
    cp = _revoke_cache_path(chat_username, local_id)
    if os.path.exists(cp):
        data = open(cp, "rb").read()
        if _valid_img(data):
            return data, _mime(data)
    # 4: .dat 离线解密(兜底; 颜色可能有偏差, 仅在明文全无时用, 保证撤回也有图可看)
    key = img_key()
    if key:
        path = (_find_dat_by_hash(rb) if rb else None) or (_find_dat(md5) if md5 else None)
        if path:
            try:
                img = decrypt_dat(open(path, "rb").read(), key)
            except Exception:
                return None, "decode-failed"
            if _valid_img(img):
                return img, _mime(img)
            return None, "decode-failed"
    if not md5 and not rb:
        return None, "no-md5"
    return None, ("no-img-key(点刷新密钥重新抓取)" if not key else "no-dat(该图未下载到本地)")


def image_file_present(chat_username, local_id):
    """本地有没有这份图的文件。只看路径在不在，不解密、不读内容。"""
    if os.path.isfile(_revoke_cache_path(chat_username, local_id)):
        return True
    from core import imgarchive
    if imgarchive.is_archived(chat_username, local_id):
        return True
    h = _resource_basehash(chat_username, local_id)
    if not h:
        return False
    if _dat_paths(h):
        return True
    d = _capture_dir()
    return bool(d and any(os.path.isfile(os.path.join(d, h + suffix))
                          for suffix in ('.jpg', '.png', '.jpeg', '.webp', '.gif',
                                         '_h.dat', '_b.dat', '.dat', '_t.dat')))


def get_msg_image(chat_username, local_id):
    """Choose the highest-resolution readable local candidate, without UI."""
    import io
    from PIL import Image
    initial, reason=_stored_image(chat_username,local_id)
    best=None; area=0
    def consider(data):
        nonlocal best, area
        if not data or len(data)>64*1024*1024:return
        try:
            with Image.open(io.BytesIO(data)) as im:
                im.load(); score=im.width*im.height
                mime=Image.MIME.get(im.format)
            if score>area and mime in ('image/jpeg','image/png','image/gif','image/webp'):
                best=(data,mime);area=score
        except Exception:pass
    consider(initial)
    hashes={_effective_basehash(chat_username,local_id), _msg_img_md5(chat_username,local_id)}
    key=img_key(); paths=[]
    for h in hashes:
        if not h:continue
        # Full image before the tiny WeChat thumbnail. A thumb that arrives
        # first must not win just because it decoded.
        found=_dat_paths(h)
        found.sort(key=lambda p: (_is_thumb_path(p), -os.path.getsize(p) if os.path.isfile(p) else 0))
        paths.extend(found)
        d=_capture_dir()
        if d:
            for suffix in ('.jpg','.png','.jpeg','.webp','.gif','_h.dat','_b.dat','.dat','_t.dat'):
                path=os.path.join(d,h+suffix)
                if os.path.isfile(path):paths.append(path)
    for path in list(dict.fromkeys(paths))[:24]:
        try:
            if os.path.getsize(path)>64*1024*1024:continue
            with open(path,'rb') as stream:data=stream.read()
            consider(decrypt_dat(data,key) if path.endswith('.dat') and key else
                     None if path.endswith('.dat') else data)
        except (OSError,ValueError,TypeError):pass
    return best or (None,reason if not initial else 'decode-failed')


if __name__ == "__main__":
    print("img_key:", (img_key() or "无")[:6], "…" if img_key() else "")
