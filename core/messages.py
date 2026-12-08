"""消息与会话读取，含 zstd 解压、群前缀、类型映射、引用解析。"""
import hashlib
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET

import zstandard

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import config  # noqa: E402
from core import db  # noqa: E402
from core import msgclass  # noqa: E402
from core import msgrich  # noqa: E402

_ncache = {"t": 0, "m": {}}

# 撤回原文恢复：靠"两次轮询间快照对比"——某条真实消息本来在，下一轮消失了
# 且同时出现撤回系统消息 → 那条消失的就是被撤回的原文。比"按时间就近猜"可靠得多，
# 不会把"滚出 limit 窗口的老消息"误判成撤回。
# _LASTSEEN: chat -> {sid: {content, sender_name, time}}  上轮见过的真实消息(持久化)
# _REVOKED : chat -> {revoke_sid: original_content}        已定案的撤回原文(稳定，持久化)
_LASTSEEN = {}
_REVOKED = {}
_CACHE_MAX = 600
_REVOKE_NAME_RE = re.compile(r'["“](.+?)["”]\s*撤回')

_cache_loaded = False
_cache_saved_at = 0


def _cache_file():
    return os.path.join(config.account_dir(), "msgcache.json")


def _load_cache():
    global _cache_loaded
    if _cache_loaded:
        return
    _cache_loaded = True
    try:
        d = json.load(open(_cache_file(), encoding="utf-8"))
        for ch, msgs in d.get("seen", {}).items():
            _LASTSEEN[ch] = {int(s): v for s, v in msgs.items()}
        for ch, rv in d.get("revoked", {}).items():
            _REVOKED[ch] = {int(s): v for s, v in rv.items()}
    except Exception:  # noqa: BLE001
        pass


def _save_cache(force=False):
    global _cache_saved_at
    now = time.time()
    if not force and now - _cache_saved_at < 12:
        return
    _cache_saved_at = now
    try:
        os.makedirs(config.account_dir(), exist_ok=True)
        json.dump({"seen": _LASTSEEN, "revoked": _REVOKED},
                  open(_cache_file(), "w", encoding="utf-8"), ensure_ascii=False)
    except Exception:  # noqa: BLE001
        pass


