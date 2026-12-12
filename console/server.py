"""wxbot 控制台:一个入口管理多个微信。

每个微信仍是一个独立容器(自己的微信、数据卷、Flask 后台 :5100、noVNC :6080),互不串号。
控制台是另一个容器,浏览器只连它(默认 :5090):
  - 账号注册表:自动纳入已有的 wxbot* 容器;「添加微信」按模板创建新容器(Docker Engine API,经挂载的 docker.sock)
  - 状态汇总:容器是否在跑、微信是否在跑/已登录、密钥、直发、机器人
  - 反向代理:/a/<账号>/... → 该容器的后台;/a/<账号>/websockify → 该容器的 noVNC(扫码/看桌面)
    控制台用同一套后台账号密码替你登录各容器,浏览器不再需要分别登录、也不用记端口
  - 旧页面(还没重做的)经代理嵌进新界面:注入脚本把它们的 /api 请求改到对应账号,注入样式统一外观

只用标准库 + aiohttp。配置全部来自环境变量(见 README「控制台」)。
"""
import asyncio
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import time
import uuid
from pathlib import Path

import aiohttp
from aiohttp import web

import uptime_tracker

ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"
NOVNC = Path(os.environ.get("CONSOLE_NOVNC_DIR", "/usr/share/novnc"))
DATA = Path(os.environ.get("CONSOLE_DATA", "/data"))
REGISTRY = DATA / "accounts.json"
PORT = int(os.environ.get("CONSOLE_PORT", "5090"))
DOCKER_SOCK = os.environ.get("DOCKER_SOCK", "/var/run/docker.sock")
NETWORK = os.environ.get("CONSOLE_NETWORK", "wxbot-net")
NAME_RE = re.compile(r"^wxbot(-[a-z0-9][a-z0-9-]*)?$")
ACCOUNT_PREFIX = os.environ.get("CONSOLE_ACCOUNT_PREFIX", "wxbot-acc")
UI_USER = os.environ.get("WXBOT_UI_USER", "admin")
UI_PASSWORD = os.environ.get("WXBOT_UI_PASSWORD", "")
SECRET = (os.environ.get("WXBOT_SECRET") or secrets.token_hex(16)).encode()
SESSION_HOURS = int(os.environ.get("CONSOLE_SESSION_HOURS", "24"))
COOKIE = "wxconsole"
STATUS_TTL = 3.0
UPTIME_EVERY = 20          # 在线稳定性采样间隔(秒)
INTERNAL_WEB, INTERNAL_VNC = 5100, 6080


# ---------------- 登录 ----------------

def _sign(payload):
    raw = json.dumps(payload, separators=(",", ":")).encode()
    mac = hmac.new(SECRET, raw, hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=") + "." + mac


def _verify(token):
    try:
        raw_b64, mac = token.rsplit(".", 1)
        raw = base64.urlsafe_b64decode(raw_b64.encode() + b"=" * (-len(raw_b64) % 4))
        if not hmac.compare_digest(hmac.new(SECRET, raw, hashlib.sha256).hexdigest(), mac):
            return None
        d = json.loads(raw)
        return d if d.get("exp", 0) > time.time() else None
    except Exception:  # noqa: BLE001 任何解析失败都当未登录
        return None


# 登录防爆破:
# 1) 登录校验全站串行,失败等 1 秒 → 全世界加起来每秒最多试 1 次密码(并发也绕不过)
# 2) 反代传了真实 IP(X-Real-IP / X-Forwarded-For)时,同一 IP 10 分钟错 5 次锁 15 分钟。
#    没传真实 IP 时所有人看起来是同一个来源(隧道),这时不按 IP 锁,免得别人故意输错把你也锁在外面。
FAIL_WINDOW, FAIL_PER_IP, LOCK_IP, FAIL_SLEEP = 600, 5, 900, 1.0
_fails = {}            # ip -> [时间…]
_locked = {}           # ip -> 解锁时间
_login_lock = None


def client_ip(request):
    """反代给的真实 IP;没有就返回 None(不按 IP 锁)。"""
    xff = request.headers.get("X-Forwarded-For", "")
    return request.headers.get("X-Real-IP") or (xff.split(",")[-1].strip() if xff else None)


def _login_locked(ip):
    return (_locked.get(ip, 0) - time.time()) if ip else 0


def _record_fail(ip):
    if not ip:
        return
    now = time.time()
    lst = [t for t in _fails.get(ip, []) if now - t < FAIL_WINDOW] + [now]
    _fails[ip] = lst
    if len(lst) >= FAIL_PER_IP:
        _locked[ip] = now + LOCK_IP
    if len(_fails) > 5000:                                  # 防止被随机 IP 撑爆内存
        for k in [k for k, v in _fails.items() if now - v[-1] > FAIL_WINDOW]:
            _fails.pop(k, None)


def is_https(request):
    return request.secure or request.headers.get("X-Forwarded-Proto", "").lower() == "https"


def logged_in(request):
    return bool(_verify(request.cookies.get(COOKIE, "")))


PUBLIC = ("/ui/login.html", "/ui/app.css", "/ui/login.js", "/ui/bundle.css", "/ui/bundle.js",
          "/api/console/login", "/api/console/auth", "/favicon.ico", "/novnc/package.json")
# 各微信容器用自己的后台账号密码来读全局配置。浏览器走登录 cookie，不走这里。
GLOBAL_READ = re.compile(
    r"^/api/console/global/(tts\.json|voice_keys\.json|llm_config\.json|net\.json|sample/[a-z0-9_]{1,32})$")


@web.middleware
async def security_headers(request, handler):
    resp = await handler(request)
    if not resp.prepared:
        resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")         # 别的网站不能把控制台套进 iframe 骗点击
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        # SPA 资源不要启发式缓存:加 no-cache 让浏览器每次用 ETag 校验,更新后立刻生效
        # (aiohttp static 只给 ETag/Last-Modified,不给 Cache-Control,Chrome 会直接用旧文件)
        pth = request.path
        if (pth.startswith("/ui/") and not pth.startswith("/ui/fonts/")) or pth == "/":
            resp.headers["Cache-Control"] = "no-cache"
    return resp


# ---------------- 发送接口 token 直通 ----------------
# 没登录控制台、但带了 API token 的发送请求,原样转给微信容器,由容器自己校验 token(不借控制台的登录态)。
# 只放这几个接口,和容器后台 server.py 的 _API_TOKEN_PATHS 一致。
TOKEN_PATHS = frozenset({"/api/send", "/api/send/status", "/api/upload", "/api/bot/push", "/api/bot/push/test",
                         "/api/direct/revoke", "/api/direct/send_tts"})
TOKEN_RE = re.compile(r"^/a/([a-z0-9]+)(/api/.+)$")


def _token_path(path):
    return path in TOKEN_PATHS or path.startswith("/api/send/status/")


async def _supplied_token(request):
    if request.headers.get("X-Wxbot-Token"):
        return True
    if request.method in ("POST", "PUT", "PATCH") and "json" in request.content_type:
        try:
            d = json.loads(await request.read() or b"{}")
        except ValueError:
            return False
        return isinstance(d, dict) and bool(d.get("token"))
    return False


async def _pick_accounts(request, acct_id, body):
    """/a/<id>/api/send 指定账号;裸 /api/send 可用 account(id / 微信号 / 昵称 / 备注 / 容器名)指定,不指定按顺序试。"""
    accts = sorted(load_registry()["accounts"], key=lambda a: (a.get("order", 1e9), a["id"]))
    if acct_id:
        return [a for a in accts if a["id"] == acct_id]
    want = request.query.get("account") or (body.get("account") if isinstance(body, dict) else None)
    if want:
        want = str(want).strip()
        hit = [a for a in accts if want in (a["id"], a.get("container"), a.get("label"))]
        if hit:
            return hit
        out = []
        for a in accts:                                       # 微信号 / 昵称要问容器
            hit = _status_cache.get(a["id"])
            st = hit[1] if hit else await account_status(a)
            if want in (st.get("wxid"), st.get("name")):
                out.append(a)
        return out
    return accts


async def token_proxy(request, acct_id, sub):
    ip = client_ip(request)
    wait = _login_locked(ip)
    if wait > 0:
        return web.json_response({"ok": False, "error": f"token 错误次数太多,{int(wait // 60) + 1} 分钟后再试"}, status=429)
    raw = await request.read()
    try:
        body = json.loads(raw) if raw and "json" in request.content_type else {}
    except ValueError:
        body = {}
    cands = await _pick_accounts(request, acct_id, body)
    if not cands:
        return web.json_response({"ok": False, "error": "没有这个微信(account 填控制台里的 id、微信号、昵称或备注)"}, status=404)
    headers = {k: v for k, v in request.headers.items() if k.lower() in ("content-type", "x-wxbot-token", "accept")}
    path = sub + (("?" + request.query_string) if request.query_string else "")
    last = None
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=180)) as s:    # 新会话:不带控制台的登录态
        for a in cands:
            try:
                async with s.request(request.method, f"http://{a['container']}:{INTERNAL_WEB}{path}",
                                     headers=headers, data=raw or None, allow_redirects=False) as r:
                    data = await r.read()
                    last = (r.status, r.headers.get("Content-Type", "application/json"), data)
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                last = (502, "application/json", json.dumps({"ok": False, "error": f"连不上 {a['container']}:{e.__class__.__name__}"}).encode())
                continue
            if r.status not in (401, 403):
                _fails.pop(ip, None) if ip else None
                break
    status, ctype, data = last
    if status in (401, 403):
        _record_fail(ip)
        print(f"[console] 发送接口 token 不对 ip={ip or request.remote} path={sub}", flush=True)
        await asyncio.sleep(FAIL_SLEEP)
        return web.json_response({"ok": False, "error": "token 不对"}, status=401)
    return web.Response(status=status, body=data, content_type=ctype.split(";")[0],
                        charset="utf-8" if "json" in ctype or "text" in ctype else None)


