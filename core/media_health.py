"""发图管线自愈。

微信有个坑:一次媒体(图片/视频/文件)上传失败后,整条发送管线就卡死,之后所有媒体上传
都失败(消息落到本地但 status=5、server_id=0,对方收不到),**只能重启微信恢复**
(2026-11-28 两号对照确认;docs 3.13)。坏图不是主因——实测卡死时发的是有效 1024×1024 JPEG。

后台盯着:**最近一条自己发的媒体消息**如果卡在 status=5(且已超判定窗口),判管线卡死 →
重启微信(pkill + 重启,经 /usr/local/bin/wechat 包装脚本带 LD_PRELOAD)→ 抬窗 + 自动点
「进入微信」→ 发一张探针图给文件传输助手,status=2 即确认恢复(同时验证登录与管线)。
带冷却防循环;只看最近一条,重启后历史 status=5 不会再误触发。关掉:WXBOT_MEDIA_HEAL=0。
"""
import hashlib
import os
import sqlite3
import subprocess
import threading
import time

import config

MEDIA_TYPES = (3, 43, 49)          # 图片 / 视频 / 文件(appmsg)
STUCK_STATUS = 5                   # 上传失败
PENDING_STATUS = 1                 # 发送中:正常几秒就变 2;一直停在 1 说明上传卡住了(没变成 5 也是死的)
PENDING_MIN_AGE = 120              # 秒:停在「发送中」超过这么久才算卡(大视频上传慢,别太敏感)
STUCK_MIN_AGE = 25                 # 秒:发出后超过这么久还 status=5 才判卡(给正常上传留时间)
STUCK_MAX_AGE = 3600               # 秒:太老的不管
COOLDOWN = 600                     # 秒:两次自动重启至少间隔
# 「进入微信」按钮 = 屏幕中心偏下 104px(按实际分辨率算,1920x1080 和 1360x900 都对)

_last_restart = 0.0
_lock = threading.Lock()
_started = False


def _log(m):
    print(f"[media_health] {m}", flush=True)


def _latest_self_media():
    from core import decrypt
    decrypt.run(only=["message"])
    db = sqlite3.connect(f"file:{config.decrypted_path('message')}?mode=ro", uri=True)
    c = db.cursor()
    tabs = [r[0] for r in c.execute(
        "select name from sqlite_master where type='table' and name like 'Msg_%'")]
    tf = " or ".join(f"(local_type&65535)={t}" for t in MEDIA_TYPES)
    best = None
    for t in tabs:
        row = c.execute(
            f"select create_time,status from {t} where real_sender_id=1 and ({tf}) "
            f"order by create_time desc limit 1").fetchone()
        if row and (best is None or row[0] > best[0]):
            best = row
    db.close()
    return best


def jammed():
    """最近一条自发媒体是否卡死:status=5(上传失败,超 STUCK_MIN_AGE)或一直停在 status=1(发送中,超
    PENDING_MIN_AGE)。只看最近一条:
    重启后再发成功(status=2)就不会被历史 status=5 误判,避免循环重启。"""
    try:
        b = _latest_self_media()
        if not b:
            return False
        ct, st = b
        age = time.time() - ct
        if st == STUCK_STATUS:
            return STUCK_MIN_AGE < age < STUCK_MAX_AGE
        if st == PENDING_STATUS:        # 实测:管线坏掉时消息可能永远停在 status=1,不会变 5,以前这样就不会自愈
            return PENDING_MIN_AGE < age < STUCK_MAX_AGE
        return False
    except Exception as e:          # noqa: BLE001
        _log(f"检测出错:{e}")
        return False