def _resolve_revokes(chat, out):
    """给本批撤回消息补上原文。就地修改 out。

    关键：微信撤回是"就地改写同一行"——server_id 不变，local_type 1→10000，
    内容被换成撤回系统消息。所以只要之前快照过这条(按 server_id)，就有原文。
    """
    _load_cache()
    snap = _LASTSEEN.setdefault(chat, {})
    revoked = _REVOKED.setdefault(chat, {})
    changed = False
    for m in out:
        sid = m.get("server_id")
        if not sid:
            continue
        if m.get("revoke"):
            rec = revoked.get(sid)
            if rec is None:
                prev = snap.get(sid)          # 同一行撤回前的快照(含类型/local_id)
                if prev and (prev.get("content") or prev.get("type") in (3, 43, 34, 47)):
                    rec = {"content": prev.get("content"), "type": prev.get("type"),
                           "local_id": prev.get("local_id"),
                           "img_hash": prev.get("img_hash"),   # 预存的图片文件hash(撤回后DB映射被清仍可定位)
                           "emoji_url": prev.get("emoji_url")}
                    revoked[sid] = rec
                    changed = True
                else:
                    # 无快照(可能是我们没见过原消息的历史撤回)：探测本地是否还留着该图 .dat，
                    # 留着就说明撤回的是图片、且仍能解密显示。查过就缓存(含"不是图")避免重复探测。
                    lid = m.get("local_id")
                    is_img = False
                    if lid:
                        try:
                            from core import imgdec
                            is_img = imgdec.is_image_msg(chat, lid)
                        except Exception:  # noqa: BLE001
                            is_img = False
                    rec = {"content": None, "type": 3 if is_img else 0, "local_id": lid}
                    revoked[sid] = rec
                    changed = True
            if rec is not None:
                # 兼容旧缓存(存的是纯文本字符串)
                if not isinstance(rec, dict):
                    rec = {"content": rec, "type": 1}
                t = rec.get("type")
                lid = rec.get("local_id") or m.get("local_id")
                if t == 3:                    # 撤回的是图片：本地 .dat 多半还在，仍可解密显示
                    m["revoke_image"] = True
                    m["revoke_local_id"] = lid
                    m["revoke_original"] = "[图片]"
                elif t == 43:                 # 撤回的是视频
                    m["revoke_video"] = True
                    m["revoke_local_id"] = lid
                    m["revoke_original"] = "[视频]"
                elif t == 47:                 # 撤回的是表情:cdnurl 是微信图床明文,页面直接显示
                    m["revoke_emoji_url"] = rec.get("emoji_url") or ""
                    m["revoke_original"] = "[表情]"
                elif rec.get("content"):      # 撤回的是文字
                    m["content"] = m["content"] + "：" + rec["content"]
                    m["revoke_original"] = rec["content"]
        else:                                  # 真实消息：记进快照，供之后被撤回时取原文/媒体
            con = m.get("content")
            t = m.get("type")
            if (con and not str(con).startswith("[")) or t in (3, 43, 34, 47):
                snap[sid] = {"content": con, "type": t, "local_id": m.get("local_id"),
                             "sender_name": m.get("sender_name"),
                             "time": m.get("create_time") or 0}
                if t == 47 and m.get("emoji_url"):     # 表情的 cdnurl 在撤回后就取不到了,先存下来
                    snap[sid]["emoji_url"] = m["emoji_url"]
                changed = True
                # 图片且够新(撤回窗口~2分钟)：每轮都用 upgrade 缓存——微信下清晰 _b.dat 需~1秒，
                # 首轮可能只缓存到缩略图，后续轮次一旦 _b.dat 就位就升级成清晰版。撤回后微信会
                # 删掉资源映射(hash查不到)，所以必须在撤回前把清晰版缓存下来。
                if (t == 3 and m.get("local_id")
                        and (m.get("create_time") or 0) > time.time() - 300):
                    try:
                        from core import imgdec
                        # 预存图片文件hash:撤回会清掉DB里的资源映射(事后 _resource_basehash 返回None),
                        # 先记下hash,晚到的.dat(下载慢~1s)在撤回后仍能按hash定位、解密显示。
                        if not snap[sid].get("img_hash"):
                            h = imgdec._resource_basehash(chat, m["local_id"])
                            if h:
                                snap[sid]["img_hash"] = h
                        cp = imgdec._revoke_cache_path(chat, m["local_id"])
                        # 已缓存且已是清晰版就不再重复解密；否则尝试升级
                        need = True
                        if os.path.exists(cp):
                            try:
                                need = imgdec._looks_thumb(open(cp, "rb").read())
                            except Exception:  # noqa: BLE001
                                need = False
                        if need:
                            imgdec.cache_image(chat, m["local_id"], upgrade=True)
                    except Exception:  # noqa: BLE001
                        pass

    if len(snap) > _CACHE_MAX:
        for sid in sorted(snap, key=lambda s: snap[s]["time"])[:len(snap) - _CACHE_MAX]:
            del snap[sid]
    if len(revoked) > _CACHE_MAX:
        for sid in list(revoked)[:len(revoked) - _CACHE_MAX]:
            del revoked[sid]
    if changed:
        _save_cache()


def revoked_img_hash(chat, local_id):
    """取某条(常为已撤回)图片消息在撤回前预存的本地文件hash。
    撤回后微信清掉 DB 资源映射→_resource_basehash 返回 None,靠这个兜底定位 .dat/temp。"""
    _load_cache()
    for store in (_REVOKED.get(chat, {}), _LASTSEEN.get(chat, {})):
        for rec in store.values():
            if isinstance(rec, dict) and rec.get("local_id") == local_id and rec.get("img_hash"):
                return rec["img_hash"]
    return None