def _basic_account_ok(header):
    """各微信容器带自己的后台账号密码来取全局配置。和浏览器登录是两套。"""
    if not header or not header.lower().startswith("basic ") or not UI_PASSWORD:
        return False
    try:
        raw = base64.b64decode(header.split(" ", 1)[1].strip())
        user, password = raw.decode("utf-8").split(":", 1)
    except (ValueError, UnicodeError):
        return False
    return (hmac.compare_digest(user.encode(), UI_USER.encode())
            and hmac.compare_digest(password.encode(), UI_PASSWORD.encode()))


@web.middleware
async def auth_mw(request, handler):
    p = request.path
    if p in PUBLIC or p.startswith("/ui/fonts/") or logged_in(request):
        return await handler(request)
    if request.method == "GET" and GLOBAL_READ.match(p) and _basic_account_ok(request.headers.get("Authorization")):
        return await handler(request)
    m = TOKEN_RE.match(p)
    sub = m.group(2) if m else p
    if _token_path(sub) and await _supplied_token(request):
        return await token_proxy(request, m.group(1) if m else None, sub)
    if p.startswith("/api/") or p.startswith("/a/") and "/api/" in p:
        return web.json_response({"error": "需要登录"}, status=401)
    raise web.HTTPFound("/ui/login.html")


async def api_login(request):
    d = await request.json()
    if not UI_PASSWORD:
        return web.json_response({"ok": False, "error": "没有配置 WXBOT_UI_PASSWORD"}, status=503)
    global _login_lock
    ip = client_ip(request)
    wait = _login_locked(ip)
    if wait > 0:
        return web.json_response({"ok": False, "error": f"密码错误次数太多,{int(wait // 60) + 1} 分钟后再试"}, status=429)
    _login_lock = _login_lock or asyncio.Lock()
    async with _login_lock:
        ok = (hmac.compare_digest(str(d.get("username", "")).encode(), UI_USER.encode())      # bytes:中文密码不会 500
              & hmac.compare_digest(str(d.get("password", "")).encode(), UI_PASSWORD.encode()))
        if not ok:
            _record_fail(ip)
            print(f"[console] 登录失败 ip={ip or request.remote}", flush=True)
            await asyncio.sleep(FAIL_SLEEP)
            return web.json_response({"ok": False, "error": "账号或密码不对"}, status=401)
    _fails.pop(ip, None)
    resp = web.json_response({"ok": True})
    resp.set_cookie(COOKIE, _sign({"u": UI_USER, "exp": time.time() + SESSION_HOURS * 3600}),
                    httponly=True, samesite="Lax", secure=is_https(request), max_age=SESSION_HOURS * 3600)
    return resp


async def api_logout(request):
    resp = web.json_response({"ok": True})
    resp.del_cookie(COOKIE)
    return resp


async def api_auth(request):
    ok = logged_in(request)
    return web.json_response({"ok": ok, "user": UI_USER if ok else None})   # 没登录不暴露用户名


# ---------------- Docker ----------------

class Docker:
    """Docker Engine API(经 unix socket)。只做控制台需要的几件事。"""

    def __init__(self, sock=DOCKER_SOCK):
        self.sock = sock
        self._s = None

    def session(self):
        if self._s is None or self._s.closed:
            self._s = aiohttp.ClientSession(connector=aiohttp.UnixConnector(path=self.sock),
                                            timeout=aiohttp.ClientTimeout(total=60))
        return self._s

    async def req(self, method, path, body=None, params=None, ok=(200, 201, 204, 304)):
        async with self.session().request(method, "http://docker" + path, json=body, params=params) as r:
            text = await r.text()
            data = json.loads(text) if text and text[:1] in "[{" else text
            if r.status not in ok:
                msg = data.get("message") if isinstance(data, dict) else str(data)[:200]
                raise DockerError(r.status, msg or f"HTTP {r.status}")
            return data

    async def containers(self):
        return await self.req("GET", "/containers/json", params={"all": "1"})

    async def inspect(self, name):
        return await self.req("GET", f"/containers/{name}/json")

    async def action(self, name, op):
        return await self.req("POST", f"/containers/{name}/{op}")

    async def ensure_network(self):
        try:
            await self.req("GET", f"/networks/{NETWORK}")
        except DockerError as e:
            if e.status != 404:
                raise
            await self.req("POST", "/networks/create", {"Name": NETWORK, "Driver": "bridge"})

    async def connect(self, name):
        try:
            await self.req("POST", f"/networks/{NETWORK}/connect", {"Container": name})
        except DockerError as e:
            if "already exists" not in e.message and e.status != 403:
                raise

    async def exec(self, name, cmd, user="wechat"):
        ex = await self.req("POST", f"/containers/{name}/exec",
                            {"Cmd": cmd, "User": user, "AttachStdout": False, "AttachStderr": False})
        await self.req("POST", f"/exec/{ex['Id']}/start", {"Detach": True})


