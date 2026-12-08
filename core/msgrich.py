"""把几类「微信自己拼的富消息」解析成人和 AI 都读得懂的文字 + 结构化 meta。

拍一拍(appmsg 62)、系统模板通知(sysmsgtemplate:邀请入群/扫码入群/客服接替…)、视频号(appmsg 51 finderFeed)、
聊天记录合并转发(appmsg 19 recorditem)、表情商店表情(appmsg 8 emojiinfo)、转账/红包。
全部纯函数,解析失败返回空,不影响原有流程。
"""
import base64
import re
import xml.etree.ElementTree as ET


def _root(body):
    s = (body or "").strip()
    i = s.find("<")
    if i < 0:
        return None
    try:
        return ET.fromstring(s[i:])
    except ET.ParseError:
        return None


def _t(el, path):
    return ((el.findtext(path) if el is not None else "") or "").strip()


def appmsg_type(body):
    r = _root(body)
    a = r.find(".//appmsg") if r is not None else None
    return _t(a, "type") if a is not None else ""


# ---------- 拍一拍 ----------
def parse_pat(body):
    r = _root(body)
    a = r.find(".//appmsg") if r is not None else None
    if a is None or _t(a, "type") != "62":
        return None
    p = a.find("patinfo")
    meta = {}
    if p is not None:
        meta = {"from": _t(p, "fromusername"), "patted": _t(p, "pattedusername"),
                "chat": _t(p, "chatusername")}
    return {"text": _t(a, "title"), "meta": meta}


# ---------- 系统模板通知 ----------
def parse_sysmsg_template(body):
    """<sysmsg type="sysmsgtemplate">…$username$ 邀请 $names$ 加入群聊 → 渲染后的一句话 + 涉及成员。"""
    s = body or ""
    if 'type="sysmsgtemplate"' not in s:
        return None
    r = _root(s)
    if r is None:
        return None
    tpl = r.find(".//content_template")
    if tpl is None:
        return None
    text = _t(tpl, "template")
    if not text:
        return None
    members = []
    for link in tpl.findall(".//link"):
        name = link.get("name") or ""
        sep = _t(link, "separator") or "、"
        nicks = []
        plain = _t(link, "plain")
        if plain and not link.findall(".//member"):       # link_plain:直接是一段文字
            if name:
                text = text.replace(f"${name}$", plain)
            continue
        for mem in link.findall(".//member"):
            nick = _t(mem, "nickname") or _t(mem, "username")
            nicks.append(nick)
            members.append({"username": _t(mem, "username"), "nickname": _t(mem, "nickname")})
        if name:
            text = text.replace(f"${name}$", sep.join(n for n in nicks if n) or name)
    return {"text": re.sub(r"\s+", " ", text).strip(), "meta": {"members": members}}


# ---------- 视频号 ----------
def parse_finder(body):
    r = _root(body)
    a = r.find(".//appmsg") if r is not None else None
    f = a.find("finderFeed") if a is not None else None
    if f is None and a is not None and a.find("finderLive") is not None:     # 视频号直播(appmsg 63)
        lv = a.find("finderLive")
        status = {"1": "未开播", "2": "直播中", "3": "已结束"}.get(_t(lv, "liveStatus"), "")
        meta = {k: v for k, v in {"nickname": _t(lv, "nickname"), "desc": _t(lv, "desc"), "live": True,
                                  "status": status}.items() if v}
        who = meta.get("nickname") or "视频号"
        return {"text": f"[视频号直播] {who}" + (f"：{meta['desc'][:80]}" if meta.get("desc") else "")
                + (f"（{status}）" if status else ""), "meta": meta}
    if f is None:
        return None
    media = f.find("mediaList/media")
    meta = {"nickname": _t(f, "nickname"), "desc": _t(f, "desc"), "feed_type": _t(f, "feedType"),
            "object_id": _t(f, "objectId")}
    if media is not None:
        dur = _t(media, "videoPlayDuration")
        if dur.isdigit():
            meta["duration"] = int(dur)
        meta["cover"] = (_t(media, "coverUrl") or _t(media, "thumbUrl")).replace("<![CDATA[", "").replace("]]>", "")
    meta = {k: v for k, v in meta.items() if v not in ("", None)}
    who = meta.get("nickname") or "视频号"
    desc = meta.get("desc", "")
    text = f"[视频号] {who}" + (f"：{desc[:80]}" if desc else "")
    return {"text": text, "meta": meta}


