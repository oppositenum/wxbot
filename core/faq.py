"""业务词库(固定话术 FAQ)。

给指定的客服会话/群用:对方消息命中某个词条的「问法/关键词」,就原样回这条的固定答案,
不走大模型——100% 可控、不会乱编。没命中时按设置回退(交给 AI 人设 / 发兜底话术 / 不回)。

存账号目录 faq.json:
  {"enabled_chats": ["wxid_x","123@chatroom"],   # 只有这些会话用词库
   "fallback": "ai" | "none" | "text",           # 没命中时:交给AI / 不回 / 发兜底话术
   "fallback_text": "这个我帮您记一下,稍后回复您。",
   "entries": [
     {"id":"f1","enabled":true,"match":"contains","triggers":["报价","多少钱","价格"],
      "answer":"我们标准版 X 元/年,企业版 Y 元/年,可免费试用 7 天。","note":"价格"}
   ]}
"""
import os
import re
import threading
import uuid

import config

FILE = "faq.json"
_lock = threading.RLock()

# 归一化:去空白和常见标点、转小写、全角转半角。中文按字面子串匹配,够用且可控。
_PUNCT = re.compile(r"[\s,.!?;:'\"()\[\]{}<>~`@#$%^&*_+=|\\/，。！？；：、（）【】「」《》·…—\-]+")


def _norm(s):
    s = (s or "").strip().lower()
    s = "".join(chr(ord(c) - 0xFEE0) if 0xFF01 <= ord(c) <= 0xFF5E else c for c in s)  # 全角→半角
    return _PUNCT.sub("", s)


def _path():
    return os.path.join(config.account_dir(), FILE)


DEFAULTS = {"enabled_chats": [], "fallback": "ai", "fallback_text": "", "entries": []}


def load():
    import json
    try:
        with open(_path(), encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        d = {}
    out = dict(DEFAULTS)
    if isinstance(d, dict):
        if isinstance(d.get("enabled_chats"), list):
            out["enabled_chats"] = [str(x) for x in d["enabled_chats"] if x]
        if d.get("fallback") in ("ai", "none", "text"):
            out["fallback"] = d["fallback"]
        out["fallback_text"] = str(d.get("fallback_text") or "")[:500]
        out["entries"] = [_clean_entry(e) for e in (d.get("entries") or []) if isinstance(e, dict)]
    return out


def _clean_entry(e):
    return {
        "id": str(e.get("id") or uuid.uuid4().hex[:8]),
        "enabled": e.get("enabled", True) is not False,
        "match": "exact" if e.get("match") == "exact" else "contains",
        "triggers": [str(t).strip() for t in (e.get("triggers") or []) if str(t).strip()][:50],
        "answer": str(e.get("answer") or "")[:2000],
        "note": str(e.get("note") or "")[:60],
    }


def _save(d):
    import json
    p = _path()
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)
    os.replace(tmp, p)


def save(patch):
    """整表更新(enabled_chats / fallback / fallback_text / entries 任选)。返回新表。"""
    with _lock:
        d = load()
        if "enabled_chats" in patch:
            seen, out = set(), []
            for x in patch["enabled_chats"] or []:
                x = str(x).strip()
                if x and x not in seen:
                    seen.add(x); out.append(x)
            d["enabled_chats"] = out[:200]
        if patch.get("fallback") in ("ai", "none", "text"):
            d["fallback"] = patch["fallback"]
        if "fallback_text" in patch:
            d["fallback_text"] = str(patch["fallback_text"] or "")[:500]
        if "entries" in patch:
            d["entries"] = [_clean_entry(e) for e in (patch["entries"] or []) if isinstance(e, dict) and (e.get("answer") or "").strip() and (e.get("triggers"))][:500]
        _save(d)
        return d


def enabled_for(chat, data=None):
    d = data or load()
    return chat in set(d.get("enabled_chats") or [])


def match(chat, text, data=None):
    """这条会话的这段话命中哪条词条 → 返回 (答案, 词条id, 命中词);没命中返回 None。
    只在会话已启用词库时生效。多条命中取「命中词最长」的那条(最具体)。"""
    d = data or load()
    if not enabled_for(chat, d):
        return None
    nt = _norm(text)
    if not nt:
        return None
    best = None  # (len, answer, id, trigger)
    for e in d.get("entries") or []:
        if not e.get("enabled", True):
            continue
        for trig in e.get("triggers") or []:
            ng = _norm(trig)
            if not ng:
                continue
            hit = (nt == ng) if e.get("match") == "exact" else (ng in nt)
            if hit and (best is None or len(ng) > best[0]):
                best = (len(ng), e.get("answer") or "", e.get("id"), trig)
    if best and best[1].strip():
        return {"answer": best[1], "id": best[2], "trigger": best[3]}
    return None


def preview(text, data=None):
    """不看会话启用,直接拿这段话去匹配所有词条(给后台「试一句」用)。"""
    d = data or load()
    nt = _norm(text)
    if not nt:
        return None
    best = None
    for e in d.get("entries") or []:
        if not e.get("enabled", True):
            continue
        for trig in e.get("triggers") or []:
            ng = _norm(trig)
            if ng and ((nt == ng) if e.get("match") == "exact" else (ng in nt)) and (best is None or len(ng) > best[0]):
                best = (len(ng), e.get("answer") or "", e.get("id"), trig, e.get("note") or "")
    if best and best[1].strip():
        return {"answer": best[1], "id": best[2], "trigger": best[3], "note": best[4]}
    return None


def fallback(data=None):
    d = data or load()
    return d.get("fallback", "ai"), d.get("fallback_text") or ""
