"""撤回防护:收到图片/表情的那一刻就把它「留住」,对方秒撤也还原得出来。

撤回在库里只剩一行「xx 撤回了一条消息」,原消息是什么只能靠撤回【之前】拍的快照,图片的内容
还得靠本体文件在磁盘上。所以这里做两件事,都由「消息库一变就触发」驱动,不靠 20 秒一轮的扫描:

1. 拍快照(不动界面):对「有新图片/表情/视频/语音消息」的会话立刻 get_messages 一次,
   core.messages._resolve_revokes 会把它记进快照(表情连 emoji_url 一起存)。
2. 取图本体(要动界面,所以受控):微信只给前台打开的会话下图,不在前台的会话只下一张很小的
   缩略图,甚至什么都不下。对「本体还没到磁盘」的新图,在这个会话里用发消息同款的
   「搜微信号+回车」把它打开一下,实测原图 1.5 秒内到盘,core.img_capture 的 inotify 马上硬链保底。
   限制:只处理监听列表里的会话;UI 锁忙(发消息/拨号)就让位;同一会话 FETCH_GAP 秒内不重复;
   窗口不在/正在通话不动;开完不按 Esc(这个微信里 Esc 会把主窗口收进托盘)。

默认关闭取图这一步(OPEN_ENABLED),要在 rules["recall_guard"]["open_chat"]=true 才开,因为它会
动微信窗口。快照这一步始终开(无副作用)。
"""
import os
import threading
import time

import config

SNAP_TYPES = (3, 34, 43, 47)        # 图片 / 语音 / 视频 / 表情:撤回后无法从文字还原的类型
FETCH_GAP = 60                      # 秒:同一会话两次「为了取图而打开」至少间隔
FRESH = 600                         # 秒:只处理这么近期到达的消息(更老的撤不了,也不值得动窗口)
POLL = 0.5

_started = False
_lock = threading.Lock()
_last_fetch = {}                    # chat -> 上次为取图打开它的时间
_seen = {}                          # chat -> 已处理过的最大 local_id(避免每轮重复处理)
_stats = {"snap": 0, "opened": 0, "skipped_busy": 0, "errors": 0, "last": None}


def stats():
    return dict(_stats)


def _log(m):
    print(f"[recall_guard] {m}", flush=True)


def _rules():
    try:
        from core import bot
        return bot.load_rules() or {}
    except Exception:       # noqa: BLE001
        return {}


def _scope(rules):
    """要防护的会话 = 监听列表(群的 * 展开)。没配监听就不动。"""
    try:
        from core import bot
        return [c for c in bot._expand_watch(rules.get("watch", [])) if c and c != "*"]
    except Exception:       # noqa: BLE001
        return []


def _recent_media(chat, limit=12):
    from core import messages
    now = time.time()
    out = []
    for m in messages.get_messages(chat, limit=limit):       # 顺带完成快照
        if m.get("type") in SNAP_TYPES and (m.get("create_time") or 0) > now - FRESH:
            out.append(m)
    return out


def _body_missing(chat, m):
    """新图的本体是不是还没到磁盘(只有缩略图或什么都没有)。"""
    from core import imgdec
    try:
        h = imgdec._effective_basehash(chat, m["local_id"]) or imgdec._msg_img_md5(chat, m["local_id"])
        paths = imgdec._dat_paths(h) if h else []
    except Exception:       # noqa: BLE001
        return True
    if not paths:
        return True
    return all(imgdec._is_thumb_path(p) for p in paths)


def _can_touch_ui():
    """只在不会撞上别的界面操作时才动窗口。"""
    from core import docker_wx
    try:
        from core import voice_call
        if voice_call.status().get("busy"):
            return False
    except Exception:       # noqa: BLE001
        pass
    if not docker_wx.UI_LOCK.acquire(blocking=False):
        return False
    docker_wx.UI_LOCK.release()
    return True