# ---------- 聊天记录合并转发 ----------
_ITEM_KIND = {"1": "文字", "2": "图片", "3": "语音", "4": "视频", "5": "链接", "6": "位置", "8": "文件",
              "17": "聊天记录", "19": "小程序", "22": "视频号", "45": "表情"}


def parse_merged(body):
    r = _root(body)
    a = r.find(".//appmsg") if r is not None else None
    if a is None or _t(a, "type") != "19":
        return None
    rec = a.findtext("recorditem") or ""
    title = _t(a, "title") or "聊天记录"
    items = []
    try:
        ri = ET.fromstring(rec.strip())
        desc = _t(ri, "desc")
        for it in ri.findall(".//dataitem"):
            kind = it.get("datatype") or ""
            txt = _t(it, "datadesc") or _t(it, "datatitle") or f"[{_ITEM_KIND.get(kind, '其他')}]"
            if kind != "1" and not _t(it, "datadesc"):
                txt = f"[{_ITEM_KIND.get(kind, '其他')}]" + (f" {_t(it, 'datatitle')}" if _t(it, "datatitle") else "")
            items.append({"name": _t(it, "sourcename"), "time": _t(it, "sourcetime"), "text": txt[:300]})
    except ET.ParseError:
        desc = _t(a, "des")
    head = desc.replace("\n", " ")[:80] if desc else "；".join(f"{i['name']}：{i['text']}" for i in items[:2])[:80]
    text = f"[聊天记录] {title}" + (f"：{head}" if head else "") + (f"（共{len(items)}条）" if items else "")
    return {"text": text, "meta": {"title": title, "count": len(items), "items": items[:50]}}


# ---------- 表情商店表情(appmsg 8) ----------
def parse_store_emoji(body):
    r = _root(body)
    a = r.find(".//appmsg") if r is not None else None
    if a is None or _t(a, "type") != "8":
        return None
    att = a.find("appattach")
    md5 = _t(att, "emoticonmd5") if att is not None else ""
    url = ""
    raw = _t(att, "emojiinfo") if att is not None else ""
    if raw:
        try:
            for u in re.findall(rb"https?://[^\x00-\x20\x7f-\xff\"]+", base64.b64decode(raw + "=" * (-len(raw) % 4))):
                url = u.decode("ascii", "ignore").rstrip("*")
                break
        except Exception:  # noqa: BLE001
            pass
    return {"text": "[表情]", "meta": {"md5": md5}, "emoji_url": url}


# ---------- 转账 / 红包 ----------
def pay_text(cat, meta, body):
    """[转账] ￥520.00（收到转账）/ [红包] 恭喜发财。"""
    r = _root(body)
    a = r.find(".//appmsg") if r is not None else None
    if cat == "transfer":
        amt = meta.get("amount", "")
        des = _t(a, "des").split("。")[0] if a is not None else ""
        memo = _t(a, "wcpayinfo/pay_memo") if a is not None else ""
        return "[转账]" + (f" ￥{amt}" if amt else "") + (f"（{des}）" if des else "") + (f" 备注：{memo}" if memo else "")
    if cat == "red_packet":
        wish = (_t(a, "wcpayinfo/sendertitle") or _t(a, "wcpayinfo/receivertitle")) if a is not None else ""
        return "[红包]" + (f" {wish}" if wish else "")
    return ""