def _contact_names():
    """联系人 wxid->显示名（缓存 30s）。"""
    now = time.time()
    if now - _ncache["t"] < 30 and _ncache["m"]:
        return _ncache["m"]
    m = {}
    try:
        from core import contacts
        for u, info in contacts.all_names().items():
            m[u] = info["name"]
    except Exception:  # noqa: BLE001
        pass
    _ncache["t"] = now
    _ncache["m"] = m
    return m

_ZDCTX = zstandard.ZstdDecompressor()

TYPE_NAMES = {
    1: "文本", 3: "图片", 34: "语音", 42: "名片", 43: "视频",
    47: "表情", 48: "位置", 49: "链接/文件/引用", 50: "通话", 10000: "系统", 10002: "撤回",
}


def msg_table(username):
    return "Msg_" + hashlib.md5(username.encode("utf-8")).hexdigest()


def _decompress(val, ct_flag):
    """按需 zstd 解压，返回 str。"""
    if val is None:
        return ""
    if ct_flag == 4:
        raw = val if isinstance(val, (bytes, bytearray)) else str(val).encode("latin1")
        try:
            return _ZDCTX.decompress(raw).decode("utf-8", "ignore")
        except zstandard.ZstdError:
            # 有时不带完整帧，用流式
            try:
                return _ZDCTX.decompressobj().decompress(raw).decode("utf-8", "ignore")
            except Exception:  # noqa: BLE001
                return ""
    if isinstance(val, (bytes, bytearray)):
        return val.decode("utf-8", "ignore")
    return str(val)


def _name2id_map(con):
    """rowid -> user_name。"""
    m = {}
    if db.table_exists(con, "Name2Id"):
        for r in con.execute("SELECT rowid, user_name FROM Name2Id").fetchall():
            m[r[0]] = r[1]
    return m


GROUP_PREFIX_RE = re.compile(r"^(wxid_[0-9a-zA-Z]+|[0-9a-zA-Z_@.-]+):\n", re.S)


def _split_group_sender(content):
    """群消息 message_content 形如 'wxid:\\n正文'，拆出 (sender_wxid, body)。"""
    m = GROUP_PREFIX_RE.match(content or "")
    if m:
        return m.group(1), content[m.end():]
    return None, content


def _parse_refer(content):
    """type=49 引用消息，解析 refermsg。返回 (title, refer_dict|None)。"""
    try:
        root = ET.fromstring(content)
    except ET.ParseError:
        return None, None
    appmsg = root if root.tag == 'appmsg' else root.find(".//appmsg")
    if appmsg is None:
        return None, None
    title = appmsg.findtext("title")
    refer = appmsg.find(".//refermsg")
    refer_d = None
    if refer is not None:
        rtype = refer.findtext("type")
        rc = refer.findtext("content") or ""
        _, rc = _split_group_sender(rc)            # 去掉 wxid:\n 前缀
        rc = _media_placeholder(rtype, rc)
        chatusr = (refer.findtext("chatusr") or "").strip()
        fromusr = (refer.findtext("fromusr") or "").strip()
        refer_d = {
            "displayname": refer.findtext("displayname"),
            "content": rc,
            "type": rtype,
            "chatusr": chatusr or fromusr,   # 私聊里 chatusr 常为空，作者在 fromusr
            "fromusr": fromusr,
            "svrid": (refer.findtext("svrid") or "").strip(),   # 被引用消息的 server_id(找原图用)
        }
    return title, refer_d


