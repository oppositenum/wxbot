"""On-demand Moments image reading for comment generation.

Image download URLs and their keys live only in the encrypted sns.db timeline XML.
They are read transiently here to fetch and describe a picture, and are NEVER
persisted into the feed cache or returned to any client (see moments.parse_feed,
which deliberately drops them). Nothing here runs at sync/parse time: download and
the vision model are touched only while a reply to a picture post is being drafted.
"""
import hashlib
import io
import ipaddress
import json
import re
import threading
from pathlib import Path
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

from core import account_session as sessions, moments as m, llm
from core.media_read import VISION_PROMPT

MAX_IMAGE_BYTES = m.MAX_IMAGE_BYTES
_TIMEOUT = 20
_UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
       '(KHTML, like Gecko) Chrome/124.0 Safari/537.36')
# Tencent image/moments CDN only; anything else (private hosts, IP literals,
# the test's 127.0.0.1) is refused to avoid SSRF via attacker-controlled feed XML.
_ALLOWED_HOST = re.compile(r'(?:^|\.)(?:qpic\.cn|qlogo\.cn|weixin\.qq\.com)$', re.I)
_IMAGE_MEDIA_TYPES = {'2'}  # SNS media type 2 = image (type 6 = video)

_desc_cache = {}
_cache_lock = threading.Lock()
_CACHE_MAX = 512


def _host_ok(url):
    try:
        parts = urllib.parse.urlsplit(url)
    except (ValueError, AttributeError):
        return False
    if parts.scheme not in ('http', 'https') or not parts.hostname:
        return False
    host = parts.hostname
    try:
        ipaddress.ip_address(host)
        return False  # never talk to a raw IP
    except ValueError:
        pass
    return bool(_ALLOWED_HOST.search(host))