def _open_for_fetch(chat):
    from core import docker_wx, sender
    display = chat
    try:
        from core import contacts
        display = contacts.all_names().get(chat, {}).get("name") or chat
    except Exception:       # noqa: BLE001
        pass
    q, _ = sender.search_key(chat, display)
    with docker_wx.UI_LOCK:
        docker_wx.clear_open()
        ok = docker_wx.open_chat(q)
        if ok:
            docker_wx.note_open(chat)
    return ok


def _notify_recalls(sess):
    """撤回转发:所有会话(不限监听列表)里有「撤回」迹象的,读最近消息,把新的撤回发到文件传输助手。"""
    from core import messages, recall_notify
    now = time.time()
    for chat, s in sess.items():
        if chat in ("filehelper", "weixin", "fmessage", "medianote") or chat.startswith(("gh_", "@")):
            continue
        recent = (s.get("last_timestamp") or 0) > now - recall_notify.FRESH
        if not (recent or "撤回" in (s.get("summary") or "")):
            continue
        try:
            recall_notify.process(chat, messages.get_messages(chat, limit=15))
        except Exception as e:      # noqa: BLE001
            _stats["errors"] += 1
            _log(f"撤回转发出错 {chat}: {e}")


def _tick(rules, since):
    scope = _scope(rules)
    from core import messages, recall_notify
    notify_on = recall_notify.enabled(rules)
    if not scope and not notify_on:
        return
    try:
        sess = {s["username"]: s for s in messages.list_sessions(limit=60)}
    except Exception:       # noqa: BLE001
        return
    open_on = bool((rules.get("recall_guard") or {}).get("open_chat"))
    if notify_on:
        _notify_recalls(sess)
    for chat in scope:
        s = sess.get(chat)
        if not s or (s.get("last_timestamp") or 0) < since - 2:
            continue                                  # 这个会话自上次检查后没有新消息
        try:
            media = _recent_media(chat)
        except Exception:   # noqa: BLE001
            _stats["errors"] += 1
            continue
        new = [m for m in media if (m.get("local_id") or 0) > _seen.get(chat, 0)]
        if not new:
            continue
        _seen[chat] = max(m["local_id"] for m in new)
        _stats["snap"] += len(new)
        _stats["last"] = {"chat": chat, "types": [m["type"] for m in new], "t": int(time.time())}
        if not open_on:
            continue
        need = [m for m in new if m["type"] == 3 and not m.get("is_self") and _body_missing(chat, m)]
        if not need:
            continue
        if time.time() - _last_fetch.get(chat, 0) < FETCH_GAP:
            continue
        if not _can_touch_ui():
            _stats["skipped_busy"] += 1
            continue
        _last_fetch[chat] = time.time()
        try:
            ok = _open_for_fetch(chat)
            _stats["opened"] += 1
            _log(f"{chat} 有 {len(need)} 张新图本体没到磁盘,已打开会话取图:{ok}")
        except Exception as e:      # noqa: BLE001
            _stats["errors"] += 1
            _log(f"打开会话取图失败 {chat}: {e}")


def _db_mtime():
    """消息库(含 -wal)最近修改时间,微信一写消息/撤回就变(和 server.poller 同一个判据)。"""
    try:
        base = os.path.join(config.db_storage_dir(), "message", "message_0.db")
        m = os.path.getmtime(base) if os.path.exists(base) else 0.0
        wal = base + "-wal"
        return max(m, os.path.getmtime(wal)) if os.path.exists(wal) else m
    except Exception:       # noqa: BLE001
        return 0.0


def _loop():
    last_m, since = -1.0, time.time()
    while True:
        try:
            m = _db_mtime()
            if m != last_m:
                last_m = m
                _tick(_rules(), since)
                since = time.time() - 1
        except Exception as e:      # noqa: BLE001
            _stats["errors"] += 1
            _log(f"循环出错: {e}")
        time.sleep(POLL)


def start():
    """后台常驻。幂等。WXBOT_RECALL_GUARD=0 整个关掉。"""
    global _started
    if os.environ.get("WXBOT_RECALL_GUARD") == "0":
        return
    with _lock:
        if _started:
            return
        _started = True
    threading.Thread(target=_loop, daemon=True, name="recall-guard").start()