def _parse_appmsg(content):
    """type=49 里的公众号/链接/卡片：取 title/des/url，或图文推送的多篇文章。
    返回 dict 或 None(引用消息除外，那个走 _parse_refer)。"""
    try:
        root = ET.fromstring(content)
    except ET.ParseError:
        return None
    appmsg = root if root.tag in ('appmsg', 'mmreader') else root.find(".//appmsg")
    if appmsg is None or appmsg.find(".//refermsg") is not None:
        return None
    title = (appmsg.findtext("title") or "").strip()
    des = (appmsg.findtext("des") or "").strip()
    url = (appmsg.findtext("url") or "").strip()
    articles = []
    seen_articles = set()
    reader = appmsg if appmsg.tag == 'mmreader' else appmsg.find('.//mmreader')
    for it in (reader.findall('./category/*') if reader is not None else []):
        if it.tag not in ('item', 'newitem'):
            continue
        t = (it.findtext("title") or "").strip()
        u = (it.findtext("url") or "").strip()
        if t:
            from urllib.parse import urlsplit
            try:
                link = urlsplit(u)
                identity = (t, link.netloc, link.path)
            except ValueError:
                identity = (t, u)
            if identity in seen_articles:
                continue
            seen_articles.add(identity)
            articles.append({"title": t, "url": u, "digest": (it.findtext("digest") or "").strip()})
    if not (title or des or articles):
        return None
    if articles and not title:
        title, url = articles[0]['title'], articles[0]['url']
    if not des and articles:                       # 微信团队「安全提醒」这类卡片:正文在文章摘要里
        des = articles[0].get("digest") or ""
    if not url and articles:
        url = articles[0]["url"]
    return {"title": title, "des": des, "url": url, "articles": articles}


_REFER_TYPE = {"3": "[图片]", "34": "[语音]", "42": "[名片]", "43": "[视频]",
               "47": "[表情]", "48": "[位置]", "49": "[链接/文件]", "62": "[小视频]"}


_VOICELEN_RE = re.compile(r'voicelength="(\d+)"')
_PLAYLEN_RE = re.compile(r'playlength="(\d+)"')


def _voice_label(content):
    m = _VOICELEN_RE.search(content or "")
    if m:
        sec = max(1, round(int(m.group(1)) / 1000))
        return f'[语音 {sec}"]'
    return "[语音]"


def _video_label(content):
    m = _PLAYLEN_RE.search(content or "")
    if m and m.group(1) != "0":
        return f'[视频 {m.group(1)}"]'
    return "[视频]"


_VOIP_MSG_RE = re.compile(r"<msg>\s*(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?\s*</msg>", re.S)
_VOIP_ROOM_RE = re.compile(r"<room_type>\s*(\d+)\s*</room_type>")


def _voip_label(content):
    """通话记录(type 50):<voipmsg><VoIPBubbleMsg><msg>通话时长 00:39</msg><room_type>1</room_type>…
    → 「[语音通话] 通话时长 00:39」「[语音通话] 未应答」。room_type 1 = 语音(实测),其他值没见过,统称「通话」。"""
    c = content or ""
    m = _VOIP_MSG_RE.search(c)
    text = (m.group(1).strip() if m else "")[:40]
    room = _VOIP_ROOM_RE.search(c)
    kind = "语音通话" if (room and room.group(1) == "1") else "通话"
    return f"[{kind}] {text}".strip()


_EMOJI_URL_RE = re.compile(r'cdnurl\s*=\s*"([^"]+)"')


def _emoji_url(content):
    """表情(type 47)的 cdnurl 是微信图床上的明文 GIF/图片,页面可直接显示。"""
    m = _EMOJI_URL_RE.search(content or "")
    if not m:
        return ""
    url = m.group(1).replace("&amp;", "&").strip()
    return url if url.startswith(("http://", "https://")) else ""


def _media_placeholder(rtype, content):
    """把媒体类的内容(常是 XML)换成占位符；纯文本原样返回。"""
    c = content or ""
    if rtype == "50" or "<voipmsg" in c:
        return _voip_label(c)
    if rtype == "34":
        return _voice_label(c)
    if rtype == "43":
        return _video_label(c)
    if rtype in _REFER_TYPE:
        return _REFER_TYPE[rtype]
    if "<videomsg" in c or "cdnvideourl" in c:
        return _video_label(c)
    if "<img " in c or "cdnthumburl" in c or "aeskey" in c and "<msg" in c:
        return "[图片]"
    if "<voicemsg" in c or "voicelength" in c:
        return _voice_label(c)
    if "<emoji " in c:
        return "[表情]"
    if "<sysmsg" in c or "revokemsg" in c:
        return "[系统消息]"
    if c.lstrip().startswith("<"):          # 任何残留 XML 都别直接显示
        return "[消息]"
    return c