class DockerError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


docker = Docker()


# ---------------- 注册表 ----------------

def load_registry():
    try:
        d = json.loads(REGISTRY.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) and isinstance(d.get("accounts"), list) else {"accounts": []}
    except (OSError, ValueError):
        return {"accounts": []}


def save_registry(d):
    DATA.mkdir(parents=True, exist_ok=True)
    tmp = REGISTRY.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(REGISTRY)


def find(acct_id):
    for a in load_registry()["accounts"]:
        if a["id"] == acct_id:
            return a
    return None


SELF_ID = os.environ.get("HOSTNAME", "")


async def self_container():
    """控制台自己的容器名(不把自己当成微信账号)。"""
    try:
        return (await docker.inspect(SELF_ID))["Name"].lstrip("/")
    except Exception:  # noqa: BLE001
        return ""


async def adopt(include_ignored=False):
    """把已有的 wxbot* 微信容器纳入注册表(不重建、不改动),并接入控制台网络。返回新纳入的数量。
    手动从控制台移除的旧容器记在 ignored 里,启动时不再自动纳入;手动「扫描」(include_ignored)才会。"""
    me = await self_container()
    reg = load_registry()
    if include_ignored:
        reg["ignored"] = []
    known = {a["container"] for a in reg["accounts"]} | set(reg.get("ignored") or [])
    added = 0
    for c in await docker.containers():
        name = (c.get("Names") or ["/"])[0].lstrip("/")
        if name == me or not NAME_RE.match(name) or name in known or name.endswith("-old") or "-old-" in name:
            continue
        info = await docker.inspect(name)
        exposed = (info.get("Config") or {}).get("ExposedPorts") or {}
        labels = (info.get("Config") or {}).get("Labels") or {}
        if f"{INTERNAL_WEB}/tcp" not in exposed and labels.get("com.oppositenum.wxbot.account") is None:
            continue
        reg["accounts"].append({"id": _new_id(reg), "label": labels.get("com.oppositenum.wxbot.label") or "",
                                "container": name, "managed": bool(labels.get("com.oppositenum.wxbot.account")),
                                "created": int(time.time())})
        known.add(name)
        added += 1
    if added or include_ignored:
        save_registry(reg)
    for a in reg["accounts"]:
        try:
            await docker.connect(a["container"])
        except Exception:  # noqa: BLE001 容器没了/没在跑:状态里会体现
            pass
    return added


def _new_id(reg):
    used = {a["id"] for a in reg["accounts"]}
    n = 1
    while f"w{n}" in used:
        n += 1
    return f"w{n}"


# ---------------- 各容器后台的会话(控制台替浏览器登录) ----------------

class Backend:
    def __init__(self, container):
        self.container = container
        self.base = f"http://{container}:{INTERNAL_WEB}"
        jar = aiohttp.DummyCookieJar()
        self.s = aiohttp.ClientSession(cookie_jar=jar,
                                       timeout=aiohttp.ClientTimeout(total=120, sock_connect=3))
        self._cookie = ""
        self.lock = asyncio.Lock()

    async def login(self):
        async with self.s.post(self.base + "/api/auth/login",
                               json={"username": UI_USER, "password": UI_PASSWORD}) as r:
            sc = r.headers.get("Set-Cookie", "")
            if sc:
                self._cookie = sc.split(";", 1)[0]
            return r.status == 200

    async def request(self, method, path, **kw):
        """带登录态的请求;401 时登录一次再重试。返回 aiohttp 响应(调用方负责 release)。
        读完再关连接。force_close 会让对端在响应尾部多等一个往返,会话列表这种
        几十 KB 的响应会被拖到十几秒。"""
        headers = dict(kw.pop("headers", None) or {})
        if self._cookie and "cookie" not in {k.lower() for k in headers}:
            headers["Cookie"] = self._cookie
        r = await self.s.request(method, self.base + path, allow_redirects=False, headers=headers, **kw)
        if r.status == 401 or (r.status in (301, 302) and "/login" in r.headers.get("Location", "")):
            r.release()
            async with self.lock:
                await self.login()
            if "data" in kw and hasattr(kw["data"], "seek"):
                kw["data"].seek(0)
            if self._cookie:
                headers["Cookie"] = self._cookie
            r = await self.s.request(method, self.base + path, allow_redirects=False, headers=headers, **kw)
        return r

    async def json(self, path, timeout=4):
        r = await self.request("GET", path, timeout=aiohttp.ClientTimeout(total=timeout, sock_connect=2))
        try:
            if r.status != 200:
                return None
            return await r.json(content_type=None)
        finally:
            r.release()


_backends = {}


def backend(acct):
    b = _backends.get(acct["container"])
    if b is None:
        b = _backends[acct["container"]] = Backend(acct["container"])
    return b


# ---------------- 状态 ----------------

# 自动点「进入微信」:每次掉到「待进入」只自动试一轮(最多点 3 次)。
# 这一轮没进去就停手,直到恢复在线或人手动操作(启动/重启/点进入微信)——
# 2026-11-29 主号被微信判「账号状态异常,本次登录已失效」,旧逻辑每 10 分钟又点一轮,整夜反复发起登录,只会更糟。
_auto_enter_at = {}
# 「进入微信」按钮在屏幕正中偏下约 104px:按实际分辨率算(1920x1080 是 959,644;辛巴 1360x900 是 679,554)。
# 以前写死 959,636,在小屏容器里点空了,所以那个号永远自动进不去。
ENTER_CLICK = 'read W H < <(DISPLAY=:0 xdotool getdisplaygeometry); DISPLAY=:0 xdotool mousemove $((W/2-1)) $((H/2+104)) click 1'
_FAILED_FILE = DATA / "auto_enter_failed.json"      # 存盘:控制台重启后也不对异常账号再点一轮


