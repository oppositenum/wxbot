"""微信在线稳定性统计:按固定间隔采样每个号的状态,记录掉线/重新登录事件和累计在线时长。

状态归类(account_status 的 state):
  up    online、keys_missing(微信是登录着的,只是密钥没刷)
  down  wechat_down、need_login、need_enter、login_failed
  off   stopped、missing —— 容器被停了(手动停机/维护)。不算掉线:不记掉线次数,时长也不计入在线/离线(不拉低可用率)
  hold  starting、error、unknown —— 控制台读不到后台(超时/刚启动),不算掉线也不算恢复,维持原判
状态变化要连续 CONFIRM 次采样一致才算数,过滤掉后台偶发超时。
"""
import json
import os
import time

CONFIRM = 2          # 连续几次采样一致才确认状态变化
MAX_GAP = 120        # 两次采样间隔超过这个秒数(控制台自己停过),这段时间不计入在线/离线
MAX_EVENTS = 300

UP = {"online", "keys_missing"}
DOWN = {"wechat_down", "need_login", "need_enter", "login_failed"}
OFF = {"stopped", "missing"}
# 掉线原因分类:login=微信在、但要重新登录(进入页/扫码/账号异常);process=微信进程没了
KIND = {"need_enter": "login", "need_login": "login", "login_failed": "login", "wechat_down": "process"}
KIND_TEXT = {"login": "需要重新登录", "process": "微信进程退出"}


def classify(state):
    if state in UP:
        return "up"
    if state in DOWN:
        return "down"
    if state in OFF:
        return "off"
    return "hold"


def _new(now):
    return {"first": now, "last": now, "cur": None, "since": now, "pending": None,
            "up_secs": 0.0, "down_secs": 0.0, "off_secs": 0.0, "longest": 0.0,
            "drops": 0, "relogins": 0, "stops": 0,
            "down_kinds": [], "events": []}


def observe(rec, state, now=None):
    """喂一次采样,就地更新 rec;返回新产生的事件列表。"""
    now = time.time() if now is None else now
    ev = []
    dt = now - rec["last"]
    rec["last"] = now
    cls = classify(state)
    # 累计时长:算在已确认的当前状态上
    if rec["cur"] and 0 < dt <= MAX_GAP:
        k = {"up": "up_secs", "down": "down_secs", "off": "off_secs"}[rec["cur"]]
        rec[k] = rec.get(k, 0.0) + dt
    if rec["cur"] == "up":
        rec["longest"] = max(rec["longest"], now - rec["since"])
    if cls == "hold":
        return ev
    if rec["cur"] is None:                      # 第一次有效采样:直接定状态,不产生事件
        rec["cur"], rec["since"], rec["pending"] = cls, now, None
        if cls == "down":
            rec["down_kinds"] = [KIND.get(state, "login")]
        return ev
    if cls == rec["cur"]:
        rec["pending"] = None
        if cls == "down":                       # 掉线期间出现过的原因都记下(进入页→没进去→扫码)
            k = KIND.get(state)
            if k and k not in rec["down_kinds"]:
                rec["down_kinds"].append(k)
        return ev
    p = rec["pending"]
    rec["pending"] = {"to": cls, "n": (p["n"] + 1) if p and p["to"] == cls else 1, "state": state}
    if rec["pending"]["n"] < CONFIRM:
        return ev
    rec["pending"] = None
    was = rec["cur"]
    if cls == "off":                              # 容器被停:记一条「停机」,不算掉线
        e = {"t": now, "type": "stop", "state": state, "up_secs": (now - rec["since"]) if was == "up" else 0}
        rec["stops"] = rec.get("stops", 0) + 1
        rec["down_kinds"] = []
    elif cls == "down" and was == "off":          # 刚启动就在登录页等:算开机后的状态,不是掉线
        rec["down_kinds"] = [KIND.get(state, "login")]
        rec["cur"], rec["since"] = cls, now
        return ev
    elif cls == "down":
        k = KIND.get(state, "login")
        e = {"t": now, "type": "drop", "state": state, "kind": k,
             "up_secs": now - rec["since"]}
        rec["drops"] += 1
        rec["down_kinds"] = [k]
    elif was == "off":                            # 停机后直接上线
        e = {"t": now, "type": "resume", "off_secs": now - rec["since"]}
    else:
        kinds = rec["down_kinds"] or []
        e = {"t": now, "type": "recover", "kinds": kinds, "down_secs": now - rec["since"]}
        if "login" in kinds:
            rec["relogins"] += 1
        rec["down_kinds"] = []
    rec["cur"], rec["since"] = cls, now
    rec["events"].append(e)
    del rec["events"][:-MAX_EVENTS]
    return [e]


