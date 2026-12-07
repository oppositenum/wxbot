"""撤回转发:监听到别人撤回消息后,自动把「谁在哪撤回了什么」发到自己的文件传输助手。

开关:rules["recall_notify"]["enabled"](默认关)。范围 = 最近活跃的 60 个会话(私聊+群,不限监听列表)。
原文靠撤回之前拍的快照(core.messages._resolve_revokes);没拍到就如实写「未能获取原内容」。
图片撤回会把图也一并发过去(本地 .dat 还在的话)。每条撤回只发一次(work/recall_notify.json 去重,
重启也不会重发);只处理 FRESH 秒内的撤回,打开开关时不会把历史撤回全倒出来。自己撤回的不发。
"""
import json
import os
import threading
import time

import config

FRESH = 600
KEEP = 800
TARGET, TARGET_NAME = "filehelper", "文件传输助手"
_lock = threading.Lock()
_stats = {"sent": 0, "errors": 0, "last": None}


def stats():
    return dict(_stats)


def _log(m):
    print(f"[recall_notify] {m}", flush=True)


def _file():
    return os.path.join(config.WORK_DIR, "recall_notify.json")


def _load():
    try:
        with open(_file(), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(d):
    sent = d.get("sent", [])
    d["sent"] = sent[-KEEP:]
    tmp = _file() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False)
    os.replace(tmp, _file())


def _chat_name(chat):
    try:
        from core import contacts
        return contacts.all_names().get(chat, {}).get("name") or chat
    except Exception:       # noqa: BLE001
        return chat


def _sender_from_snapshot(chat, sid):
    try:
        from core import messages
        return (messages._LASTSEEN.get(chat, {}).get(sid) or {}).get("sender_name") or ""
    except Exception:       # noqa: BLE001
        return ""


def build_notice(chat, chat_name, m, sender_name=""):
    """拼通知正文。m 是 get_messages 返回的撤回行(已补 revoke_original)。"""
    is_group = chat.endswith("@chatroom")
    who = "" if not is_group else sender_name
    if is_group and not who:
        head = (m.get("content") or "").split("撤回了", 1)[0].strip().strip('"“”')
        who = head if head and head != "对方" else ""
    if not is_group:
        who = chat_name         # 私聊里撤回的只可能是对方
    who = who or "（未知成员）"
    orig = m.get("revoke_original")
    if not orig:
        orig = "（没能拿到原内容：撤回前这条消息没被记录到）"
    t = time.strftime("%m-%d %H:%M:%S", time.localtime(m.get("create_time") or time.time()))
    lines = ["【撤回提醒】"]
    if is_group:
        lines += [f"群：{chat_name}", f"撤回人：{who}"]
    else:
        lines += [f"会话：{chat_name}（私聊）", f"撤回人：{who}"]
    lines += [f"原发送时间：{t}", f"撤回内容：{orig}"]
    return "\n".join(lines)


def _send_text(text):
    from core import direct_send
    try:
        direct_send.send(TARGET, text, TARGET_NAME, source="recall_notify")
        return
    except Exception as e:      # noqa: BLE001  直发不可用就走界面发送
        _log(f"直发失败,改用界面发送: {e}")
    from core import sender
    sender.send_text(TARGET_NAME, text, chat_username=TARGET)


def _send_image_if_any(chat, m):
    maybe_img = m.get("revoke_image") or not m.get("revoke_original")
    if not maybe_img:
        return
    try:
        from core import direct_send, imgdec
        data = None
        if m.get("revoke_local_id"):
            path = imgdec._revoke_cache_path(chat, m["revoke_local_id"])
            if os.path.exists(path):
                with open(path, "rb") as f:
                    data = f.read()
        if data is None:
            # 发出去没多久就被撤回(消息库里来不及见到这条图):按会话+时间窗从秒抢索引里捞
            got = imgdec.capture_recent_for_chat(chat, m.get("create_time") or time.time())
            if not got:
                _log(f"撤回的图没捞到({chat}):秒抢索引里这个时间窗没有该会话的图")
                return
            data, thumb = got
            _log(f"撤回的图从秒抢索引捞回({chat}){'(只有缩略图)' if thumb else ''}")
        direct_send.send_image(TARGET, direct_send.stage_image(data), TARGET_NAME, source="recall_notify")
    except Exception as e:      # noqa: BLE001
        _log(f"撤回的图片转发失败(文字提醒已发): {e}")


def process(chat, rows, now=None):
    """处理一个会话最近的消息行,把还没通知过的别人的撤回发出去。返回发了几条。"""
    now = now or time.time()
    fresh = [m for m in rows if m.get("revoke") and not m.get("is_self") and m.get("server_id")
             and not (m.get("content") or "").startswith("你撤回")
             and (m.get("create_time") or 0) > now - FRESH]
    if not fresh:
        return 0
    n = 0
    with _lock:
        d = _load()
        done = set(d.get("sent", []))
        for m in fresh:
            key = f"{chat}|{m['server_id']}"
            if key in done:
                continue
            text = build_notice(chat, _chat_name(chat), m, _sender_from_snapshot(chat, m["server_id"]))
            try:
                _send_text(text)
            except Exception as e:      # noqa: BLE001  发失败不记已发,下一轮重试
                _stats["errors"] += 1
                _log(f"发送失败 {chat}: {e}")
                continue
            d.setdefault("sent", []).append(key)
            done.add(key)
            _save(d)
            _send_image_if_any(chat, m)
            n += 1
            _stats["sent"] += 1
            _stats["last"] = {"chat": chat, "t": int(now)}
            _log(f"已转发撤回提醒 {chat}")
    return n


def enabled(rules):
    return bool((rules.get("recall_notify") or {}).get("enabled"))