def _load_failed():
    try:
        return set(json.loads(_FAILED_FILE.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return set()


def _save_failed():
    try:
        _FAILED_FILE.write_text(json.dumps(sorted(_auto_enter_failed)), encoding="utf-8")
    except OSError:
        pass


_auto_enter_failed = _load_failed()


def _schedule_auto_enter(acct):
    if acct["id"] in _auto_enter_at or acct["id"] in _auto_enter_failed:
        return
    _auto_enter_at[acct["id"]] = time.time()
    asyncio.ensure_future(_auto_enter(acct))


def _reset_auto_enter(acct_id):
    """恢复在线、或人手动操作之后,下次掉线可以再自动试一轮。"""
    _auto_enter_at.pop(acct_id, None)
    if acct_id in _auto_enter_failed:
        _auto_enter_failed.discard(acct_id)
        _save_failed()


async def _auto_enter(acct, tries=3):
    b = backend(acct)
    for _ in range(tries):
        try:
            await docker.exec(acct["container"], ["bash", "-lc", ENTER_CLICK])
        except Exception as e:  # noqa: BLE001
            print(f"[console] {acct['container']} 自动进入微信失败:{e}", flush=True)
            return
        for _ in range(6):
            await asyncio.sleep(3)
            try:
                ds = await b.json("/api/direct/status")
            except Exception:  # noqa: BLE001
                continue
            if isinstance(ds, dict) and ds.get("logged_in"):
                print(f"[console] {acct['container']} 已自动进入微信", flush=True)
                _status_cache.pop(acct["id"], None)
                return
    _auto_enter_failed.add(acct["id"])
    _save_failed()
    _status_cache.pop(acct["id"], None)
    print(f"[console] {acct['container']} 自动点了 {tries} 次「进入微信」还没登录,不再自动点,需要人工看看", flush=True)

_status_cache = {}


async def account_status(acct, fresh=False):
    hit = _status_cache.get(acct["id"])
    if hit and not fresh and time.time() - hit[0] < STATUS_TTL:
        return hit[1]
    st = {"id": acct["id"], "label": acct["label"], "container": acct["container"], "managed": acct.get("managed"),
          "state": "unknown", "container_state": "", "backend": False}
    try:
        info = await docker.inspect(acct["container"])
        cs = info.get("State") or {}
        st["container_state"] = cs.get("Status", "")
        st["started_at"] = cs.get("StartedAt", "")
        st["image"] = (info.get("Config") or {}).get("Image", "")
    except DockerError as e:
        st["state"] = "missing" if e.status == 404 else "error"
        st["error"] = e.message
        _status_cache[acct["id"]] = (time.time(), st)
        return st
    if st["container_state"] != "running":
        st["state"] = "stopped"
        _status_cache[acct["id"]] = (time.time(), st)
        return st
    b = backend(acct)
    try:
        # 单个号的后台卡住(登录后第一次解密、Frida 注入)不能拖住总览。
        # 超时就标成启动中,侧栏照常列出这个号。
        s, me, bot, mode = await asyncio.wait_for(asyncio.gather(
            b.json("/api/status", timeout=4), b.json("/api/me", timeout=4),
            b.json("/api/bot", timeout=4), b.json("/api/send_mode", timeout=4),
            return_exceptions=True), timeout=6)
    except asyncio.TimeoutError:
        # 这次请求可能把到该容器的连接留在半截状态,丢掉这条会话,下次重连。
        s = me = bot = mode = None
        stale = _backends.pop(acct["container"], None)
        if stale is not None:
            asyncio.create_task(stale.s.close())
    except Exception:  # noqa: BLE001
        s = me = bot = mode = None
    ok = lambda x: x if isinstance(x, dict) else None
    s, me, bot, mode = ok(s), ok(me), ok(bot), ok(mode)
    # 直发状态会把 Frida 注入微信,只在「直发」模式才查(界面发送模式下完全不碰微信进程)。
    ds = None
    if mode and mode.get("mode") == "direct":
        try:
            ds = ok(await b.json("/api/direct/status"))
        except Exception:  # noqa: BLE001
            ds = None
    st["backend"] = s is not None
    if s is None:
        st["state"] = "starting"
    else:
        st.update(wechat_running=bool(s.get("wechat_running")), logged_in=bool(s.get("logged_in")),
                  keys_ready=bool(s.get("keys_ready")), img_ready=bool(s.get("img_ready")))
        if not s.get("wechat_running"):
            st["state"] = "wechat_down"
        elif not s.get("logged_in"):
            st["state"] = "need_login"
        elif not s.get("keys_ready"):
            st["state"] = "keys_missing"
        else:
            st["state"] = "online"
    if me:
        st.update(wxid=me.get("wxid") or "", name=me.get("name") or "", head_url=me.get("head_url") or "")
    if ds:
        st["direct"] = {k: ds.get(k) for k in ("supported", "version", "attached", "logged_in", "revoke",
                                                "voice", "quote", "at")}
        # 容器/微信重启后,微信停在「进入微信」页:库文件都在,后台 /api/status 仍说已登录,
        # 但直发 agent 看得到微信进程里其实没登录。
        if st["state"] in ("online", "keys_missing") and ds.get("attached") and ds.get("logged_in") is False:
            st["state"] = "need_enter"
            if acct["id"] in _auto_enter_failed:
                st["state"] = "login_failed"          # 自动进入没成功:可能账号异常/要手机确认,等人处理
            else:
                _schedule_auto_enter(acct)
        elif ds.get("logged_in"):
            _reset_auto_enter(acct["id"])
    if bot:
        st["bot_running"] = bool(bot.get("running"))
    if mode:
        st["send_mode"] = mode.get("mode")
    _status_cache[acct["id"]] = (time.time(), st)
    return st


uptime = uptime_tracker.Store(str(DATA / "uptime.json"))


async def _uptime_loop():
    """后台定时采样每个号的状态,记录掉线/重新登录。不依赖页面是否开着。"""
    while True:
        try:
            for a in load_registry()["accounts"]:
                st = await account_status(a, fresh=True)
                uptime.feed(a["id"], st.get("state"))
        except Exception as e:  # noqa: BLE001
            print(f"[console] 在线统计采样出错:{e}", flush=True)
        await asyncio.sleep(UPTIME_EVERY)


async def api_accounts(request):
    reg = load_registry()
    accts = sorted(reg["accounts"], key=lambda a: (a.get("order", 1000), a.get("created", 0)))
    sts = await asyncio.gather(*(account_status(a, fresh=request.query.get("fresh") == "1") for a in accts))
    out = []
    for st in sts:
        st = dict(st)
        st["uptime"] = uptime.summary(st.get("id"))
        out.append(st)
    return web.json_response({"accounts": out})


async def api_uptime(request):
    """某个号的掉线/重新登录明细(最近 100 条事件)。"""
    aid = request.match_info["id"]
    return web.json_response({"summary": uptime.summary(aid), "events": uptime.events(aid, 100)})


async def api_scan(request):
    try:
        await docker.ensure_network()
        n = await adopt(include_ignored=True)
    except Exception as e:  # noqa: BLE001
        return web.json_response({"ok": False, "error": f"扫描失败:{e}"}, status=500)
    return web.json_response({"ok": True, "added": n})


# ---------------- 创建/启停/删除 ----------------

def _mac():
    return "00:1b:21:" + ":".join(f"{b:02x}" for b in os.urandom(3))


async def _account_image():
    img = os.environ.get("WXBOT_ACCOUNT_IMAGE")
    if img:
        return img
    try:
        return (await docker.inspect(SELF_ID))["Config"]["Image"]
    except Exception:  # noqa: BLE001
        raise web.HTTPBadRequest(text="没有配置 WXBOT_ACCOUNT_IMAGE,也读不到控制台自己的镜像")


async def api_create(request):
    d = await request.json()
    label = str(d.get("label") or "").strip()[:30]          # 备注,可空(空时显示微信昵称)
    reg = load_registry()
    used = {a["container"] for a in reg["accounts"]}
    names = {(c.get("Names") or ["/"])[0].lstrip("/") for c in await docker.containers()}
    n = 1
    while f"{ACCOUNT_PREFIX}{n}" in used | names:
        n += 1
    name = f"{ACCOUNT_PREFIX}{n}"
    acct_id = _new_id(reg)
    image = await _account_image()
    env = {
        "WXBOT_UI_AUTH": "1", "WXBOT_UI_USER": UI_USER, "WXBOT_UI_PASSWORD": UI_PASSWORD,
        "WXBOT_SECRET": secrets.token_hex(16), "VNC_PASSWORD": os.environ.get("VNC_PASSWORD", secrets.token_hex(8)),
        "WXBOT_SELF_CONTAINER": name, "WXBOT_BOT_AUTOSTART": "1", "WXBOT_SEND_MODE": "direct",
        "WXBOT_API_TOKEN": secrets.token_hex(24),          # 每个号自己的发送接口 token(在「发送接口」页复制)
        "WXBOT_MEDIA_CAPTURE": os.environ.get("WXBOT_MEDIA_CAPTURE", "1"),
        "TZ": os.environ.get("TZ", "Asia/Shanghai"), "SCREEN": os.environ.get("SCREEN", "1920x1080x24"),
        # 本号没单独保存音色 / 大模型时，去控制台读全局配置。控制台容器名在 wxbot-net 上可解析。
        "WXBOT_CONSOLE": os.environ.get("WXBOT_CONSOLE_URL", "http://wxbot-console:5090"),
    }
    # 不再把代理环境变量透传给新容器:项目一律直连(见 config.py)。微信自己支持配置代理,要用就在微信里配。
    body = {
        "Image": image, "Hostname": f"ubuntu-pc-{n}",
        "Env": [f"{k}={v}" for k, v in env.items()],
        "Labels": {"com.oppositenum.wxbot.account": acct_id, "com.oppositenum.wxbot.label": label},
        "HostConfig": {
            "Init": True, "ShmSize": 1 << 30, "SecurityOpt": ["seccomp=unconfined"], "CapAdd": ["SYS_PTRACE"],
            "RestartPolicy": {"Name": "unless-stopped"}, "NetworkMode": NETWORK,
            "Mounts": [{"Type": "volume", "Source": f"{name}-home", "Target": "/home/wechat"},
                       {"Type": "volume", "Source": f"{name}-data", "Target": "/app/accounts"}],
        },
        "NetworkingConfig": {"EndpointsConfig": {NETWORK: {"MacAddress": _mac(), "Aliases": [name]}}},
    }
    try:
        await docker.ensure_network()
        await docker.req("POST", "/containers/create", body, params={"name": name})
        await docker.action(name, "start")
    except DockerError as e:
        return web.json_response({"ok": False, "error": f"创建容器失败:{e.message}"}, status=500)
    reg = load_registry()
    reg["accounts"].append({"id": acct_id, "label": label, "container": name, "managed": True,
                            "created": int(time.time())})
    save_registry(reg)
    return web.json_response({"ok": True, "id": acct_id, "container": name})


# ---------------- 全局配置（音色与复刻、大模型） ----------------
# 存在控制台数据卷 /data/global。各微信没单独保存过时来读这份。
# 本号已经有自己的文件时，读到的全局配置不会盖掉它（各容器自己判断）。

GLOBAL_DIR = DATA / "global"
GLOBAL_FILES = {"tts.json": "tts.json", "voice_keys.json": "voice_keys.json", "llm_config.json": "llm_config.json", "net.json": "net.json"}


def _global_file(name):
    rel = GLOBAL_FILES.get(name)
    if not rel:
        return None
    return GLOBAL_DIR / rel


async def api_global_sample(request):
    """某个全局复刻音色的样本 wav。各微信合成前按需来取。"""
    key = request.match_info["name"][7:]          # sample/<key>
    if not re.fullmatch(r"[a-z0-9_]{1,32}", key or ""):
        return web.Response(status=404)
    data = _read_global("tts.json")
    voice = (data.get("voices") or {}).get(key) or {}
    sample = voice.get("sample") or ""
    root = str(GLOBAL_DIR.resolve())
    try:
        real = os.path.realpath(sample)
    except OSError:
        return web.Response(status=404)
    if not real.startswith(root + os.sep) or not os.path.isfile(real):
        return web.Response(status=404)
    return web.FileResponse(real)


async def api_global_get(request):
    if request.match_info["name"].startswith("sample/"):
        return await api_global_sample(request)
    path = _global_file(request.match_info["name"])
    if path is None:
        return web.json_response({"error": "没有这份配置"}, status=404)
    if not path.is_file():
        return web.json_response({})
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return web.json_response({})
    return web.json_response(data if isinstance(data, dict) else {})


def _write_global(name, data):
    path = _global_file(name)
    GLOBAL_DIR.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _read_global(name):
    path = _global_file(name)
    if path is None or not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


async def api_global_put(request):
    """浏览器登录后整份保存。容器只读，不能从这里写。"""
    name = request.match_info["name"]
    if _global_file(name) is None:
        return web.json_response({"ok": False, "error": "没有这份配置"}, status=404)
    data = await request.json()
    if not isinstance(data, dict):
        return web.json_response({"ok": False, "error": "配置必须是对象"}, status=400)
    _write_global(name, data)
    return web.json_response({"ok": True})


def _global_env():
    """让音色、复刻、大模型读写控制台数据卷里的全局文件，不碰某个微信自己的文件。
    控制台是 python3 /app/console/server.py 起的，默认找不到 /app 下的 core 和 config。"""
    root = str(ROOT.parent)
    if root not in sys.path:
        sys.path.insert(0, root)
    os.environ["CONSOLE_DATA"] = str(DATA)
    os.environ["WXBOT_GLOBAL_HOME"] = "1"
    os.environ["WXBOT_VOICE_KEYS"] = str(GLOBAL_DIR / "voice_keys.json")
    os.environ["WXBOT_LLM_CONFIG"] = str(GLOBAL_DIR / "llm_config.json")
    import config as cfg
    # tts.json 就放在 /data/global/tts.json，和各微信来读的文件是同一个。
    # 复刻样本在 /data/global/voice_clone，各微信用时再按音色拉取。
    cfg.WORK_DIR = str(GLOBAL_DIR)
    os.makedirs(cfg.WORK_DIR, exist_ok=True)


async def _with_global(fn):
    """在线程里跑，避免复刻时的网络请求堵住控制台。"""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, fn)


async def api_global_tts_get(request):
    def run():
        _global_env()
        from core import tts, voice_keys, voice_providers
        out = tts.get_config()
        try:
            out["edge_voices"] = tts.list_edge_voices()
        except tts.TTSError as e:
            out.update(edge_voices=[], edge_error=e.message)
        keys = voice_keys.view()
        providers = []
        for p in voice_providers.catalog():
            k = keys.get(p["id"]) or {"keys": [], "auto_enroll": None}
            providers.append(dict(p, keys=k["keys"], auto_enroll=p["auto_enroll_default"] if k["auto_enroll"] is None
                                  else k["auto_enroll"]))
        out["providers"] = providers
        out["scope"] = "global"
        return out
    return web.json_response(await _with_global(run))


async def api_global_tts_set(request):
    data = await request.json()

    def run():
        _global_env()
        from core import tts
        # 全局页写的就是全局文件。tts 在「本号文件为空」时会去读全局再抄回，
        # 这里 WORK_DIR 已经指向全局目录，读写是同一份。
        if data.get("voice"):
            v = data["voice"]
            out = tts.save_voice(v.get("key"), v)
        elif data.get("delete"):
            out = tts.delete_voice(str(data["delete"]))
        elif "keep_only" in data:
            out = tts.keep_only([str(k) for k in data["keep_only"] or []])
        elif "hidden" in data:
            out = tts.set_hidden([str(k) for k in data["hidden"] or []])
        else:
            out = tts.get_config()
        if data.get("default"):
            out = tts.set_default(str(data["default"]))
        if data.get("send_as"):
            out = tts.set_send_as(str(data["send_as"]))
        out["ok"] = True
        out["scope"] = "global"
        return out
    try:
        return web.json_response(await _with_global(run))
    except Exception as e:  # noqa: BLE001
        code = getattr(e, "code", "")
        status = 400 if code else 500
        return web.json_response({"ok": False, "code": code, "error": getattr(e, "message", None) or str(e)}, status=status)


async def api_global_tts_preview(request):
    data = await request.json()

    def run():
        _global_env()
        from core import tts
        import config as cfg
        return tts.synth(data.get("text") or "你好，这是试听。", data.get("voice"), data.get("rate"),
                         data.get("pitch"), data.get("volume"),
                         out_dir=os.path.join(cfg.WORK_DIR, "tts_preview"))
    try:
        path = await _with_global(run)
    except Exception as e:  # noqa: BLE001
        return web.json_response({"ok": False, "error": getattr(e, "message", None) or str(e)}, status=400)
    body = Path(path).read_bytes()
    try:
        os.remove(path)
    except OSError:
        pass
    return web.Response(body=body, content_type="audio/mpeg")


async def api_global_tts_clone(request):
    form = await request.post()
    if form.get("consent") != "1":
        return web.json_response({"ok": False, "error": "请确认这是本人或已获授权的声音"}, status=400)
    upload = form.get("file")
    from_voice = str(form.get("from_voice") or "").strip()
    if upload is None and not from_voice:
        return web.json_response({"ok": False, "error": "缺少录音文件"}, status=400)
    src = None
    if upload is not None and getattr(upload, "file", None) is not None:
        _global_env()
        import config as cfg
        d = Path(cfg.WORK_DIR) / "voice_clone"
        d.mkdir(parents=True, exist_ok=True)
        ext = os.path.splitext(getattr(upload, "filename", "") or "")[1][:8]
        src = str(d / (time.strftime("%Y%m%d-%H%M%S") + "-upload" + ext))
        Path(src).write_bytes(upload.file.read())
    label = str(form.get("label") or "").strip()[:30] or "复刻音色"
    provider = str(form.get("provider") or "aliyun")
    model = str(form.get("model") or "") or None
    speaker = str(form.get("speaker_id") or "")

    def run():
        _global_env()
        from core import tts, voice_clone
        key, _vid, secs = voice_clone.create_voice(src, label, provider=provider, model=model,
                                                   opts={"speaker_id": speaker}, from_voice=from_voice or None)
        return dict(tts.get_config(), ok=True, key=key, sample_seconds=round(secs, 1), scope="global")
    try:
        return web.json_response(await _with_global(run))
    except Exception as e:  # noqa: BLE001
        return web.json_response({"ok": False, "code": getattr(e, "code", ""),
                                  "error": getattr(e, "message", None) or str(e)}, status=400)


async def api_global_voice_keys(request):
    data = await request.json()

    def run():
        _global_env()
        from core import voice_keys, voice_providers
        pid, action = data.get("provider"), data.get("action")
        if pid not in voice_providers.PROVIDERS:
            raise ValueError("不支持的厂商")
        if action == "add":
            voice_keys.add(pid, data.get("key"), data.get("label") or "", data.get("group") or "")
        elif action == "update":
            voice_keys.update(pid, data.get("id"), label=data.get("label"), group=data.get("group"),
                              enabled=data.get("enabled"))
        elif action == "reset":
            voice_keys.update(pid, data.get("id"), reset=True)
        elif action == "delete":
            voice_keys.remove(pid, data.get("id"))
        elif action == "auto_enroll":
            voice_keys.set_auto_enroll(pid, bool(data.get("on")))
        else:
            raise ValueError("action 不对")
        keys = voice_keys.view()
        out = []
        for p in voice_providers.catalog():
            k = keys.get(p["id"]) or {"keys": [], "auto_enroll": None}
            out.append(dict(p, keys=k["keys"], auto_enroll=p["auto_enroll_default"] if k["auto_enroll"] is None
                            else k["auto_enroll"]))
        return {"providers": out}
    try:
        return web.json_response(await _with_global(run))
    except ValueError as e:
        return web.json_response({"ok": False, "error": str(e)}, status=400)


async def api_global_llm_get(request):
    def run():
        _global_env()
        from core import llm
        cfg = llm.load_cfg()

        def one(p):
            base, key, model = llm.creds(cfg, p)
            return {"base_url": base, "model": model, "has_key": bool(key)}
        return {"configured": llm.available(), "scope": "global",
                "provider": cfg.get("provider", "claude"),
                "vision_provider": cfg.get("vision_provider", ""),
                "tools_provider": cfg.get("tools_provider", ""),
                "tools_model": cfg.get("tools_model", ""),
                "tool_route": llm.route_info(cfg, "tools"),
                "image": llm.image_info(cfg),
                "route_diagnostics": [],
                "grok_reasoning_effort": llm.reasoning_effort("grok", cfg) or "low",
                "gpt_reasoning_effort": llm.reasoning_effort("gpt", cfg) or "low",
                "reasoning_efforts": list(llm.REASONING_EFFORTS),
                "claude": one("claude"), "gpt": one("gpt"), "grok": one("grok")}
    return web.json_response(await _with_global(run))


async def api_global_llm_set(request):
    """和各微信后台的 /api/llm/config 同一套字段，写到全局文件。"""
    body = await request.json()

    def run():
        _global_env()
        from core import llm
        llm.apply_config(llm.load_cfg(), body)
        return {"ok": True, "configured": llm.available(), "scope": "global"}
    try:
        return web.json_response(await _with_global(run))
    except Exception as e:  # noqa: BLE001
        return web.json_response({"ok": False, "error": getattr(e, "message", None) or str(e)}, status=400)


async def api_global_llm_test(request):
    def run():
        _global_env()
        from core import llm
        cfg = llm.load_cfg()
        out = {}
        for p in llm.PROVIDERS:
            _base, key, model = llm.creds(cfg, p)
            if not key:
                out[p] = "未配置"
                continue
            try:
                c = dict(cfg)
                c.update(provider=p, probe=True, single_attempt=True, max_tokens=32)
                if p == "grok":
                    c["grok_reasoning_effort"] = "low"
                r = llm.chat("只回OK两个字", [{"role": "user", "content": "OK"}], c)
                out[p] = f"✅ 通 ({model})" if r else "⚠️ 空响应"
            except Exception as e:  # noqa: BLE001
                out[p] = "❌ " + str(e)[:80]
        out["vision"] = "跳过（全局页只测三套聊天中转）"
        return out
    return web.json_response(await _with_global(run))


async def api_action(request):
    acct = find(request.match_info["id"])
    if not acct:
        return web.json_response({"ok": False, "error": "没有这个账号"}, status=404)
    op = (await request.json()).get("op")
    try:
        if op in ("start", "stop", "restart"):
            await docker.action(acct["container"], op)
        elif op == "restart_wechat":
            await docker.exec(acct["container"], ["bash", "-lc",
                              "pkill -x wechat; for i in $(seq 1 10); do pgrep -x wechat >/dev/null || break; sleep 1; done; "
                              "export DISPLAY=:0 XDG_RUNTIME_DIR=/tmp/runtime-$(id -u); cd ~; "
                              "unset http_proxy https_proxy all_proxy HTTP_PROXY HTTPS_PROXY ALL_PROXY; "
                              "nohup wechat >/dev/null 2>&1 &"])
        elif op == "enter_wechat":
            # 4.1.13 重启后的「进入微信」按钮(1920x1080 屏幕上登录框居中)
            await docker.exec(acct["container"], ["bash", "-lc", ENTER_CLICK])
        else:
            return web.json_response({"ok": False, "error": "不支持的操作"}, status=400)
    except DockerError as e:
        return web.json_response({"ok": False, "error": e.message}, status=500)
    _status_cache.pop(acct["id"], None)
    if op in ("start", "restart", "restart_wechat", "enter_wechat"):
        _reset_auto_enter(acct["id"])                 # 人手动操作过:微信起来后可以再自动试一轮
    return web.json_response({"ok": True})


async def api_update(request):
    acct_id = request.match_info["id"]
    d = await request.json()
    reg = load_registry()
    for a in reg["accounts"]:
        if a["id"] == acct_id:
            if "label" in d:                                   # 备注;传空字符串 = 清掉,改显示微信昵称
                a["label"] = str(d["label"] or "").strip()[:30]
            if isinstance(d.get("order"), int):
                a["order"] = d["order"]
            save_registry(reg)
            _status_cache.pop(acct_id, None)
            return web.json_response({"ok": True})
    return web.json_response({"ok": False, "error": "没有这个账号"}, status=404)


async def _volume_names(acct):
    """这个微信自己的数据卷。控制台创建的号卷名固定;纳入进来的旧容器按实际挂载,避免误删别的卷。"""
    name = acct["container"]
    if acct.get("managed"):
        return [f"{name}-home", f"{name}-data"]
    try:
        info = await docker.inspect(name)
    except DockerError as e:
        if e.status == 404:
            return []
        raise
    return [m["Name"] for m in (info.get("Mounts") or [])
            if m.get("Type") == "volume" and m.get("Name")]


async def _remove_container(acct, purge):
    """删掉这个微信的容器。purge 时再删它的数据卷。容器已经不在时视为删完。"""
    volumes = await _volume_names(acct) if purge else []
    await docker.req("DELETE", f"/containers/{acct['container']}", params={"force": "1"}, ok=(204, 404))
    for v in dict.fromkeys(volumes):
        await docker.req("DELETE", f"/volumes/{v}", ok=(204, 404))


async def api_delete(request):
    """从控制台删除这个微信,并删掉它的容器。purge=1 再删数据卷(登录状态、聊天记录、密钥全部清掉)。
    容器已经不存在时只移出列表。"""
    acct = find(request.match_info["id"])
    if not acct:
        return web.json_response({"ok": False, "error": "没有这个账号"}, status=404)
    purge = request.query.get("purge") == "1"
    try:
        await _remove_container(acct, purge)
    except DockerError as e:
        return web.json_response({"ok": False, "error": e.message}, status=500)
    reg = load_registry()
    reg["accounts"] = [a for a in reg["accounts"] if a["id"] != acct["id"]]
    if not acct.get("managed"):
        reg["ignored"] = sorted(set(reg.get("ignored") or []) | {acct["container"]})
    save_registry(reg)
    uptime.forget(acct["id"])
    b = _backends.pop(acct["container"], None)
    if b:
        await b.s.close()
    return web.json_response({"ok": True})


# ---------------- 反向代理 ----------------

HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers",
       "transfer-encoding", "upgrade", "host", "cookie", "content-length", "content-encoding", "set-cookie"}