def summary(rec, now=None, recent=5):
    now = time.time() if now is None else now
    up_now = rec["cur"] == "up"
    streak = (now - rec["since"]) if up_now else 0.0
    tracked = rec["up_secs"] + rec["down_secs"]
    drops = [e for e in rec["events"] if e["type"] == "drop"]
    return {
        "tracked_since": rec["first"], "state": rec["cur"],
        "streak_secs": streak, "longest_secs": max(rec["longest"], streak),
        "up_secs": rec["up_secs"], "down_secs": rec["down_secs"], "off_secs": rec.get("off_secs", 0.0),
        "stops": rec.get("stops", 0),
        "availability": (rec["up_secs"] / tracked) if tracked > 0 else None,
        "drops": rec["drops"], "relogins": rec["relogins"],
        "by_kind": {k: sum(1 for e in drops if e.get("kind") == k) for k in KIND_TEXT},
        "last_drop": drops[-1] if drops else None,
        "recent": rec["events"][-recent:][::-1],
    }


def migrate(rec):
    """旧版把「容器停止」当掉线记:改成停机事件,并把这段时间从离线时长里挪到停机时长。返回是否改动。"""
    if rec.get("v", 1) >= 2:
        return False
    rec["v"] = 2
    evs = rec.get("events") or []
    stopped = False
    for e in evs:
        if e.get("type") == "drop" and e.get("kind") == "container":
            e.update(type="stop")
            e.pop("kind", None)
            rec["drops"] = max(0, rec.get("drops", 0) - 1)
            rec["stops"] = rec.get("stops", 0) + 1
            stopped = True
        elif e.get("type") == "recover" and stopped:
            stopped = False
            kinds = e.get("kinds") or []
            if "login" in kinds:                  # 启动后又要重新登录:这段不是单纯停机,保持原样
                continue
            e.update(type="resume", off_secs=e.get("down_secs", 0))
            e.pop("down_secs", None)
            e.pop("kinds", None)
            sec = e["off_secs"]
            rec["down_secs"] = max(0.0, rec.get("down_secs", 0) - sec)
            rec["off_secs"] = rec.get("off_secs", 0.0) + sec
    if rec.get("cur") == "down" and "container" in (rec.get("down_kinds") or []):
        rec["cur"] = "off"
        rec["down_kinds"] = []
    return True


class Store:
    def __init__(self, path):
        self.path = path
        self.d = {}
        self._dirty = False
        self._saved = 0.0
        try:
            with open(path, encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict):
                self.d = d
        except (OSError, ValueError):
            pass
        if any([migrate(r) for r in self.d.values()]):   # 列表推导:每个号都要迁,不能 any() 短路
            self.save()

    def feed(self, acct_id, state, now=None):
        now = time.time() if now is None else now
        rec = self.d.get(acct_id)
        if rec is None:
            rec = self.d[acct_id] = _new(now)
            self._saved = 0.0                 # 新号:马上落盘一次
        ev = observe(rec, state, now)
        if ev or now - self._saved > 300:
            self.save(now)
        return ev

    def save(self, now=None):
        try:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.d, f, ensure_ascii=False)
            os.replace(tmp, self.path)
            self._saved = time.time() if now is None else now
        except OSError:
            pass

    def summary(self, acct_id, now=None):
        rec = self.d.get(acct_id)
        return summary(rec, now) if rec else None

    def events(self, acct_id, limit=100):
        rec = self.d.get(acct_id)
        return rec["events"][-limit:][::-1] if rec else []

    def forget(self, acct_id):
        if self.d.pop(acct_id, None) is not None:
            self.save()
