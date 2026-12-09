"""让微信把"还没点开过"的视频下载到本地(明文 mp4)。

原理(见 docs/wechat-direct-send-re.md §3.19):微信点开视频时最终走 mars::cdn 的 StartC2CDownload(taskinfo),
taskinfo 里是 任务id / cdnvideourl / aeskey / 保存路径 / 总长。我们用 libwxdirect.so 的 op 11 直接构造 taskinfo
调它,下载到临时路径,下完校验后挪到 msg/video/<yyyy-mm>/<基名>.mp4,控制台就能 Range 播放。
需要 .so 带 HAVE_DL(当前版本 profile 有 dlvideo);没有或没登录会抛 VideoDlError。
"""
import os
import shutil
import threading
import time
import xml.etree.ElementTree as ET

from core import db, media, messages


class VideoDlError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


_locks = {}
_guard = threading.Lock()
TMP_DIR = os.environ.get("WXBOT_VIDEO_TMP", "/tmp/wxbot_vdl")


def _msg_row(chat, local_id):
    table = messages.msg_table(chat)
    con = db.connect("message")
    try:
        if not db.table_exists(con, table):
            raise VideoDlError("not_found", "找不到这个会话的消息")
        cols = set(db.columns(con, table))
        sel = ["local_type", "create_time", "message_content"]
        if "WCDB_CT_message_content" in cols:
            sel.append("WCDB_CT_message_content")
        r = con.execute(f"SELECT {', '.join(sel)} FROM {table} WHERE local_id=?", (int(local_id),)).fetchone()
    finally:
        con.close()
    if not r:
        raise VideoDlError("not_found", "没找到这条消息(库可能还没同步)")
    d = dict(zip(sel, r))
    if int(d["local_type"]) != 43:
        raise VideoDlError("not_video", "不是视频消息")
    return d


def parse_video_xml(xml):
    """从 <videomsg .../> 取下载所需字段。"""
    i = xml.find("<msg")
    if i < 0:
        raise VideoDlError("bad_xml", "视频消息内容解析不了")
    try:
        root = ET.fromstring(xml[i:])
    except ET.ParseError:
        raise VideoDlError("bad_xml", "视频消息内容解析不了")
    v = root.find("videomsg")
    if v is None:
        raise VideoDlError("bad_xml", "视频消息里没有 videomsg")
    a = v.attrib
    url, aes, length = a.get("cdnvideourl", ""), a.get("aeskey", ""), a.get("length", "0")
    if not url or not aes:
        raise VideoDlError("no_cdn", "这条视频没有 CDN 下载信息(可能是自己发的或已过期)")
    return {"url": url, "aeskey": aes, "length": int(length or 0)}


def _final_path(base, create_time):
    mon = time.strftime("%Y-%m", time.localtime(int(create_time)))
    d = os.path.join(media._video_root(), mon)
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, base + ".mp4")


def _ftyp_ok(path):
    try:
        with open(path, "rb") as f:
            return b"ftyp" in f.read(32)
    except OSError:
        return False


def download(chat, local_id, timeout=45.0):
    """下载一条视频,成功返回本地 mp4 路径。已下过直接返回。"""
    local_id = int(local_id)
    have, _ = media.get_msg_video_path(chat, local_id)
    if have:
        return have
    key = (chat, local_id)
    with _guard:
        lk = _locks.setdefault(key, threading.Lock())
    with lk:
        have, _ = media.get_msg_video_path(chat, local_id)
        if have:
            return have
        row = _msg_row(chat, local_id)
        content = messages._decompress(row["message_content"], row.get("WCDB_CT_message_content"))
        info = parse_video_xml(content)
        base = media._video_base(chat, local_id)
        if not base:
            raise VideoDlError("no_resource", "找不到这条视频的本地文件名(库还没同步,稍等再试)")
        ct = int(row["create_time"])
        os.makedirs(TMP_DIR, exist_ok=True)
        try:
            os.chmod(TMP_DIR, 0o777)      # 写文件的是微信进程(可能和后端不同用户)
        except OSError:
            pass
        tmp = os.path.join(TMP_DIR, f"{local_id}_{ct}_{int(time.time())}.tmp")
        task_id = f"{chat}_{ct}_{local_id}_32_{int(time.time()) % 100000}"   # 末尾加时间戳,避免和旧任务 id 撞车
        from core import direct_send
        with direct_send._lock:
            try:
                ex = direct_send._exports()
            except direct_send.DirectSendError as e:
                raise VideoDlError(e.code, e.message)
            except Exception as e:  # noqa: BLE001
                raise VideoDlError("attach_failed", f"连接微信失败:{e}")
            if not hasattr(ex, "download_video"):
                raise VideoDlError("unsupported", "当前通道不支持视频下载")
            try:
                r = ex.download_video(task_id, info["url"], info["aeskey"], tmp, info["length"])
            except Exception as e:  # noqa: BLE001
                raise VideoDlError("call_failed", f"下载调用失败:{e}")
            if not r.get("ok"):
                code = r.get("error") or "failed"
                raise VideoDlError(code, {"dlvideo_unsupported": "当前微信版本/通道还没适配视频下载",
                                          "not_logged_in": "微信还没登录完成"}.get(code, code))
        # 等文件下完:大小到达 length(或稳定且 ftyp 正常)
        deadline = time.time() + timeout
        last, stable = -1, 0
        while time.time() < deadline:
            sz = os.path.getsize(tmp) if os.path.exists(tmp) else 0
            want = info["length"]
            if sz > 0 and ((want and sz >= want) or (not want and sz == last)):
                stable += 1
                if stable >= 2:
                    break
            else:
                stable = 0
            last = sz
            time.sleep(0.5)
        if not (os.path.exists(tmp) and os.path.getsize(tmp) > 0 and _ftyp_ok(tmp)):
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise VideoDlError("download_failed", "视频下载失败(可能已过期或网络问题)")
        dst = _final_path(base, ct)
        shutil.move(tmp, dst)
        try:
            os.chmod(dst, 0o644)
        except OSError:
            pass
        return dst