SHIM = """<script>(function(){var P=%s;
function fix(u){return (typeof u==='string'&&u.charAt(0)==='/'&&u.charAt(1)!=='/'&&u.indexOf(P+'/')!==0)?P+u:u;}
var F=window.fetch;window.fetch=function(u,o){if(u&&u.url&&!(typeof u==='string'))return F.call(this,u,o);return F.call(this,fix(u),o);};
var O=XMLHttpRequest.prototype.open;XMLHttpRequest.prototype.open=function(m,u){arguments[1]=fix(u);return O.apply(this,arguments);};
var A=window.open;window.open=function(u){arguments[0]=fix(u);return A.apply(this,arguments);};
try{var R=location.replace.bind(location);location.replace=function(u){return R(fix(u));};}catch(e){}
window.__wxconsole=P;})();</script>
<link rel="stylesheet" href="/ui/legacy.css">"""
ATTR_RE = re.compile(r'''((?:src|href|action)=["'])/(?!/|a/)''')


def _inject(html, prefix):
    html = ATTR_RE.sub(lambda m: m.group(1) + prefix + "/", html)
    shim = SHIM % json.dumps(prefix)
    m = re.search(r"<head[^>]*>", html, re.I)
    return html[:m.end()] + shim + html[m.end():] if m else shim + html


