"""收图秒抢(外部 inotify 版)—— 纯 Python,零注入,不碰微信进程。

后台起一个线程,用 inotify 盯着当前账号的图片/视频目录;微信一把文件写完(IN_CLOSE_WRITE)
或下载改名到位(IN_MOVED_TO),就立刻 os.link() 硬链一份到 capture 目录
(core.imgdec._capture_dir())。因为是在"写完那一刻"就抢,早于对方"秒撤"的删除,
所以照样能赢秒撤、留住高清/原图;外部解密读取仍走 core.imgdec。

和老的 Frida/so 抓图相比:不 hook 微信、不 ptrace、不 LD_PRELOAD,纯粹看一个本就归我们读的
目录,零风控。缺点是拿不到微信自解的明文 temp(只拿加密 .dat),但 .dat 本就能离线解密。
"""
import ctypes
import json
import os
import struct
import threading
import time

import config
from core import imgdec

# inotify 常量
IN_CLOSE_WRITE = 0x00000008
IN_MOVED_TO    = 0x00000080
IN_CREATE      = 0x00000100
IN_ISDIR       = 0x40000000
_MASK = IN_CLOSE_WRITE | IN_MOVED_TO | IN_CREATE

IMG_EXT = (".dat", ".jpg", ".jpeg", ".png", ".gif", ".webp")
VID_EXT = (".mp4", ".jpg", ".jpeg", ".png")

_lock = threading.Lock()
_watcher = None            # 当前运行的 Watcher(换账号时重建)
_stats = {"linked": 0, "watches": 0, "account": None, "running": False}


def stats():
    return dict(_stats)


def _is_media(path):
    """返回要抢的文件名;不关心的返回 None。规则与老 frida_capture 一致。"""
    p = path.replace("\\", "/")
    base = os.path.basename(p)
    low = base.lower()
    if len(base) > 180:
        return None
    if any(s in p for s in ("/Img/", "/Bubble/", "/ImageUtils/")) and low.endswith(IMG_EXT):
        return base
    if "/msg/video/" in p and low.endswith(VID_EXT):
        return base
    return None


