"""控制台里的全局配置：音色与复刻、大模型。

每个微信仍可以有自己的一份。本号文件存在且非空时用本号；没有时用全局。
全局文件在控制台容器的数据卷里。各微信容器通过 WXBOT_CONSOLE 去读，
请求带本容器的后台账号密码，控制台只把文件交给认得出的容器。
"""
import json
import os
import threading
import urllib.error
import urllib.request

_lock = threading.Lock()
# 容器里配了 http_proxy。控制台在内网，不能走那个代理，否则读全局配置会 502。
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def console_base():
    """控制台地址。新容器用环境变量；已经在跑的容器写一个文件即可，不用重建容器。"""
    env = (os.environ.get("WXBOT_CONSOLE") or "").strip().rstrip("/")
    if env:
        return env
    candidates = ["/home/wechat/.wxbot/console_url"]
    work = os.environ.get("WXBOT_WORK_DIR") or ""
    if work:
        candidates.append(os.path.join(work, "console_url"))
    try:
        import config
        candidates.append(os.path.join(config.WORK_DIR, "console_url"))
    except Exception:
        pass
    for path in candidates:
        try:
            with open(path, encoding="utf-8") as f:
                line = f.read().strip().rstrip("/")
        except OSError:
            continue
        if line:
            return line
    return ""


def _local_path(name):
    """本进程就是控制台时，直接读写数据卷，不绕 HTTP。"""
    data = os.environ.get("CONSOLE_DATA") or ""
    if data and os.path.isdir(data):
        return os.path.join(data, "global", name)
    return ""


def load(name):
    """读一份全局 JSON。读不到（没配控制台、网络失败、还没保存过）返回空 dict。"""
    local = _local_path(name)
    if local:
        return _read_file(local)
    base = console_base()
    if not base:
        return {}
    user = os.environ.get("WXBOT_UI_USER") or ""
    password = os.environ.get("WXBOT_UI_PASSWORD") or ""
    if not user or not password:
        return {}
    req = urllib.request.Request(base + "/api/console/global/" + name)
    token = (user + ":" + password).encode()
    import base64
    req.add_header("Authorization", "Basic " + base64.b64encode(token).decode())
    try:
        with _opener.open(req, timeout=4) as r:
            data = json.loads(r.read().decode("utf-8"))
    except (OSError, urllib.error.URLError, ValueError, TimeoutError):
        return {}
    return data if isinstance(data, dict) else {}


def fetch_bytes(name):
    """读控制台上的一个全局二进制文件，例如复刻样本。读不到返回 b""。"""
    local = _local_path(name)
    if local and os.path.isfile(local):
        try:
            with open(local, "rb") as f:
                return f.read()
        except OSError:
            return b""
    base = console_base()
    user = os.environ.get("WXBOT_UI_USER") or ""
    password = os.environ.get("WXBOT_UI_PASSWORD") or ""
    if not base or not user or not password:
        return b""
    import base64
    req = urllib.request.Request(base + "/api/console/global/" + name)
    req.add_header("Authorization", "Basic " + base64.b64encode((user + ":" + password).encode()).decode())
    try:
        with _opener.open(req, timeout=20) as r:
            return r.read()
    except (OSError, urllib.error.URLError, TimeoutError):
        return b""


def save(name, data):
    """整份写回全局文件。只有控制台进程（CONSOLE_DATA 指向数据卷）能写。"""
    path = _local_path(name)
    if not path:
        raise OSError("这里不是控制台，不能写全局配置")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with _lock:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)


def _read_file(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}