async def proxy(request, acct=None, tail=None):
    acct = acct or find(request.match_info["id"])
    if not acct:
        return web.json_response({"error": "没有这个账号"}, status=404)
    tail = tail if tail is not None else request.match_info.get("tail", "")
    if tail == "websockify":
        return await ws_proxy(request, acct)
    path = "/" + tail + (("?" + request.query_string) if request.query_string else "")
    headers = {k: v for k, v in request.headers.items() if k.lower() not in HOP and k.lower() != "referer"}
    body = await request.read() if request.can_read_body else None
    b = backend(acct)
    try:
        try:
            r = await b.request(request.method, path, headers=headers, data=body)
        except aiohttp.ServerDisconnectedError:
            # 复用的连接被这个微信的后台关掉了(它重启或空闲超时)。丢掉这条会话重连一次。
            stale = _backends.pop(acct["container"], None)
            if stale is not None:
                asyncio.create_task(stale.s.close())
            if body is not None:
                return web.json_response({"error": "这个微信的后台刚断开，请再试一次"}, status=502)
            r = await backend(acct).request(request.method, path, headers=headers)
    except (aiohttp.ClientError, asyncio.TimeoutError) as e:
        return web.json_response({"error": f"连不上这个微信的后台({acct['label'] or acct['container']}):{e.__class__.__name__}"},
                                 status=502)
    try:
        out_headers = {k: v for k, v in r.headers.items() if k.lower() not in HOP}
        if r.status in (301, 302, 303, 307, 308) and r.headers.get("Location", "").startswith("/"):
            out_headers["Location"] = f"/a/{acct['id']}" + r.headers["Location"]
        ctype = r.headers.get("Content-Type", "")
        if "text/html" in ctype:
            html = await r.text()
            # 只给真正的网页注入路径修正脚本;后台返回的一句话错误(如 not-downloaded)原样给,别被脚本污染
            if re.search(r"<(!doctype|html|head|body)", html[:4000], re.I):
                html = _inject(html, f"/a/{acct['id']}")
            resp = web.Response(status=r.status, text=html, content_type="text/html")
            resp.set_cookie("wxacct", acct["id"], samesite="Lax")
            return resp
        resp = web.StreamResponse(status=r.status, headers=out_headers)
        await resp.prepare(request)
        async for chunk in r.content.iter_chunked(64 * 1024):
            await resp.write(chunk)
        await resp.write_eof()
        return resp
    finally:
        r.release()