class _Watcher(threading.Thread):
    def __init__(self, roots, capdir, account):
        super().__init__(daemon=True, name="img-capture")
        self.roots = roots
        self.capdir = capdir
        self.account = account
        self.wd2path = {}
        self.fd = -1
        self._stop = False
        self._warned = False
        self._libc = ctypes.CDLL("libc.so.6", use_errno=True)
        self._libc.inotify_init1.restype = ctypes.c_int
        self._libc.inotify_init1.argtypes = [ctypes.c_int]
        self._libc.inotify_add_watch.restype = ctypes.c_int
        self._libc.inotify_add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]

    def stop(self):
        self._stop = True
        try:
            if self.fd >= 0:
                os.close(self.fd)       # 叫醒阻塞的 os.read
        except OSError:
            pass

    def _capture(self, path):
        name = _is_media(path)
        if not name:
            return
        try:
            if not os.path.isfile(path):
                return
            dst = os.path.join(self.capdir, name)
            if os.path.exists(dst):
                return
            os.makedirs(self.capdir, exist_ok=True)
            os.link(path, dst)          # 同一文件系统硬链,瞬时、不占空间
            _stats["linked"] += 1
            self._note(path, name)
        except OSError as e:
            if not self._warned:        # link 失败只提示一次(多为权限/跨设备),不刷屏
                self._warned = True
                print(f"[img_capture] 硬链失败(之后不再提示): {e}", flush=True)

    def _note(self, path, name):
        """记一笔「哪个会话目录、什么时候来了哪个文件」。撤回后微信会清掉消息和图片的映射,
        只靠文件名 hash 找不回图;有了这份索引,可按「会话 + 时间窗」把刚撤回的图捞回来。"""
        try:
            p = path.replace("\\", "/")
            i = p.find("/msg/attach/")
            chat_md5 = p[i + 12:].split("/", 1)[0] if i >= 0 else ""
            if not chat_md5:
                return
            with open(os.path.join(self.capdir, ".index.jsonl"), "a", encoding="utf-8") as f:
                f.write(json.dumps({"n": name, "c": chat_md5, "t": round(time.time(), 2)}) + "\n")
        except OSError:
            pass

    def _add(self, path):
        wd = self._libc.inotify_add_watch(self.fd, path.encode("utf-8", "surrogateescape"), _MASK)
        if wd >= 0:
            self.wd2path[wd] = path
            _stats["watches"] = len(self.wd2path)

    def _add_tree(self, root, capture_existing=False):
        """给 root 及其所有子目录加监听;capture_existing=True 时顺便把已在里面的媒体抢一份
        (用于新建目录的竞争窗口,以及首启时抢当前还在的图)。"""
        for dp, _dirs, files in os.walk(root):
            self._add(dp)
            if capture_existing:
                for fn in files:
                    self._capture(os.path.join(dp, fn))

    def run(self):
        self.fd = self._libc.inotify_init1(0)       # 阻塞读
        if self.fd < 0:
            print(f"[img_capture] inotify_init1 失败 errno={ctypes.get_errno()}", flush=True)
            return
        _stats["running"] = True
        _stats["account"] = self.account
        # 首启:给目录树加监听,并把最近 1 小时内的现有图抢一份(避免刚收到还没抢就重启丢掉)
        cutoff = time.time() - 3600
        for r in self.roots:
            if os.path.isdir(r):
                for dp, _d, files in os.walk(r):
                    self._add(dp)
                    for fn in files:
                        fp = os.path.join(dp, fn)
                        try:
                            if os.path.getmtime(fp) >= cutoff:
                                self._capture(fp)
                        except OSError:
                            pass
        print(f"[img_capture] 监听就绪 account={self.account} watches={len(self.wd2path)} "
              f"linked_recent={_stats['linked']}", flush=True)
        try:
            while not self._stop:
                try:
                    data = os.read(self.fd, 65536)
                except OSError:
                    break
                buf = data
                off = 0
                while off + 16 <= len(buf):
                    wd, mask, _cookie, length = struct.unpack_from("iIII", buf, off)
                    off += 16
                    name = buf[off:off + length].split(b"\0", 1)[0].decode("utf-8", "ignore") if length else ""
                    off += length
                    base = self.wd2path.get(wd)
                    if not base:
                        continue
                    full = os.path.join(base, name) if name else base
                    if mask & IN_ISDIR:
                        if mask & (IN_CREATE | IN_MOVED_TO):
                            self._add_tree(full, capture_existing=True)   # 新目录:补监听 + 抢竞争窗口里的文件
                    elif mask & (IN_CLOSE_WRITE | IN_MOVED_TO):
                        self._capture(full)
        finally:
            _stats["running"] = False


def _roots_for(db_storage):
    acc = os.path.dirname(db_storage)       # .../xwechat_files/<wxid>
    return [os.path.join(acc, "msg", "attach"),
            os.path.join(acc, "cache"),
            os.path.join(acc, "msg", "video")]


def ensure(db_storage=None):
    """按当前账号启动/切换抓图线程。幂等:账号没变就不动。供 server.py 周期性调用。"""
    if os.environ.get("WXBOT_IMG_CAPTURE") == "0":
        return
    try:
        db_storage = db_storage or config.db_storage_dir()
        capdir = imgdec._capture_dir()
    except Exception:       # noqa: BLE001  账号没就绪
        return
    if not db_storage or not capdir:
        return
    acc = os.path.basename(os.path.dirname(db_storage))
    with _lock:
        global _watcher
        if _watcher is not None and _watcher.is_alive() and _watcher.account == acc:
            return                      # 已在盯这个账号
        if _watcher is not None:
            _watcher.stop()             # 账号变了:停旧的
        _watcher = _Watcher(_roots_for(db_storage), capdir, acc)
        _watcher.start()


_sup_started = False


def start():
    """后台常驻:起一个小循环,持续保证抓图线程对着当前登录账号(换号自动切)。
    幂等——多处调用(bot 循环 + server 启动)只会起一个监督线程。"""
    global _sup_started
    if os.environ.get("WXBOT_IMG_CAPTURE") == "0":
        return
    with _lock:
        if _sup_started:
            return
        _sup_started = True

    def _loop():
        while True:
            try:
                ensure()
            except Exception:           # noqa: BLE001
                pass
            time.sleep(30)

    threading.Thread(target=_loop, daemon=True, name="img-capture-sup").start()
