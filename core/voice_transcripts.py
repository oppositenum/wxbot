"""控制台「语音转文字」的结果缓存:转过一次就存下来,以后直接显示,不重复调识别服务(要花钱)。
key = 会话 + 消息 local_id。文件放 work 下,账号各自一份。"""
import json
import os
import threading

import config

_LOCK = threading.Lock()
_MAX = 5000


def _path():
    return os.path.join(config.WORK_DIR, "voice_transcripts.json")


def _load():
    try:
        with open(_path(), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def get(chat, local_id):
    return _load().get(f"{chat}:{local_id}") or ""


def get_many(chat, local_ids):
    d = _load()
    return {i: d[f"{chat}:{i}"] for i in local_ids if d.get(f"{chat}:{i}")}


def put(chat, local_id, text):
    with _LOCK:
        d = _load()
        d[f"{chat}:{local_id}"] = text
        while len(d) > _MAX:                      # 超量丢最早的(dict 保序)
            d.pop(next(iter(d)))
        os.makedirs(config.WORK_DIR, exist_ok=True)
        tmp = _path() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
        os.replace(tmp, _path())