async def fallback_proxy(request):
    """旧页面里动态拼出来的绝对路径(如 <img src="/api/avatar…">)没被改写:按 Referer 或最近打开的账号转发。"""
    ref = request.headers.get("Referer", "")
    m = re.search(r"/a/([a-z0-9]+)/", ref)
    acct_id = m.group(1) if m else request.cookies.get("wxacct")
    acct = find(acct_id) if acct_id else None
    if not acct:
        return web.json_response({"error": "不知道是哪个微信的请求"}, status=404)
    return await proxy(request, acct, request.path.lstrip("/"))


async def ws_proxy(request, acct):
    """noVNC 的 WebSocket:浏览器 ↔ 控制台 ↔ 该容器 websockify。"""
    ws = web.WebSocketResponse(protocols=("binary", "base64"), max_msg_size=0)
    await ws.prepare(request)
    url = f"ws://{acct['container']}:{INTERNAL_VNC}/websockify"
    try:
        async with aiohttp.ClientSession() as s, s.ws_connect(url, protocols=("binary",), max_msg_size=0) as up:
            async def pump(src, dst):
                async for msg in src:
                    if msg.type == aiohttp.WSMsgType.BINARY:
                        await dst.send_bytes(msg.data)
                    elif msg.type == aiohttp.WSMsgType.TEXT:
                        await dst.send_str(msg.data)
                    else:
                        break
            await asyncio.gather(pump(ws, up), pump(up, ws), return_exceptions=True)
    except Exception:  # noqa: BLE001 容器没起/断开:关掉浏览器这端即可
        pass
    await ws.close()
    return ws