def _parse_sysmsg(content):
    """系统消息：撤回等，返回友好文本或 None。"""
    if not content or "sysmsg" not in content and "revokemsg" not in content:
        return None
    if "revokemsg" in content:
        m = re.search(r"<replacemsg><!\[CDATA\[(.*?)\]\]></replacemsg>", content, re.S)
        if m:
            return m.group(1).strip()
        m = re.search(r"<(?:replacemsg|content)>(.*?)</(?:replacemsg|content)>",
                      content, re.S)
        if m:
            return m.group(1).replace("<![CDATA[", "").replace("]]>", "").strip()
        return "对方撤回了一条消息"
    return None


_AT_RE = re.compile(r"<atuserlist>(.*?)</atuserlist>", re.S)


def _parse_atlist(source_xml):
    """从消息 source XML 解析 @ 的 wxid 列表。"""
    if not source_xml:
        return []
    m = _AT_RE.search(source_xml)
    if not m:
        return []
    raw = m.group(1).replace("<![CDATA[", "").replace("]]>", "")
    return [w.strip() for w in re.split(r"[,;，、\s]+", raw) if w.strip()]


def get_messages(username, limit=50, before=None):
    """返回某会话最近消息（时间正序）。普通聊天在 message 库，公众号/服务号在 biz 库。"""
    table = msg_table(username)
    con = db.connect("message")
    if not db.table_exists(con, table):        # 普通库没有→找公众号(biz)库
        try:
            con.close()
        except Exception:  # noqa: BLE001
            pass
        con = None
        try:
            bcon = db.connect("biz_message")
            if db.table_exists(bcon, table):
                con = bcon
            else:
                bcon.close()
        except Exception:  # noqa: BLE001
            pass
        if con is None:
            return []
    try:
        if not db.table_exists(con, table):
            return []
        cols = set(db.columns(con, table))
        id2name = _name2id_map(con)
        is_group = username.endswith("@chatroom")
        me = config.wxid()
        names = dict(_contact_names())
        if is_group:
            try:
                from core import contacts
                for mem in contacts.group_members(username):
                    if mem.get("name"):
                        names[mem["wxid"]] = mem["name"]
            except Exception:  # noqa: BLE001
                pass

        ct_col = "WCDB_CT_message_content" if "WCDB_CT_message_content" in cols else None
        sct_col = "WCDB_CT_source" if "WCDB_CT_source" in cols else None
        sel = ["local_id", "server_id", "local_type", "real_sender_id",
               "create_time", "message_content", "source", "packed_info_data"]
        sel = [c for c in sel if c in cols]
        if ct_col:
            sel.append(ct_col)
        if sct_col:
            sel.append(sct_col)

        where = ""
        params = [limit]
        if before:
            where = "WHERE create_time < ?"
            params = [before, limit]
        rows = con.execute(
            f"SELECT {','.join(sel)} FROM {table} {where} "
            f"ORDER BY create_time DESC LIMIT ?", params).fetchall()
    finally:
        con.close()

    out = []
    for r in rows:
        d = dict(r)
        ct = d.get(ct_col) if ct_col else None
        content = _decompress(d.get("message_content"), ct)
        real_type = (d.get("local_type") or 0) & 0xFFFF

        sender_wxid = id2name.get(d.get("real_sender_id"))
        body = content
        if is_group:
            gs, body = _split_group_sender(content)
            if gs:
                sender_wxid = gs

        is_self = (sender_wxid == me) if sender_wxid else False

        # @我 检测：source 里的 atuserlist 含自己
        src = _decompress(d.get("source"), d.get(sct_col) if sct_col else None)
        at_list = _parse_atlist(src)
        at_me = bool(me) and me in at_list
        at_all = any(a.endswith("@all") for a in at_list)

        item = {
            "local_id": d.get("local_id"),
            "server_id": d.get("server_id"),
            "type": real_type,
            "type_name": TYPE_NAMES.get(real_type, str(real_type)),
            "create_time": d.get("create_time"),
            "sender": sender_wxid,
            "sender_name": names.get(sender_wxid) or sender_wxid,
            "is_self": is_self,
            "content": body,
            "at_me": at_me,
            "at_all": at_all,
            "quote_me": False,
        }
        if real_type == 47:
            url = _emoji_url(body)
            if url:
                item["emoji_url"] = url
            item["content"] = "[表情]"
        if real_type == 48:
            loc = msgclass.parse_location(body)
            if loc:
                item["location"] = loc
                item["content"] = msgclass.location_text(loc)
        if real_type == 34:
            from core.voice_text import from_packed
            transcript = from_packed(d.get("packed_info_data"))
            if transcript:
                item["voice_transcript"] = transcript
                item["voice_transcript_source"] = "wechat_packed_v1"
        # 分类(稳定 slug + 中文名 + meta),供规则按类型匹配/展示徽章
        cat, cat_name, cat_meta = msgclass.classify(real_type, body)
        item["category"] = cat
        item["category_name"] = cat_name
        if cat_meta:
            item["meta"] = cat_meta
        if real_type == 1 and '<mmreader' in body:
            art = _parse_appmsg(body)
            if art:
                item['article'] = art
                item['content'] = '｜'.join(a['title'] for a in art['articles']) or art['title']
                item['category'], item['category_name'] = 'link', '新闻图文'
        if real_type == 49:
            title, refer = _parse_refer(body)
            if refer:
                item["content"] = title or "[引用]"
                item["refer"] = refer
                # 引用我：被引用消息的发送者是自己
                if me and refer.get("chatusr") == me:
                    item["quote_me"] = True
            else:
                art = _parse_appmsg(body)          # 公众号图文/卡片
                if art:
                    item["article"] = art
                    if art["articles"]:
                        item["content"] = "｜".join(a["title"] for a in art["articles"])
                    else:
                        item["content"] = art["title"] or art["des"] or "[链接/文件]"
                else:
                    item["content"] = title or "[链接/文件/小程序]"
        # 富消息:拍一拍/视频号/合并转发/商店表情/转账红包/系统模板通知
        rich = None
        if real_type == 49:
            at = msgrich.appmsg_type(body)
            if at == "62":
                rich = msgrich.parse_pat(body)
                if rich:
                    item["category"], item["category_name"] = "pat", "拍一拍"
            elif at in ("51", "63"):
                rich = msgrich.parse_finder(body)
            elif at == "19":
                rich = msgrich.parse_merged(body)
            elif at == "8":
                rich = msgrich.parse_store_emoji(body)
                if rich and rich.get("emoji_url"):
                    item["emoji_url"] = rich["emoji_url"]
            elif item.get("category") in ("transfer", "red_packet"):
                t = msgrich.pay_text(item["category"], cat_meta or {}, body)
                rich = {"text": t, "meta": {}} if t else None
            if rich and rich.get("text"):
                item["content"] = rich["text"]
                if rich.get("meta"):
                    item["meta"] = {**(item.get("meta") or {}), **rich["meta"]}
        elif real_type == 10000:
            rich = msgrich.parse_sysmsg_template(body)
            if rich:
                item["content"] = rich["text"]
                item["type_name"] = "系统"
                item["meta"] = rich["meta"]
        # 撤回等系统消息 → 友好文本
        sysmsg = None if rich else _parse_sysmsg(body)
        if sysmsg:
            item["content"] = sysmsg
            item["type_name"] = "系统"
            item["revoke"] = True
        # 兜底：内容仍是媒体/系统 XML → 占位符（视频/名片/小视频等）
        elif not rich and item["content"] and item["content"].lstrip().startswith("<"):
            item["content"] = _media_placeholder(str(real_type), item["content"])
        out.append(item)

    out.reverse()  # 时间正序
    # 快照对比：记录本批、并给撤回消息补上原文(靠"消失检测"，可靠)
    _resolve_revokes(username, out)
    return out