def _probe_ok():
    """发一张有效图给文件传输助手,看是否 status=2(同时验证登录与发图管线)。"""
    try:
        from PIL import Image
        from core import sender, decrypt
        p = "/app/work/uploads/_heal_probe.jpg"
        os.makedirs(os.path.dirname(p), exist_ok=True)
        Image.new("RGB", (200, 200), (80, 120, 200)).save(p, "JPEG")
        sender.send_image("文件传输助手", p, chat_username="filehelper")
        tab = "Msg_" + hashlib.md5("filehelper".encode()).hexdigest()
        for _ in range(4):
            time.sleep(4)
            decrypt.run(force=True, only=["message"])
            db = sqlite3.connect(f"file:{config.decrypted_path('message')}?mode=ro", uri=True)
            row = db.execute(
                f"select status,server_id from {tab} where real_sender_id=1 "
                f"and ((local_type&65535)=3 or (local_type&65535)=49) "
                f"order by create_time desc limit 1").fetchone()
            db.close()
            if row and row[0] == 2 and row[1]:
                return True
            if row and row[0] == STUCK_STATUS:
                return False
        return False
    except Exception as e:          # noqa: BLE001
        _log(f"探针出错:{e}")
        return False


def _enter_click(disp):
    """抬起微信窗口(解决最小化到托盘)再点「进入微信」;已登录时点到聊天区无害。"""
    subprocess.run(["bash", "-lc",
                    f"DISPLAY={disp} wmctrl -a 微信 2>/dev/null; "
                    f"DISPLAY={disp} xdotool search --name 微信 windowactivate 2>/dev/null; "
                    f"read W H < <(DISPLAY={disp} xdotool getdisplaygeometry); "
                    f"DISPLAY={disp} xdotool mousemove $((W/2-1)) $((H/2+104)) click 1 2>/dev/null"],
                   capture_output=True)


def restart_wechat():
    """pkill + 重启微信 + 自动进入,发探针图确认恢复。返回是否恢复。"""
    disp = os.environ.get("DISPLAY", ":0")
    env = dict(os.environ, DISPLAY=disp)
    state = os.path.expanduser("~/.local/state")
    sdir = next((os.path.join(state, d) for d in ("ubuntu-wechat", "wxbot") if os.path.isdir(os.path.join(state, d))),
                os.path.join(state, "wxbot"))
    os.makedirs(sdir, exist_ok=True)      # 标准镜像的状态目录叫 wxbot,以前写死 ubuntu-wechat 会让重启直接失败
    logf = os.path.join(sdir, "wechat.log")
    _log("重启微信中…")
    subprocess.run(["pkill", "-x", "wechat"], capture_output=True)
    for _ in range(12):
        if subprocess.run(["pgrep", "-x", "wechat"], capture_output=True).returncode != 0:
            break
        time.sleep(1)
    subprocess.Popen(["setsid", "bash", "-lc", f"cd ~; exec wechat >>{logf} 2>&1"],
                     env=env, start_new_session=True,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(10)                       # 等微信起来
    for i in range(6):
        _enter_click(disp)
        time.sleep(3)
        if i >= 2 and _probe_ok():       # 点几下进入(等登录)后再发探针验证
            _log(f"自愈成功(第 {i + 1} 轮,发图已恢复 status=2)")
            return True
    _log("自愈重启后仍未确认恢复,需人工看看")
    return False


def _tick():
    global _last_restart
    with _lock:
        if time.time() - _last_restart < COOLDOWN:
            return
        if not jammed():
            return
        _last_restart = time.time()
    _log("检测到发图管线卡死(最近一条自发媒体 status=5),自动重启微信自愈")
    restart_wechat()


def start():
    """后台常驻自愈监控。幂等。"""
    global _started
    if os.environ.get("WXBOT_MEDIA_HEAL") == "0":
        return
    with _lock:
        if _started:
            return
        _started = True

    def loop():
        time.sleep(60)
        while True:
            try:
                _tick()
            except Exception as e:  # noqa: BLE001
                _log(f"loop 出错:{e}")
            time.sleep(45)

    threading.Thread(target=loop, daemon=True, name="media-heal").start()