# ---------------- 静态 ----------------

async def index(request):
    return web.FileResponse(STATIC / "index.html")


async def import_llm(request):
    """把一个微信的整份模型配置(含密钥)复制到另一个。密钥只在服务端移动,不返回浏览器。"""
    body = await request.json()
    src, dst = find(body.get("from") or ""), find(request.match_info["id"])
    if not src or not dst:
        return web.json_response({"ok": False, "error": "没有这个微信"}, status=404)
    if src["id"] == dst["id"]:
        return web.json_response({"ok": False, "error": "不能从自己导入"}, status=400)
    cfg = await backend(src).json("/api/llm/export", timeout=15)
    if not isinstance(cfg, dict) or not cfg:
        return web.json_response({"ok": False, "error": "读不到那个微信的模型配置"}, status=502)
    r = await backend(dst).request("POST", "/api/llm/import", json=cfg,
                                   timeout=aiohttp.ClientTimeout(total=20))
    try:
        data = await r.json(content_type=None)
    finally:
        r.release()
    return web.json_response(data if isinstance(data, dict) else {"ok": False}, status=r.status)


def _bundle(parts):
    """首页原来一次要二十多个 css/js。前面的 HTTP/2 并发一高就 REFUSED_STREAM,
    样式和脚本成片丢失,页面只剩没样式的壳。合并成一个文件,首页只剩两个请求。"""
    chunks = []
    for rel in parts:
        p = STATIC / rel
        chunks.append(f"\n/* {rel} */\n")
        chunks.append(p.read_text(encoding="utf-8"))
    body = "".join(chunks).encode("utf-8")
    return web.Response(body=body, content_type="text/css" if parts[0].endswith(".css") else "text/javascript",
                        charset="utf-8", headers={"Cache-Control": "no-cache"})


_CSS_PARTS = ["app.css"] + [f"pages/{n}.css" for n in (
    "bot", "schedule", "ai", "persona", "battle", "direct", "api", "voices",
    "moments", "settings", "webhook", "voicecall", "faq")]
_JS_PARTS = ["app.js"] + [f"pages/{n}.js" for n in (
    "bot", "schedule", "ai", "persona", "battle", "direct", "api", "voices",
    "moments", "settings", "webhook", "voicecall", "faq", "global")]


async def ui_bundle_css(request):
    return _bundle(_CSS_PARTS)


async def ui_bundle_js(request):
    return _bundle(_JS_PARTS)


async def vnc_info(request):
    """noVNC 连接参数:旧镜像的 x11vnc 无密码,新镜像用 VNC_PASSWORD。"""
    return web.json_response({"password": os.environ.get("VNC_PASSWORD", "")})


async def novnc_package(request):
    """发行版的 noVNC 不带 package.json,页面读版本号会 404 并在控制台报错。补一个最小文件。"""
    return web.json_response({"name": "novnc", "version": "1.3.0"})


def make_app():
    app = web.Application(middlewares=[security_headers, auth_mw], client_max_size=200 * 1024 * 1024)
    app.add_routes([
        web.post("/api/console/login", api_login),
        web.post("/api/console/logout", api_logout),
        web.get("/api/console/auth", api_auth),
        web.get("/api/console/accounts", api_accounts),
        web.post("/api/console/accounts", api_create),
        web.post("/api/console/scan", api_scan),
        web.get("/api/console/accounts/{id}/uptime", api_uptime),
        web.patch("/api/console/accounts/{id}", api_update),
        web.delete("/api/console/accounts/{id}", api_delete),
        web.post("/api/console/accounts/{id}/action", api_action),
        web.get("/api/console/vnc", vnc_info),
        web.get("/", index),
        web.post("/api/console/accounts/{id}/import_llm", import_llm),
        web.get("/api/console/global/{name}", api_global_get),
        web.put("/api/console/global/{name}", api_global_put),
        web.get("/api/console/global/tts/config", api_global_tts_get),
        web.post("/api/console/global/tts/config", api_global_tts_set),
        web.post("/api/console/global/tts/preview", api_global_tts_preview),
        web.post("/api/console/global/tts/clone", api_global_tts_clone),
        web.post("/api/console/global/voice/keys", api_global_voice_keys),
        web.get("/api/console/global/llm", api_global_llm_get),
        web.post("/api/console/global/llm/config", api_global_llm_set),
        web.post("/api/console/global/llm/test", api_global_llm_test),
        web.get("/ui/bundle.css", ui_bundle_css),
        web.get("/ui/bundle.js", ui_bundle_js),
        web.get("/novnc/package.json", novnc_package),
        web.route("*", "/a/{id}/{tail:.*}", proxy),
    ])
    app.router.add_static("/ui/", STATIC, show_index=False)
    if NOVNC.is_dir():
        app.router.add_static("/novnc/", NOVNC, show_index=False)
    app.router.add_route("*", "/{tail:(api|static)/.*}", fallback_proxy)

    async def on_start(app):
        try:
            await docker.ensure_network()
            n = await adopt()
            print(f"[console] 纳入已有微信容器 {n} 个", flush=True)
        except Exception as e:  # noqa: BLE001 没挂 docker.sock 时只能用注册表里已有的
            print(f"[console] 扫描容器失败:{e}", flush=True)

        app["uptime_task"] = asyncio.ensure_future(_uptime_loop())

    async def on_stop(app):
        t = app.get("uptime_task")
        if t:
            t.cancel()
        uptime.save()
        for b in _backends.values():
            await b.s.close()
        s = getattr(docker, "_s", None)
        if s and not s.closed:
            await s.close()
    app.on_startup.append(on_start)
    app.on_cleanup.append(on_stop)
    return app


if __name__ == "__main__":
    web.run_app(make_app(), host=os.environ.get("CONSOLE_BIND", "0.0.0.0"), port=PORT, access_log=None)