class _GuardedRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _host_ok(newurl):
            raise urllib.error.HTTPError(newurl, code, 'blocked redirect host', headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_opener = urllib.request.build_opener(_GuardedRedirect())


def _num(v):
    try:
        return int(float(v or 0))
    except (TypeError, ValueError):
        return 0


def image_sources(xml_str):
    """Extract image download descriptors from raw timeline XML. Internal only."""
    out = []
    try:
        root = ET.fromstring(xml_str)
    except ET.ParseError:
        return out
    t = root.find('TimelineObject')
    if t is None:
        return out
    for media in t.findall('./ContentObject/mediaList/media')[:20]:
        if (media.findtext('type') or '').strip() not in _IMAGE_MEDIA_TYPES:
            continue
        mid = (media.findtext('id') or '').strip()[:100]
        # Prefer the full image; fall back to the thumbnail for a cheaper read.
        for tag in ('url', 'thumb'):
            node = media.find(tag)
            if node is None or not (node.text or '').strip():
                continue
            url = node.text.strip()
            if not _host_ok(url):
                continue
            # Encrypted feeds carry a per-media token/enc_idx; without the token the
            # CDN answers 400, so they must ride along on the download request.
            sz = media.find('size')
            out.append(dict(id=mid or url, url=url,
                            w=_num(sz.get('width') if sz is not None else 0),
                            h=_num(sz.get('height') if sz is not None else 0),
                            key=(node.get('key') or '').strip(),
                            token=(node.get('token') or '').strip(),
                            idx=(node.get('enc_idx') or '').strip()))
            break
    return out


def _valid_image(data):
    try:
        from PIL import Image
        with Image.open(io.BytesIO(data)) as im:
            im.load()
            mime = Image.MIME.get(im.format)
        if mime in ('image/jpeg', 'image/png', 'image/gif', 'image/webp'):
            return mime
    except Exception:
        pass
    return None


def _sns_decrypt(data, source):
    """Decrypt an encrypted SNS payload (x-Enc:1) → (bytes, mime) or (None, None).

    Encrypted moments media are a keystream XOR (NOT AES), per kanxue "微信4.0朋友圈
    媒体解密全解析". The keystream comes from WeChat's own `WxIsaac64`, which is a
    *non-standard* ISAAC-64: it is seeded from a decimal STRING via an undisclosed
    transform, and is NOT bit-compatible with the reference / rand_isaac ISAAC-64
    (verified against WeChat's shipped wasm_video_decode.wasm: seed "0" yields
    0x9d39247e33776d41, which no correct stock ISAAC-64 produces).

    Concretely, reproducing decryption here was NOT achieved:
      * Seeding WeChat's real WASM with this media's url `key` decimal does not
        decrypt its ciphertext (no JPEG magic, md5 mismatch); candidate seeds
        (key, md5, media id, tokens) all fail too.
      * The encrypted length (e.g. 148952B) exceeds the declared plaintext
        totalSize (147782B), which is inconsistent with a pure 1:1 stream XOR —
        so the on-CDN format and/or the per-image seed derivation differ from the
        documented 视频号 (Channels) scheme and need more reverse-engineering.

    Until that is resolved, an encrypted image degrades to "unread" rather than
    feeding garbage to the vision model. Plaintext feeds (key="0", no x-Enc) are
    the common case and already work end-to-end.
    """
    return None, None


_cache_index = {}       # 缓存文件路径 -> (mtime, (w,h), 明文长度);只增量解密新文件
_index_lock = threading.Lock()


def _wechat_cache_root():
    import config
    from pathlib import Path
    base = config.db_storage_dir()
    return Path(base).parent / 'cache' if base else None


def _decode_cached(raw, key):
    """V2 缓存文件 → 干净的图片字节或 None。

    朋友圈大图是「1KB AES 头 + 其余整段单字节 XOR」。聊天图用的「尾字节 ^ 0xD9」推 XOR 字节在这里
    不成立(文件末尾不一定是 FFD9),所以先照老办法解,解出来坏了就把 256 个 XOR 字节都试一遍,
    先用 PIL 严格解码筛(会放过几个假阳性),再用 ffmpeg 零报错确认。"""
    from core import imgdec
    from PIL import Image
    import subprocess
    out = imgdec.decrypt_dat(raw, key)
    if out and _clean(out):
        return out
    if raw[:6] != imgdec.SIG:
        return None
    from Crypto.Cipher import AES
    aes = int.from_bytes(raw[6:10], 'little')
    body = raw[15:]
    n = (aes // 16 + 1) * 16
    if aes <= 0 or n > len(body):
        return None
    try:
        head = AES.new(imgdec._key_bytes(key), AES.MODE_ECB).decrypt(body[:n])[:aes]
    except (ValueError, TypeError):
        return None
    rest = body[n:]
    for k in range(256):
        cand = head + bytes(b ^ k for b in rest)
        try:
            with Image.open(io.BytesIO(cand)) as im:
                im.load()
        except Exception:       # noqa: BLE001
            continue
        if _clean(cand):
            return cand
    return None


def _clean(data):
    """ffmpeg 解码零报错才算干净(PIL 对损坏的 JPEG 太宽容)。"""
    import subprocess
    try:
        r = subprocess.run(['ffmpeg', '-v', 'error', '-i', 'pipe:0', '-f', 'null', '-'],
                           input=data, capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0 and not r.stderr


def from_wechat_cache(source):
    """从微信自己的磁盘缓存取朋友圈大图 → (bytes, mime) 或 None。

    4.1.13 起朋友圈图片在 CDN 上是加密的(x-Enc:1),自己下载解不开;但微信一显示就会把它
    解好存成 cache/<年-月>/Sns/Img/xx/<hash>(V2 .dat 格式,和聊天图同一把密钥)。文件名的 hash
    算法没逆出来,所以按「解密后图片的宽高 ≈ 动态里写的宽高(允许差 2 像素)」找;同尺寸有多张不同图时拿不准,
    宁可返回 None 也不猜(避免把别人的图当成这条动态的)。"""
    w, h = source.get('w') or 0, source.get('h') or 0
    root = _wechat_cache_root()
    if not (w and h and root and root.is_dir()):
        return None
    from core import imgdec
    key = imgdec.img_key()
    if not key:
        return None
    hits = {}
    with _index_lock:
        for p in root.glob('*/Sns/Img/*/*'):
            sp = str(p)
            try:
                mt = p.stat().st_mtime
            except OSError:
                continue
            ent = _cache_index.get(sp)
            if ent is None or ent[0] != mt:
                dims, n = (0, 0), 0
                try:
                    out = imgdec.decrypt_dat(p.read_bytes(), key)
                    if out:
                        from PIL import Image
                        with Image.open(io.BytesIO(out)) as im:
                            dims, n = im.size, len(out)
                except Exception:       # noqa: BLE001
                    pass
                ent = _cache_index[sp] = (mt, dims, n)
            if ent[2] and abs(ent[1][0] - w) <= 2 and abs(ent[1][1] - h) <= 2:   # 动态里写的宽高常和实际差 1 像素
                hits[sp] = ent
    if not hits:
        return None
    bodies = {}
    for sp in hits:
        try:
            out = _decode_cached(Path(sp).read_bytes(), key)
        except Exception:       # noqa: BLE001
            continue
        if out:
            bodies[hashlib.md5(out).hexdigest()] = out
    if len(bodies) != 1:
        return None
    data = next(iter(bodies.values()))
    mime = _valid_image(data)
    return (data, mime) if mime and len(data) <= MAX_IMAGE_BYTES else None


def fetch_image(source):
    """Download and (if needed) decrypt one image descriptor → (bytes, mime) or None。
    CDN 下载/解密不了(加密图)时,退到微信自己的磁盘缓存。"""
    got = _fetch_cdn(source)
    return got or from_wechat_cache(source)


def _fetch_cdn(source):
    url = source.get('url', '')
    if not _host_ok(url):
        return None
    # Encrypted feeds require the token (and enc_idx) as query params or the CDN 400s.
    token = source.get('token', '')
    if token:
        sep = '&' if '?' in url else '?'
        url = '%s%stoken=%s&idx=%s' % (url, sep, urllib.parse.quote(token, safe=''),
                                       source.get('idx') or '1')
    req = urllib.request.Request(url, headers={'User-Agent': _UA})
    try:
        with _opener.open(req, timeout=_TIMEOUT) as resp:
            data = resp.read(MAX_IMAGE_BYTES + 1)
            headers = getattr(resp, 'headers', None)
            encrypted = bool(headers) and str(headers.get('x-Enc', '')).strip() == '1'
    except Exception:
        return None
    if not data or len(data) > MAX_IMAGE_BYTES:
        return None
    if not encrypted:
        mime = _valid_image(data)
        if mime:
            return data, mime
    data, mime = _sns_decrypt(data, source)
    if mime:
        return data, mime
    return None


def _unfence(text):
    """Strip an optional ```json ... ``` code fence the vision model may wrap around JSON."""
    body = text.strip()
    if body.startswith('```'):
        body = body.strip('`')
        body = body.split('\n', 1)[1] if '\n' in body else body
        if body.lstrip().lower().startswith('json'):
            body = body.lstrip()[4:]
    return body.strip()


def _describe(data, mime, cfg):
    try:
        text = llm.describe_image(data, media_type=mime, prompt=VISION_PROMPT, cfg=cfg, strict=True)
    except Exception:
        return None
    if not isinstance(text, str) or not text.strip():
        return None
    try:
        payload = json.loads(_unfence(text))
    except (ValueError, TypeError):
        return None
    if not isinstance(payload, dict) or payload.get('status') != 'success':
        return None
    desc = payload.get('description')
    return desc.strip() if isinstance(desc, str) and desc.strip() else None


def describe_feed_images(feed_id, cfg=None, limit=2):
    """Return up to `limit` visual descriptions for a feed's pictures.

    Best-effort evidence: any download/decrypt/model failure yields fewer (or no)
    descriptions rather than an exception, so a comment can still be skipped
    honestly. Successful descriptions are cached per (account, feed, media).
    """
    cfg = cfg or llm.load_cfg()
    account = sessions.check()['account']
    try:
        xml_str = m.raw_content(feed_id)
    except Exception:
        return []
    if not xml_str:
        return []
    results = []
    for source in image_sources(xml_str)[:limit]:
        ckey = (account, str(feed_id), source['id'])
        with _cache_lock:
            cached = _desc_cache.get(ckey)
        if cached is not None:
            if cached:
                results.append(cached)
            continue
        fetched = fetch_image(source)
        desc = _describe(*fetched, cfg) if fetched else None
        with _cache_lock:
            if len(_desc_cache) >= _CACHE_MAX:
                _desc_cache.clear()
            _desc_cache[ckey] = desc or ''
        if desc:
            results.append(desc)
    return results