def list_sessions(limit=200):
    """会话列表（session.db SessionTable），按最近排序。"""
    con = db.connect("session")
    try:
        if not db.table_exists(con, "SessionTable"):
            return []
        cols = set(db.columns(con, "SessionTable"))
        want = ["username", "type", "unread_count", "summary", "last_timestamp",
                "sort_timestamp", "last_msg_type", "last_sender_display_name",
                "is_hidden"]
        sel = [c for c in want if c in cols]
        order = "sort_timestamp" if "sort_timestamp" in cols else "last_timestamp"
        rows = [dict(r) for r in con.execute(
            f"SELECT {','.join(sel)} FROM SessionTable "
            f"ORDER BY {order} DESC LIMIT ?", (limit,)).fetchall()]
    finally:
        con.close()

    pinned = _pinned_set()
    out = []
    for r in rows:
        u = r.get("username") or ""
        if r.get("is_hidden"):
            continue
        out.append({
            "username": u,
            "is_group": u.endswith("@chatroom"),
            "summary": r.get("summary"),
            "last_timestamp": r.get("last_timestamp") or r.get("sort_timestamp"),
            "unread": r.get("unread_count") or 0,
            "pinned": u in pinned,
        })
    return out


PIN_FLAG = 1 << 11      # contact.flag 的第 11 位:置顶聊天(个人/群);公众号/服务号还要看下面的订阅/服务区分


def _pb_varint_fields(buf):
    """极简 protobuf 解析:只取顶层 varint 字段 {字段号: 值}(其余类型跳过)。"""
    out, i, n = {}, 0, len(buf or b"")
    try:
        while i < n:
            key = shift = 0
            while True:
                x = buf[i]; i += 1
                key |= (x & 0x7F) << shift; shift += 7
                if not x & 0x80:
                    break
            field, wt = key >> 3, key & 7
            if wt == 0:
                val = shift = 0
                while True:
                    x = buf[i]; i += 1
                    val |= (x & 0x7F) << shift; shift += 7
                    if not x & 0x80:
                        break
                out[field] = val
            elif wt == 2:
                ln = shift = 0
                while True:
                    x = buf[i]; i += 1
                    ln |= (x & 0x7F) << shift; shift += 7
                    if not x & 0x80:
                        break
                i += ln
            elif wt == 5:
                i += 4
            elif wt == 1:
                i += 8
            else:
                break
    except IndexError:
        pass
    return out


def _pinned_set():
    """微信里被置顶的会话 username 集合。置顶不在 session.db:个人/群看 contact.flag 第 11 位;
    公众号/服务号同样有这一位,但订阅号(extra_buffer 字段 13 != 1)带这一位并不是置顶,只有服务号才是。
    用 辛巴 对照微信界面核过:置顶共 17 个(界面上 5 个有未读 + 折叠的「12 个置顶聊天」),
    按这条规则正好 17 个,夏以昼、老婆、欢乐分享一家亲、吴子阳 … 一一对上;Amoy大号等 3 个订阅号被正确排除。"""
    try:
        con = db.connect("contact")
    except Exception:       # noqa: BLE001
        return set()
    try:
        out = set()
        for u, eb in con.execute(
                "SELECT username, extra_buffer FROM contact WHERE (flag & ?) != 0", (PIN_FLAG,)):
            if u.startswith("gh_") and _pb_varint_fields(eb).get(13) != 1:
                continue
            out.add(u)
        return out
    except Exception:       # noqa: BLE001
        return set()
    finally:
        con.close()


if __name__ == "__main__":
    import json
    ss = list_sessions()
    print(f"会话 {len(ss)} 个，示例：")
    print(json.dumps(ss[:8], ensure_ascii=False, indent=2))
    if ss:
        target = ss[0]["username"]
        msgs = get_messages(target, limit=10)
        print(f"\n会话「{target}」最近 {len(msgs)} 条：")
        print(json.dumps(msgs, ensure_ascii=False, indent=2))
