"""wxbot 后台：REST API + 静态前端 + 定时增量解密。

启动： python3 server.py
访问： http://localhost:5100
"""
import json
import os
import re
import threading
import time

from flask import Flask, jsonify, request, send_file, send_from_directory, Response, session, redirect
import io
import zipfile
import tempfile

import config
from core import decrypt, contacts, messages, avatars, docker_wx, sender
from core import bot as botmod
from tools import wxbot_config

app = Flask(__name__, static_folder=None)
app.secret_key = os.environ.get("WXBOT_SECRET") or os.environ.get("WXBOT_ADMIN_READ_TOKEN") or os.urandom(32)
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_REFRESH_EACH_REQUEST"] = False
app.config["PERMANENT_SESSION_LIFETIME"] = int(os.environ.get("WXBOT_UI_IDLE") or 600)
from core.personalization_api import bp as personalization_bp
app.register_blueprint(personalization_bp)

@app.get("/personalization")
def personalization_page():
    return send_from_directory(os.path.join(config.PROJECT_DIR, "static"), "personalization.html")



from core import account_session as sessions

_UI_PUBLIC = frozenset({"/login", "/api/auth/login", "/api/auth/logout"})


def _ui_auth_enabled():
    return os.environ.get("WXBOT_UI_AUTH", "1") != "0"


def _ui_credentials():
    user = (os.environ.get("WXBOT_UI_USER") or "").strip()
    password = os.environ.get("WXBOT_UI_PASSWORD") or ""
    if not user or not password:
        return None
    return user, password


def _ui_idle_seconds():
    try:
        return max(30, int(os.environ.get("WXBOT_UI_IDLE") or 600))
    except (TypeError, ValueError):
        return 600


def _touch_ui_session():
    session["ui_auth"] = True
    session["ui_seen"] = int(time.time())
    session.permanent = True
    session.modified = True


def _ui_activity_request():
    path = request.path or "/"
    if path == "/api/auth/touch" or request.method not in ("GET", "HEAD", "OPTIONS"):
        return True
    return not path.startswith("/api/")


_API_TOKEN_PATHS = frozenset({
    "/api/send", "/api/send/status", "/api/upload",
    "/api/bot/push", "/api/bot/push/test", "/api/direct/revoke", "/api/direct/send_tts",
})


def _api_token_request():
    """本机收发接口凭据。只放行消息 hook 和发送，不打开其余后台。

    请求头 X-Wxbot-Token，或 JSON 里的 token。后者给不能加请求头的调用方。
    """
    path = request.path or "/"
    if path not in _API_TOKEN_PATHS and not path.startswith("/api/send/status"):
        return False
    import hmac
    expected = os.environ.get("WXBOT_API_TOKEN", "")
    supplied = request.headers.get("X-Wxbot-Token", "")
    if not supplied and request.method in ("POST", "PUT", "PATCH"):
        body = request.get_json(force=True, silent=True) or {}
        if isinstance(body, dict):
            supplied = str(body.get("token") or "")
    return bool(expected and supplied) and hmac.compare_digest(expected.encode(), supplied.encode())


def _ui_logged_in():
    if _api_token_request():
        return True
    if session.get("ui_auth") is True:
        seen = session.get("ui_seen") or 0
        if time.time() - seen <= _ui_idle_seconds():
            return True
        session.clear()
        return False
    import hmac
    expected = os.environ.get("WXBOT_ADMIN_READ_TOKEN", "")
    supplied = request.headers.get("X-Wxbot-Admin-Token", "")
    return bool(expected and supplied) and hmac.compare_digest(expected.encode(), supplied.encode())


@app.get("/login")
def login_page():
    if _ui_logged_in():
        return redirect("/")
    return send_from_directory(os.path.join(config.PROJECT_DIR, "static"), "login.html")


@app.post("/api/auth/login")
def api_auth_login():
    body = request.get_json(silent=True) or {}
    user = str(body.get("username") or "")
    password = str(body.get("password") or "")
    expect = _ui_credentials()
    if not expect:
        return jsonify({"ok": False, "error": "未配置 WXBOT_UI_USER / WXBOT_UI_PASSWORD"}), 503
    expect_user, expect_pass = expect
    import hmac
    user_ok = hmac.compare_digest(user.encode(), expect_user.encode())
    pass_ok = hmac.compare_digest(password.encode(), expect_pass.encode())
    if not (user_ok and pass_ok):
        return jsonify({"ok": False, "error": "账号或密码不对"}), 401
    _touch_ui_session()
    return jsonify({"ok": True})


@app.get("/api/auth/status")
def api_auth_status():
    # GET checks must never refresh ui_seen: polling is not user activity.
    response = jsonify({"ok": not _ui_auth_enabled() or _ui_logged_in()})
    response.headers["Cache-Control"] = "no-store"
    return response


@app.post("/api/auth/touch")
def api_auth_touch():
    if not _ui_logged_in():
        return jsonify({"error": "需要登录"}), 401
    _touch_ui_session()
    return jsonify({"ok": True})


@app.post("/api/auth/logout")
def api_auth_logout():
    session.clear()
    return jsonify({"ok": True})


@app.before_request
def require_ui_login():
    if not _ui_auth_enabled():
        return None
    path = request.path or "/"
    if path in _UI_PUBLIC or path.startswith("/static/"):
        return None
    if _ui_logged_in():
        # 接口凭据只放行收发，不换一整份后台登录。
        if _ui_activity_request() and not _api_token_request():
            _touch_ui_session()
        return None
    if path.startswith("/api/"):
        return jsonify({"error": "需要登录"}), 401
    return redirect("/login")

def _config_access():
    """Allow same-origin local UI or the configured admin token (Docker bridge requests
    arrive as 172.x and cannot pass the strict loopback check)."""
    if local_management_access():
        return True
    import hmac
    expected = os.environ.get("WXBOT_ADMIN_READ_TOKEN", "")
    supplied = request.headers.get("X-Wxbot-Admin-Token", "")
    return bool(expected and supplied) and hmac.compare_digest(expected.encode(), supplied.encode())

def local_management_access():
    """Explicit local-owner access; never trust loopback alone or proxy headers.

    The custom browser header requires same-origin access (no CORS grant). A
    strict Host check also prevents a rebound external hostname gaining access.
    Remote deployments keep the existing administrator token requirement.
    """
    # 本机/测试部署(WXBOT_LOCAL=1)免管理员 token。
    # TODO(login-page): 正式登录页上线后收回此免鉴权。
    if os.environ.get("WXBOT_LOCAL") == "1":
        return True
    if os.environ.get("WXBOT_LOCAL_ADMIN") != "1":
        return False
    # Docker published-port requests arrive from the bridge gateway (172.16/12).
    if request.remote_addr not in ("127.0.0.1", "::1") and not (request.remote_addr or "").startswith("172."):
        return False
    if request.host not in (f"127.0.0.1:{config.PORT}", f"localhost:{config.PORT}", f"[::1]:{config.PORT}"):
        return False
    if request.headers.get("X-Wxbot-Local-Admin") != "1":
        return False
    if any(k.lower() == "forwarded" or k.lower().startswith("x-forwarded-") for k in request.headers.keys()):
        return False
    if request.headers.get("Sec-Fetch-Site", "same-origin") not in ("same-origin", "none"):
        return False
    origin = request.headers.get("Origin")
    return not origin or origin == request.host_url.rstrip("/")


@app.get("/api/config/export")
def api_config_export():
    if not _config_access():
        return jsonify({"error": "配置导出仅允许本机后台操作"}), 403
    out = io.BytesIO()
    files = wxbot_config.collect_files()
    manifest = {"format": "wxbot-config-v1", "created_at": int(time.time()), "files": files,
                "excluded": ["keys.json", "llm_config.json", "decrypted/", "msg/", "mediacache/"]}
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("wxbot-manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        for rel in files: z.write(os.path.join(config.PROJECT_DIR, rel), rel)
    out.seek(0)
    return send_file(out, mimetype="application/zip", as_attachment=True, download_name="wxbot-config-backup.zip")

@app.post("/api/config/import")
def api_config_import():
    if not _config_access():
        return jsonify({"error": "配置导入仅允许本机后台操作"}), 403
    upload = request.files.get("file")
    if not upload or not upload.filename:
        return jsonify({"error": "请选择配置 zip 文件"}), 400
    fd, path = tempfile.mkstemp(suffix=".zip"); os.close(fd)
    try:
        upload.save(path); wxbot_config.import_archive(path)
    except SystemExit as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"error": "导入失败：" + type(exc).__name__}), 400
    finally:
        try: os.unlink(path)
        except OSError: pass
    return jsonify({"ok": True, "message": "配置已导入，请重启后台"})

@app.get("/api/admin/access")
def admin_access():
    return jsonify(local_admin=local_management_access())


@app.get("/battle")
def battle_page():
    return send_from_directory(os.path.join(config.PROJECT_DIR, "static"), "battle.html")


@app.get("/api/battle")
def api_battle_get():
    if not local_management_access():
        return jsonify(error="仅本机后台可访问"), 403
    from core import battle_mode, bot
    chats = [{"username": c, "name": bot.send_name_for(c)} for c in battle_mode.active_chats()]
    from core import llm
    grok_main = (llm.load_cfg().get("grok") or {}).get("model") or ""
    return jsonify(persona=battle_mode.get_persona(),
                   default_persona=battle_mode.DEFAULT_PERSONA,
                   is_custom=battle_mode.is_custom_persona(),
                   red_line=battle_mode.RED_LINE.strip(), chats=chats,
                   grok_model=battle_mode.get_grok_model(),
                   grok_reasoning_effort=battle_mode.get_grok_reasoning(),
                   grok_main_model=grok_main,
                   reasoning_efforts=list(llm.REASONING_EFFORTS))


@app.post("/api/battle/persona")
def api_battle_persona():
    if not local_management_access():
        return jsonify(error="仅本机后台可访问"), 403
    from core import battle_mode
    data = request.get_json(silent=True) or {}
    saved = battle_mode.set_persona(data.get("persona", ""))
    return jsonify(ok=True, persona=saved or battle_mode.DEFAULT_PERSONA, is_custom=bool(saved))


@app.post("/api/battle/model")
def api_battle_model():
    if not local_management_access():
        return jsonify(error="仅本机后台可访问"), 403
    from core import battle_mode
    data = request.get_json(silent=True) or {}
    try:
        saved = battle_mode.set_grok_route(data.get("grok_model", ""),
                                           data.get("grok_reasoning_effort", ""))
    except ValueError as e:
        return jsonify(error=str(e)), 400
    return jsonify(ok=True, **saved)


@app.post("/api/battle/off")
def api_battle_off():
    if not local_management_access():
        return jsonify(error="仅本机后台可访问"), 403
    from core import battle_mode
    chat = ((request.get_json(silent=True) or {}).get("chat") or "").strip()
    if not chat:
        return jsonify(error="缺少会话"), 400
    battle_mode.disable(chat)
    return jsonify(ok=True)


@app.before_request
def authorize_private_management():
    """Separate owner access to full profiles/KB; never inferred from absent tool context."""
    if request.path not in ("/api/profiles", "/api/kb", "/api/personalization") and not request.path.startswith(("/api/profiles/", "/api/kb/", "/api/personalization/")):
        return None
    import hashlib
    import hmac
    expected = os.environ.get("WXBOT_ADMIN_READ_TOKEN", "")
    supplied = request.headers.get("X-Wxbot-Admin-Token", "")
    local = local_management_access()
    allowed = local or (bool(expected and supplied) and hmac.compare_digest(expected.encode(), supplied.encode()))
    account = hashlib.sha256(config.account_key().encode()).hexdigest()[:12]
    app.logger.warning("private_management_access endpoint=%s method=%s account=%s allowed=%s auth=%s",
                       request.endpoint, request.method, account, allowed,
                       "local" if local else "token" if allowed else "denied")
    if not allowed:
        return jsonify({"error": "画像/知识库管理需要独立管理员授权"}), 403
    return None

_state = {"last_sync": 0, "last_sync_result": {}, "syncing": False}
_lock = threading.Lock()

_bot = {"thread": None, "running": False, "log": [], "state": {}}
_bot_lifecycle_lock = threading.RLock()


def _start_bot():
    """One worker per process. A user stop pauses it without losing its queue."""
    with _bot_lifecycle_lock:
        _bot['running'] = True
        if _bot['thread'] is None or not _bot['thread'].is_alive():
            _bot['thread'] = threading.Thread(target=_bot_loop, daemon=True)
            _bot['thread'].start()


def _msg_db_mtime():
    """消息库(含 -wal)最新修改时间，微信一写消息/撤回就会变。"""
    try:
        base = os.path.join(config.db_storage_dir(), "message", "message_0.db")
        m = os.path.getmtime(base) if os.path.exists(base) else 0.0
        wal = base + "-wal"
        if os.path.exists(wal):
            m = max(m, os.path.getmtime(wal))
        return m
    except Exception:  # noqa: BLE001
        return 0.0


# 焦点会话看护：持久地把"要盯防撤回的会话"钉在微信里打开(被切走就重开)，并快轮询该会话
# →get_messages 触发 _resolve_revokes 缓存清晰图。这样新图到达微信瞬间自动下清晰 _b.dat，
# 秒撤前就缓存到清晰版。仅在"保持会话打开"开关开启时工作。
_focus = {"chat": None, "name": None, "thread": None}


def _focus_loop():
    """Retired: reading a conversation must not navigate the WeChat window."""
    return


def _ensure_focus_loop():
    return


# 图片存档：后台把监听会话/焦点会话里收到的图解密成高清图永久存档,并(限速)读图内容。
# 清晰度依赖是否已下全图(配合"保持会话打开"/路线A注入);拿不到高清就先存现有版,以后升级。
_arch = {"thread": None, "seen": set()}


_arch_lastfetch = {}          # chat -> 上次为它做UI抓全图的时间(去抖)


def _archiver_loop():
    from core import imgarchive, imgdec, decrypt as _dec, messages as _msg, harvest
    import time as _t
    while True:
        try:
            rules = botmod.load_rules()
            fullres_on = False   # 开关:允许自动开会话抓全图
            chats = list(dict.fromkeys(_bexpand(rules.get("watch", []))
                                       + ([_focus["chat"]] if _focus.get("chat") else [])))
            _dec.run(force=False, only=["message"])
            need_fullres = []      # [(chat, display)] 有缩略图-only 新图、需UI补全图的会话
            now = _t.time()
            for chat in chats:
                if not chat or chat == "*":
                    continue
                try:
                    ms = _msg.get_messages(chat, limit=25)
                except Exception:  # noqa: BLE001
                    continue
                chat_needs = False
                for m in ms:
                    if m.get("type") != 3 or not m.get("local_id"):
                        continue
                    if (m.get("create_time") or 0) < now - 86400:   # 只处理近一天的图
                        continue
                    key = (chat, m["local_id"])
                    r = imgarchive.archive_image(chat, m["local_id"], meta=m)
                    if r.get("ok"):
                        if r.get("thumb"):
                            chat_needs = True         # 还只是缩略图→标记需补全图
                        else:
                            _arch["seen"].add(key)    # 只存字节(便宜,revoke-proof);
                            # 视觉读图(desc)不再每收图就调,改为按需(检索/点"读图内容"/机器人回复时)
                if chat_needs:
                    need_fullres.append((chat, imgdec._display_name(chat)))
            # 事件驱动补全图:每轮挑一个"有缩略图新图"的会话,自动开它让微信下全图(串行、去抖、
            # 让位发送)。这样很多群/私聊也能自动轮到,不用手点。开关关闭时只存现有清晰度。
            if fullres_on and need_fullres:
                cand = sorted(need_fullres, key=lambda c: _arch_lastfetch.get(c[0], 0))
                for chat, disp in cand[:1]:           # 每轮补一个会话(下一轮换下一个)
                    if _t.time() - _arch_lastfetch.get(chat, 0) < 45:
                        continue
                    _arch_lastfetch[chat] = _t.time()
                    try:
                        harvest.pull_latest_fullres(disp, log=lambda *_: None)
                        _t.sleep(0.5)
                        for m in _msg.get_messages(chat, limit=25):
                            if m.get("type") == 3 and m.get("local_id") \
                                    and (m.get("create_time") or 0) > now - 86400:
                                imgarchive.archive_image(chat, m["local_id"], meta=m)
                    except Exception:  # noqa: BLE001
                        pass
        except Exception:  # noqa: BLE001
            pass
        _t.sleep(20)


def _bexpand(watch):
    """展开 watch 里的 '*' 为所有群(复用 bot 的展开)。"""
    try:
        return botmod._expand_watch(watch)
    except Exception:  # noqa: BLE001
        return [w for w in watch if w != "*"]


def _ensure_archiver():
    if _arch["thread"] is None or not _arch["thread"].is_alive():
        t = threading.Thread(target=_archiver_loop, daemon=True)
        t.start()
        _arch["thread"] = t


def _bot_loop():
    import config as _cfg
    from core import reply_inbox
    reply_inbox.start(lambda: _bot['running'])
    from core import local_media
    local_media.start()
    from core import img_capture
    img_capture.start()             # 外部 inotify 收图秒抢(硬链到 capture 目录,供 imgdec 读取)
    cur_session = sessions.observe()
    _bot["state"] = botmod.load_state()
    botmod.load_pending()        # 恢复去抖待回队列:重启前正等待回复的消息不丢,启动后补回

    def log(msg):
        _bot["log"].append(msg)
        _bot["log"][:] = _bot["log"][-100:]
        print("[bot]", msg)

    while True:
        if not _bot['running']:
            time.sleep(0.2)
            continue
        try:
            # 切微信账号自动重载:登录账号变了→丢掉旧账号的内存 state,读新账号自己的
            # bot_state/pending。否则新账号会沿用旧账号的高位 last_seen,消息全被当"已读"不回。
            observed_session = sessions.observe()
            if observed_session != cur_session:
                log("检测到账号代次变化，重载监听状态")
                cur_session = observed_session
                _bot["state"] = botmod.load_state()
                botmod.load_pending()
            rules = botmod.load_rules()
            botmod.run_once(rules, _bot["state"], log=log)
        except Exception as e:  # noqa: BLE001
            log(f"error: {e}")
        # 事件驱动等待：盯着消息库 -wal 的 mtime，微信一写就立刻再解析(≈0.35s 内)，
        # 而不是死等 5 秒。poll_interval 仅作兜底最大间隔。
        try:
            cap = float(botmod.load_rules().get("poll_interval", 3))
        except Exception:  # noqa: BLE001
            cap = 3.0
        base_mtime = _msg_db_mtime()
        waited = 0.0
        while _bot["running"] and waited < cap:
            time.sleep(0.35)
            waited += 0.35
            if _msg_db_mtime() != base_mtime:   # 库有变动 → 立刻处理
                break


# ---------------- 同步（解密刷新） ----------------
def do_sync(force=False):
    with _lock:
        if _state["syncing"]:
            return _state["last_sync_result"]
        _state["syncing"] = True
    try:
        res = decrypt.run(force=force)
        _state["last_sync"] = time.time()
        _state["last_sync_result"] = res
        return res
    finally:
        _state["syncing"] = False


def poller():
    """事件驱动同步：盯着消息库(-wal)的 mtime，微信一写(任何会话的文字/图片/撤回)
    就【立刻】增量解密刷新解密库(≈0.3s 内),让网页/机器人/按需接口都能马上读到最新
    消息——而不是死等固定间隔。另设 8s 兜底最大间隔(catch 联系人/会话库等非消息库变动,
    并防 mtime 偶发漏检)。decrypt.run(force=False) 是增量的(解密库比源新就跳过),无变动
    时几乎零成本,故可 0.3s 高频探测。配合 Frida 秒抢图片字节 = 文字秒到 + 图片撤回不丢。"""
    last_mtime = -1.0
    last_full = 0.0
    while True:
        sessions.observe()
        try:
            if os.path.exists(config.keys_json()):
                now = time.time()
                m = _msg_db_mtime()
                if m != last_mtime or (now - last_full) >= 8:
                    do_sync(force=False)
                    last_mtime = m
                    last_full = now
        except Exception as e:  # noqa: BLE001
            print("poller error:", e)
        time.sleep(0.3)


# ---------------- API ----------------
@app.get("/api/me")
def api_me():
    """当前登录的微信是谁(控制台账号列表用):wxid、昵称、头像。未登录时 wxid 为空。"""
    me = config.wxid() or ""
    info = {}
    if me:
        try:
            info = contacts.all_names().get(me) or {}
        except Exception:  # noqa: BLE001 库还没解密好
            info = {}
    return jsonify({"wxid": me, "name": info.get("name") or "", "head_url": info.get("head_url") or "",
                    "container": os.environ.get("WXBOT_SELF_CONTAINER", "")})


@app.get("/api/status")
def api_status():
    keys_ready = False
    core_keys = []
    if os.path.exists(config.keys_json()):
        try:
            with open(config.keys_json()) as f:
                keys = json.load(f)
            core_keys = [k for k, v in config.CORE_DBS.items() if v in keys]
            # 只要求【磁盘上确实存在的】核心库都有密钥——media_0.db 等在没收到语音/视频前
            # 根本不存在,不该因此报"缺密钥"。db_storage 拿不到时退回宽松判断(有message密钥即可)。
            dbs = config.db_storage_dir()
            if dbs:
                required = {v for v in config.CORE_DBS.values()
                            if os.path.exists(os.path.join(dbs, v))}
            else:
                required = set()
            if required:
                keys_ready = required.issubset(set(keys.keys()))
            else:
                keys_ready = config.CORE_DBS.get("message", "message/message_0.db") in keys \
                    or "message/message_0.db" in keys
        except Exception:  # noqa: BLE001
            pass
    decrypted_ready = os.path.exists(config.decrypted_path("message"))
    from core import imgdec
    return jsonify({
        "img_ready": imgdec.images_available() or bool(imgdec.img_key()),
        "container_running": docker_wx.container_running(),
        "wechat_running": docker_wx.wechat_running(),
        "logged_in": docker_wx.logged_in(),
        "logged_in_wxid": docker_wx.container_wxid(),
        "novnc_url": _novnc_url(),
        "keys_ready": keys_ready,
        "core_keys": core_keys,
        "decrypted_ready": decrypted_ready,
        "last_sync": _state["last_sync"],
        "syncing": _state["syncing"],
    })

@app.get('/accounts')
def accounts_page():
    return send_from_directory(os.path.join(config.PROJECT_DIR, 'static'), 'accounts.html')

def _accounts_auth():
    expected = os.environ.get('WXBOT_ADMIN_READ_TOKEN', '')
    supplied = request.headers.get('X-Wxbot-Admin-Token', '')
    import hmac
    return bool(expected and hmac.compare_digest(expected.encode(), supplied.encode())) or local_management_access()

from core.moments_api import create_blueprint as create_moments_blueprint
app.register_blueprint(create_moments_blueprint(_accounts_auth))

from core.desktop_management import bp as desktop_bp
app.register_blueprint(desktop_bp)

@app.get('/moments')
def moments_page():
    return send_from_directory(os.path.join(config.PROJECT_DIR, 'static'), 'moments.html')

@app.before_request
def _protect_account_manager():
    if request.path.startswith('/api/accounts') and not _accounts_auth():
        return jsonify(error='多账号管理需要管理员授权'), 403

@app.get('/api/accounts')
def api_accounts():
    from core import multi_account
    return jsonify(accounts=multi_account.list_accounts())

@app.post('/api/accounts')
def api_accounts_create():
    from core import multi_account
    body=request.get_json(silent=True) or {}
    if not isinstance(body.get('label'), str) or not body['label'].strip(): return jsonify(error='label 不能为空'),400
    try: return jsonify(ok=True, account=multi_account.create(body['label'], body.get('id')))
    except (ValueError, KeyError) as exc: return jsonify(error=str(exc)),400

@app.post('/api/accounts/<account_id>/<operation>')
def api_accounts_action(account_id, operation):
    from core import multi_account
    try: return jsonify(multi_account.action(account_id, operation))
    except (ValueError, KeyError) as exc: return jsonify(error=str(exc)),400

@app.post('/api/accounts/batch')
def api_accounts_batch():
    from core import multi_account
    action=request.get_json(silent=True).get('action') if request.get_json(silent=True) else ''
    if action not in ('start','stop','restart'): return jsonify(error='不支持的批量操作'),400
    return jsonify(results=[multi_account.action(a['id'], action) for a in multi_account.list_accounts()])


def _novnc_url():
    """扫码桌面跟当前打开的管理页走，不写死 6080。

    第二个微信的管理页在 5101，桌面在宿主机 6083。本机没有 6080
    监听时，浏览器会落到别处，看到的是另一个微信的登录码。
    """
    explicit = os.environ.get("WXBOT_NOVNC_URL", "").strip()
    if explicit:
        return explicit
    web_to_vnc = {"5100": "6082", "5101": "6083"}
    web_port = ""
    host = "127.0.0.1"
    if request and request.host:
        raw_host = request.host
        if ":" in raw_host:
            host, web_port = raw_host.rsplit(":", 1)
            host = host.strip("[]")
        else:
            host = raw_host.strip("[]") or host
    port = os.environ.get("WXBOT_NOVNC_PORT", "").strip() or web_to_vnc.get(web_port, "6082")
    return f"http://{host}:{port}/vnc.html?autoconnect=true&resize=scale"


@app.post("/api/login")
def api_login():
    """返回 noVNC 地址，让用户在浏览器里扫码登录容器里的微信。"""
    running = docker_wx.container_running()
    return jsonify({
        "ok": running,
        "novnc_url": _novnc_url(),
        "logged_in": docker_wx.logged_in(),
        "msg": ("打开 noVNC 用小号扫码登录" if running else "容器未运行，请先启动容器"),
    })


@app.post("/api/keys/refresh")
def api_keys_refresh():
    """重新从容器内存提取密钥并解密（微信重启后 key 会变）。在后台跑,进度看 /api/keys/progress。"""
    import threading
    from core import db_keys
    if db_keys.progress()["running"]:
        return jsonify({"ok": True, "started": False, "progress": db_keys.progress()})

    def run():
        ok, log = docker_wx.refresh_keys()
        if ok:
            do_sync(force=True)
        db_keys._set_progress(done_log=log)

    threading.Thread(target=run, name="keys-refresh", daemon=True).start()
    return jsonify({"ok": True, "started": True, "progress": db_keys.progress()})


@app.get("/api/keys/progress")
def api_keys_progress():
    from core import db_keys
    return jsonify(db_keys.progress())


@app.post("/api/keys/capture_img")
def api_capture_img_key():
    """注入微信抓账号级图片AES密钥(切号后用)。抓取期间暂停机器人+驱动UI触发图片解密。"""
    from core import imgdec
    if imgdec.img_key() and not (request.get_json(force=True, silent=True) or {}).get("force"):
        return jsonify({"ok": True, "key": "已有(加 force 可重抓)"})
    # capture_img_key already holds the shared UI_LOCK. Do not change the
    # user's run/stop choice or start a second polling thread for UI maintenance.
    try:
        ok, res = docker_wx.capture_img_key(log=lambda m: _bot["log"].append(m))
    except Exception as e:  # noqa: BLE001
        ok, res = False, str(e)
    return jsonify({"ok": ok, "key": (res[:10] + "…") if ok else res})


@app.get("/api/bot")
def api_bot_status():
    try:
        rules = botmod.load_rules()
    except Exception as e:  # noqa: BLE001
        rules = {"error": str(e)}
    from core import sender, reply_inbox
    return jsonify({"running": _bot["running"], "rules": rules,
                    "message_reader": reply_inbox.status(),
                    "sending_available": bool(sender._adapter.available),
                    "sending_scope": getattr(sender._adapter, "scope", "private_text" if isinstance(sender._adapter, sender.NativeContactAdapter) else "unknown"),
                    "log": _bot["log"][-30:]})


@app.get("/api/categories")
def api_categories():
    """消息分类字典(slug->中文)。供按类型配置规则/前端筛选用。"""
    from core import msgclass
    return jsonify({"categories": msgclass.CATEGORIES})


@app.post("/api/bot/start")
def api_bot_start():
    _start_bot()
    return jsonify({"ok": True, "running": True})


@app.post("/api/bot/stop")
def api_bot_stop():
    with _bot_lifecycle_lock:
        _bot["running"] = False
    return jsonify({"ok": True, "running": False})


@app.post("/api/bot/reset_context")
def api_bot_reset_context():
    body = request.get_json(force=True, silent=True) or {}
    chat = (body.get("chat") or "").strip()
    if not chat:
        return jsonify({"ok": False, "error": "missing_chat"}), 400
    try:
        info = botmod.reset_chat_context(chat)
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    return jsonify({"ok": True, "chat": chat, "after_id": info.get("after_id"), "at": info.get("at")})


# ---------------- 蒸馏 / 人设 / LLM ----------------
from core import distill, llm  # noqa: E402


@app.get("/api/llm")
def api_llm_status():
    cfg = llm.load_cfg()

    def one(p):
        base, key, model = llm.creds(cfg, p)
        return {"base_url": base, "model": model, "has_key": bool(key)}
    return jsonify({"configured": llm.available(),
                    "scope": llm.config_scope(),
                    "provider": cfg.get("provider", "claude"),
                    "vision_provider": cfg.get("vision_provider", ""),
                    "tools_provider": cfg.get("tools_provider", ""),
                    "tools_model": cfg.get("tools_model", ""),
                    "tool_route": llm.route_info(cfg, "tools"),
                    "image": llm.image_info(cfg),
                    "private_management_auth": True,
                    "contact_personalization": True,
                    "route_diagnostics": llm.route_diagnostics(),
                    "grok_reasoning_effort": llm.reasoning_effort("grok", cfg) or "low",
                    "gpt_reasoning_effort": llm.reasoning_effort("gpt", cfg) or "low",
                    "reasoning_efforts": list(llm.REASONING_EFFORTS),
                    "claude": one("claude"), "gpt": one("gpt"), "grok": one("grok")})


@app.post("/api/llm/test")
def api_llm_test():
    """分别实测 Claude / GPT / Grok 三套中转 + 视觉是否可用。"""
    cfg = llm.load_cfg()
    out = {}
    for p in llm.PROVIDERS:
        base, key, model = llm.creds(cfg, p)
        if not key:
            out[p] = "未配置"
            continue
        try:
            c = dict(cfg)
            c["provider"] = p
            c["probe"] = True
            c["single_attempt"] = True
            c["max_tokens"] = 32
            if p == "grok":
                c["grok_reasoning_effort"] = "low"
            r = llm.chat("只回OK两个字", [{"role": "user", "content": "OK"}], c)
            out[p] = f"✅ 通 ({model})" if r else "⚠️ 空响应"
        except Exception as e:  # noqa: BLE001
            out[p] = "❌ " + str(e)[:80]
    # 视觉(按 vision_provider 或主 provider)；短超时，避免拖死整页「测试中」
    try:
        import io as _io
        vp = cfg.get("vision_provider") or cfg.get("provider", "claude")
        png = _io.BytesIO()
        try:
            from PIL import Image
            Image.new("RGB", (32, 32), (200, 100, 50)).save(png, "PNG")
            data = png.getvalue()
        except Exception:  # noqa: BLE001
            data = None
        if data:
            c = dict(cfg)
            c["probe"] = True
            if vp == "grok":
                c["grok_reasoning_effort"] = "low"
            d = llm.describe_image(data, media_type="image/png", prompt="一句话这是什么颜色", cfg=c)
            out["vision"] = (f"✅ 通 ({vp})" if d else "❌ 无响应或超时")
        else:
            out["vision"] = "跳过(无PIL)"
    except Exception as e:  # noqa: BLE001
        out["vision"] = "❌ " + str(e)[:80]
    return jsonify(out)


@app.get("/api/llm/export")
def api_llm_export():
    """整份模型配置,给控制台复制到另一个微信。含密钥,只在控制台登录后由服务端读取。"""
    return jsonify(llm.load_cfg())


@app.post("/api/llm/import")
def api_llm_import():
    body = request.get_json(force=True, silent=True) or {}
    if not isinstance(body, dict) or not body.get("provider"):
        return jsonify({"ok": False, "error": "不是一份模型配置"}), 400
    llm.save_cfg(body)
    return jsonify({"ok": True, "configured": llm.available()})


@app.post("/api/llm/config")
def api_llm_config():
    body = request.get_json(force=True, silent=True) or {}
    try:
        llm.apply_config(llm.load_cfg(), body)
    except llm.ConfigError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"ok": True, "configured": llm.available(), "scope": "account"})


@app.get("/api/personas")
def api_personas():
    return jsonify(distill.list_personas())


@app.get("/api/personas/<slug>")
def api_persona_detail(slug):
    p = distill.load_persona(slug)
    if not p:
        return jsonify({"error": "不存在"}), 404
    return jsonify(p)


@app.post("/api/personas/import")
def api_persona_import():
    b = request.get_json(force=True, silent=True) or {}
    name = (b.get("name") or "").strip()
    persona = (b.get("persona") or "").strip()
    if not name or not persona:
        return jsonify({"ok": False, "error": "缺少 名字/人设内容"}), 400
    samples = b.get("samples") or []
    if isinstance(samples, str):
        samples = [s for s in samples.splitlines() if s.strip()]
    d = distill.import_persona(name, persona, samples, b.get("slug"))
    return jsonify({"ok": True, "slug": d["slug"]})


@app.post("/api/personas/<slug>/update")
def api_persona_update(slug):
    """直接编辑人设：名字 / 正文 / 样例。slug 不变。"""
    b = request.get_json(force=True, silent=True) or {}
    if b.get("name") is not None and not (b.get("name") or "").strip():
        return jsonify({"ok": False, "error": "名字不能为空"}), 400
    if b.get("persona") is not None and not (b.get("persona") or "").strip():
        return jsonify({"ok": False, "error": "人设内容不能为空"}), 400
    p = distill.update_persona(slug, name=b.get("name"), persona=b.get("persona"),
                               samples=b.get("samples"))
    if not p:
        return jsonify({"ok": False, "error": "人设不存在"}), 404
    return jsonify({"ok": True, "slug": p["slug"], "name": p["name"], "persona": p.get("persona")})


@app.post("/api/personas/delete")
def api_persona_delete():
    slug = (request.get_json(force=True, silent=True) or {}).get("slug", "")
    result = distill.delete_persona(slug)
    return jsonify(result if isinstance(result, dict) else {"ok": bool(result)})


@app.post("/api/personas/<slug>/correct")
def api_persona_correct(slug):
    """纠正精修：把用户反馈并入人设并重渲染(不必重跑蒸馏)。"""
    fb = (request.get_json(force=True, silent=True) or {}).get("feedback", "").strip()
    if not fb:
        return jsonify({"ok": False, "error": "缺少 feedback"}), 400
    p = distill.correct(slug, fb)
    if not p:
        return jsonify({"ok": False, "error": "人设不存在"}), 404
    return jsonify({"ok": True, "persona": p.get("persona")})


def _rules_locked(fn):
    """规则文件的读-改-写接口串行执行(两个保存同时到达时曾把 bot_rules.json 写坏)。"""
    from functools import wraps

    @wraps(fn)
    def run(*a, **kw):
        with botmod.RULES_LOCK:
            return fn(*a, **kw)
    return run


@app.post("/api/bot/learn_profiles")
@_rules_locked
def api_learn_profiles_set():
    body = request.get_json(force=True, silent=True) or {}
    rules = botmod.load_rules()
    rules["learn_profiles"] = bool(body.get("enabled"))
    botmod.save_rules(rules)
    return jsonify({"ok": True, "enabled": rules["learn_profiles"]})


@app.post("/api/bot/watch")
@_rules_locked
def api_bot_watch():
    """设置机器人监听的会话列表(群+私聊)，以及是否回复自己发的消息。"""
    body = request.get_json(force=True, silent=True) or {}
    watch = body.get("watch", [])
    rules = botmod.load_rules()
    rules["watch"] = list(dict.fromkeys(watch))
    if "include_self" in body:
        rules["include_self"] = bool(body["include_self"])
    botmod.save_rules(rules)
    return jsonify({"ok": True, "watch": rules["watch"],
                    "include_self": bool(rules.get("include_self"))})

@app.post("/api/bot/admins")
@_rules_locked
def api_bot_admins():
    """设置管理员名单(可在会话里发 /命令 触发系统功能)。只接受当前账号的真人联系人。"""
    admins = (request.get_json(force=True, silent=True) or {}).get("admins", [])
    try:
        from core import contacts
        known = {c["username"] for c in contacts.list_contacts()}
    except Exception:  # noqa: BLE001
        known = None
    clean = [a for a in dict.fromkeys(admins)
             if isinstance(a, str) and not a.endswith("@chatroom") and (known is None or a in known)]
    rules = botmod.load_rules()
    rules["admins"] = clean
    botmod.save_rules(rules)
    return jsonify({"ok": True, "admins": clean})


@app.get("/api/bot/proactive")
def api_bot_proactive_get():
    rules = botmod.load_rules()
    return jsonify(rules.get('proactive') or {})

@app.post("/api/bot/proactive")
@_rules_locked
def api_bot_proactive_set():
    body = request.get_json(force=True, silent=True) or {}
    rules = botmod.load_rules()
    old = rules.get('proactive') or {}
    out = {**old}
    for k in ('enabled','private_share_enabled','group_enabled'):
        if k in body: out[k] = bool(body[k])
    for k in ('after','gap','max','group_after','quiet_start','quiet_end'):
        if k in body: out[k] = max(0, int(body[k]))
    rules['proactive'] = out
    botmod.save_rules(rules)
    return jsonify({'ok': True, 'proactive': out})


@app.post("/api/focus")
def api_focus():
    body = request.get_json(force=True, silent=True) or {}
    _focus['chat'] = body.get('chat')
    _focus['name'] = body.get('name')
    return jsonify(ok=True, focus=_focus['chat'], ui_navigation=False)


@app.get("/api/bot/fullres")
def api_fullres_get():
    return jsonify(enabled=False, mode='local_hook', ui_navigation=False)


@app.post("/api/bot/fullres")
def api_fullres_set():
    return jsonify(ok=True, enabled=False, mode='local_hook', ui_navigation=False,
                   message='媒体已改为本地读取与进程捕获')


@app.get("/api/bot/follow")
def api_bot_follow_get():
    """读取群消息跟发(接龙/+1)配置。"""
    try:
        rules = botmod.load_rules()
    except Exception as e:  # noqa: BLE001
        return jsonify({"groups": [], "threshold": 3, "error": str(e)})
    return jsonify({"groups": rules.get("follow_watch", []),
                    "threshold": rules.get("follow_threshold", 3)})


@app.post("/api/bot/follow")
@_rules_locked
def api_bot_follow():
    """设置开启跟发的群 + 触发阈值(连续相同几次触发)。"""
    body = request.get_json(force=True, silent=True) or {}
    groups = [g for g in body.get("groups", []) if g.endswith("@chatroom")]
    rules = botmod.load_rules()
    rules["follow_watch"] = list(dict.fromkeys(groups))
    if "threshold" in body:
        try:
            rules["follow_threshold"] = max(2, int(body["threshold"]))
        except (TypeError, ValueError):
            pass
    botmod.save_rules(rules)
    return jsonify({"ok": True, "groups": rules["follow_watch"],
                    "threshold": rules.get("follow_threshold", 3)})


@app.get("/api/bot/recall_guard")
def api_recall_guard_get():
    from core import recall_guard
    rg = botmod.load_rules().get("recall_guard") or {}
    return jsonify({"ok": True, "open_chat": bool(rg.get("open_chat")), "stats": recall_guard.stats()})


@app.post("/api/bot/recall_guard")
@_rules_locked
def api_recall_guard_set():
    """{open_chat: bool}:是否为了取图而打开会话(会动微信窗口,默认关)。快照这一步始终在做。"""
    body = request.get_json(force=True, silent=True) or {}
    rules = botmod.load_rules()
    rg = dict(rules.get("recall_guard") or {})
    if "open_chat" in body:
        rg["open_chat"] = bool(body["open_chat"])
    rules["recall_guard"] = rg
    botmod.save_rules(rules)
    return jsonify({"ok": True, "open_chat": bool(rg.get("open_chat"))})


@app.get("/api/bot/recall_notify")
def api_recall_notify_get():
    from core import recall_notify
    return jsonify({"ok": True, "enabled": recall_notify.enabled(botmod.load_rules()), "stats": recall_notify.stats()})


@app.post("/api/bot/recall_notify")
@_rules_locked
def api_recall_notify_set():
    """{enabled: bool}:别人撤回消息时,自动把「谁在哪撤回了什么」发到自己的文件传输助手。默认关。"""
    body = request.get_json(force=True, silent=True) or {}
    rules = botmod.load_rules()
    rn = dict(rules.get("recall_notify") or {})
    if "enabled" in body:
        rn["enabled"] = bool(body["enabled"])
    rules["recall_notify"] = rn
    botmod.save_rules(rules)
    return jsonify({"ok": True, "enabled": bool(rn.get("enabled"))})


def _default_push():
    return {"enabled": False, "sources": [], "include_self": False, "targets": []}


@app.get("/api/bot/push")
def api_bot_push_get():
    """读取监听推送配置(把监听会话的任何消息推给微信好友/webhook)。"""
    try:
        rules = botmod.load_rules()
    except Exception as e:  # noqa: BLE001
        return jsonify({**_default_push(), "error": str(e)})
    p = rules.get("push") or {}
    return jsonify({**_default_push(), **p})


@app.post("/api/bot/push")
@_rules_locked
def api_bot_push_set():
    """设置监听推送：enabled/sources(缺省=监听列表)/include_self/targets。
    targets: [{"type":"wechat","to":"好友名"},{"type":"webhook","url":"https://..."}]"""
    body = request.get_json(force=True, silent=True) or {}
    rules = botmod.load_rules()
    p = rules.get("push") or {}
    if "enabled" in body:
        p["enabled"] = bool(body["enabled"])
    if "include_self" in body:
        p["include_self"] = bool(body["include_self"])
    if "sources" in body:
        p["sources"] = list(dict.fromkeys(body.get("sources") or []))
    if "targets" in body:
        clean = []
        for t in body.get("targets") or []:
            if not isinstance(t, dict):
                continue
            typ = t.get("type")
            if typ == "wechat" and (t.get("to") or "").strip():
                to = t["to"].strip()
                clean.append({"type": "wechat", "to": to,
                              "username": t.get("username")
                              or botmod._username_for_name(to),
                              "enabled": t.get("enabled", True)})
            elif typ == "webhook":
                return jsonify({"ok": False, "error": "推送不再支持明文 webhook,请到「Webhook 订阅」添加(消息内容加密)"}), 400
        p["targets"] = clean
    rules["push"] = {**_default_push(), **p}
    botmod.save_rules(rules)
    return jsonify({"ok": True, "push": rules["push"]})


@app.post("/api/bot/push/test")
@sessions.task
def api_bot_push_test():
    """用当前(或请求体传入的)推送目标发一条测试消息,验证配置连通。"""
    body = request.get_json(force=True, silent=True) or {}
    rules = botmod.load_rules()
    p = dict(rules.get("push") or {})
    if body.get("targets"):
        p["targets"] = body["targets"]
    logs = []
    fake = {"type": 1, "category": "text", "category_name": "文字",
            "content": body.get("text") or "【wxbot 推送测试】这是一条测试消息",
            "sender": "", "is_self": False, "local_id": 0}
    botmod._do_push(fake, body.get("chat") or "filehelper", p, logs.append)
    return jsonify({"ok": True, "log": logs})


# ---------------- Webhook 订阅(加密推送收到的消息) ----------------
def _wh_err(e, code=400):
    return jsonify({"ok": False, "error": str(e) if not isinstance(e, KeyError) else "没有这个订阅"}), code


@app.get("/api/webhooks")
def api_webhooks_list():
    from core import webhook
    return jsonify({"ok": True, "hooks": webhook.list_hooks()})


@app.post("/api/webhooks")
def api_webhooks_create():
    from core import webhook
    try:
        h = webhook.create(request.get_json(force=True, silent=True) or {})
    except ValueError as e:
        return _wh_err(e)
    return jsonify({"ok": True, "hook": webhook.public(h), "secret": h["secret"]})


@app.patch("/api/webhooks/<hook_id>")
def api_webhooks_update(hook_id):
    from core import webhook
    try:
        h = webhook.update(hook_id, request.get_json(force=True, silent=True) or {})
    except KeyError as e:
        return _wh_err(e, 404)
    except ValueError as e:
        return _wh_err(e)
    return jsonify({"ok": True, "hook": webhook.public(h)})


@app.delete("/api/webhooks/<hook_id>")
def api_webhooks_delete(hook_id):
    from core import webhook
    try:
        webhook.delete(hook_id)
    except KeyError as e:
        return _wh_err(e, 404)
    return jsonify({"ok": True})


@app.get("/api/webhooks/<hook_id>/secret")
def api_webhooks_secret(hook_id):
    from core import webhook
    h = webhook.get(hook_id)
    if not h:
        return _wh_err(KeyError(hook_id), 404)
    app.logger.warning("webhook secret viewed: %s", hook_id)
    r = jsonify({"ok": True, "secret": h["secret"]})
    r.headers["Cache-Control"] = "no-store"
    return r


@app.post("/api/webhooks/<hook_id>/rotate")
def api_webhooks_rotate(hook_id):
    from core import webhook
    try:
        h = webhook.rotate(hook_id)
    except KeyError as e:
        return _wh_err(e, 404)
    return jsonify({"ok": True, "secret": h["secret"]})


@app.post("/api/webhooks/<hook_id>/test")
def api_webhooks_test(hook_id):
    from core import webhook
    try:
        entry = webhook.send_test(hook_id, {"wxid": config.wxid() or ""})
    except KeyError as e:
        return _wh_err(e, 404)
    return jsonify({"ok": entry["ok"], "delivery": entry,
                    "error": "" if entry["ok"] else (entry.get("error") or f"HTTP {entry.get('status')}")})


@app.get("/api/webhooks/<hook_id>/deliveries")
def api_webhooks_deliveries(hook_id):
    from core import webhook
    return jsonify({"ok": True, "deliveries": webhook.deliveries(hook_id)})


# ---------------- 防风控 / 拟人化节奏(bot_rules.json 的 humanize 段) ----------------
# 每项:(最小, 最大, 说明)。没列在这里的 humanize 参数代码里没用到,不开放。
HUMANIZE_FIELDS = {
    "pace_other_min": (0, 600, "换人发送最短间隔(秒)"), "pace_other_max": (0, 600, "换人发送最长间隔(秒)"),
    "pace_same_min": (0, 120, "同一人连发最短间隔(秒)"), "pace_same_max": (0, 120, "同一人连发最长间隔(秒)"),
    "text_settle": (0, 30, "等对方说完再回(文字,秒)"), "media_settle": (0, 120, "纯图/语音等补文字(秒)"),
    "per_char": (0, 2, "每字打字秒数"), "base": (0, 60, "打字基础秒数"), "min": (0, 60, "打字最短秒数"),
    "cap": (0, 120, "打字最长秒数"), "jitter": (0, 1, "打字时间随机浮动比例"),
    "night_start": (0, 23, "深夜开始(点)"), "night_end": (0, 23, "深夜结束(点)"), "night_factor": (0.5, 5, "深夜打字变慢倍数"),
    "settle_min": (0.5, 3, "等对方说完的时间最小倍数"), "settle_max": (0.5, 3, "等对方说完的时间最大倍数"),
    "battle_gap_min": (0, 120, "战斗回击最短间隔(秒)"), "battle_gap_max": (0, 120, "战斗回击最长间隔(秒)"),
    "battle_hourly_cap": (0, 1000, "战斗每小时回击软上限(0=不限)"),
}
_HUMANIZE_PAIRS = (("pace_other_min", "pace_other_max"), ("pace_same_min", "pace_same_max"), ("min", "cap"),
                   ("settle_min", "settle_max"), ("battle_gap_min", "battle_gap_max"))


def _humanize_values(rules):
    from core import humanize
    over = rules.get("humanize") or {}
    return {k: over.get(k, humanize.DEFAULTS[k]) for k in HUMANIZE_FIELDS}


@app.get("/api/bot/humanize")
def api_humanize_get():
    from core import humanize
    rules = botmod.load_rules()
    return jsonify({"ok": True, "enabled": bool((rules.get("humanize") or {}).get("enabled", humanize.ENABLED_DEFAULT)),
                    "values": _humanize_values(rules),
                    "defaults": {k: humanize.DEFAULTS[k] for k in HUMANIZE_FIELDS}})


@app.post("/api/bot/humanize")
@_rules_locked
def api_humanize_set():
    """{values:{…}} 改;{reset:true} 恢复默认。只存和默认不同的项,机器人下一轮就生效。"""
    from core import humanize
    body = request.get_json(force=True, silent=True) or {}
    rules = botmod.load_rules()
    cur = _humanize_values(rules)
    if body.get("reset"):
        cur = {k: humanize.DEFAULTS[k] for k in HUMANIZE_FIELDS}
    for k, v in (body.get("values") or {}).items():
        if k not in HUMANIZE_FIELDS:
            continue
        lo, hi, label = HUMANIZE_FIELDS[k]
        try:
            v = float(v)
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": f"{label}要填数字"}), 400
        if not lo <= v <= hi:
            return jsonify({"ok": False, "error": f"{label}要在 {lo}~{hi} 之间"}), 400
        cur[k] = int(v) if k in ("night_start", "night_end", "battle_hourly_cap") else v
    for a, b in _HUMANIZE_PAIRS:
        if cur[a] > cur[b] and cur[b] > 0:
            return jsonify({"ok": False, "error": f"{HUMANIZE_FIELDS[a][2]}不能大于{HUMANIZE_FIELDS[b][2]}"}), 400
    hz = {k: v for k, v in cur.items() if v != humanize.DEFAULTS[k]}
    # 总开关:默认关=不限速;显式打开才存 enabled=true
    enabled = (rules.get("humanize") or {}).get("enabled", humanize.ENABLED_DEFAULT) if body.get("reset") else body.get("enabled")
    if enabled is None:
        enabled = (rules.get("humanize") or {}).get("enabled", humanize.ENABLED_DEFAULT)
    if enabled:
        hz["enabled"] = True
    rules["humanize"] = hz
    botmod.save_rules(rules)
    humanize.configure(rules)          # 发送节奏立刻生效(机器人每轮也会重新读)
    return jsonify({"ok": True, "enabled": bool(enabled), "values": _humanize_values(rules)})


# ---------------- AI 语音通话(实验) ----------------
@app.get("/api/voicecall/status")
def api_voicecall_status():
    from core import voice_call
    st = voice_call.status()
    st.pop("last", None) if st.get("busy") else None
    return jsonify({"ok": True, **st})


@app.post("/api/voicecall/start")
def api_voicecall_start():
    from core import voice_call
    d = request.get_json(force=True, silent=True) or {}
    chat = str(d.get("chat") or "").strip()
    if not chat:
        return jsonify({"ok": False, "error": "选一个联系人"}), 400
    try:
        cid = voice_call.place_call(chat, display=str(d.get("name") or ""), purpose=str(d.get("purpose") or "")[:200],
                                    source="console")
    except voice_call.CallError as e:
        return jsonify({"ok": False, "error": str(e)}), 409
    return jsonify({"ok": True, "id": cid})


@app.post("/api/voicecall/hangup")
def api_voicecall_hangup():
    from core import voice_call
    return jsonify({"ok": voice_call.hangup()})


@app.get("/api/voicecall/settings")
def api_voicecall_settings_get():
    from core import voice_call
    s = voice_call.load_settings()
    s.pop("vocabulary_id", None)
    return jsonify({"ok": True, **s})


@app.post("/api/voicecall/settings")
def api_voicecall_settings_set():
    from core import voice_call
    d = request.get_json(force=True, silent=True) or {}
    d = {k: v for k, v in d.items() if k in ("enabled", "allow", "auto_answer", "self_request", "max_minutes",
                                             "fallback_text", "precall_text", "answer_delay", "answer_quiet")}
    try:
        s = voice_call.save_settings(d)
    except (TypeError, ValueError) as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    s.pop("vocabulary_id", None)
    return jsonify({"ok": True, **s})


@app.get("/api/voicecall/history")
def api_voicecall_history():
    from core import voice_call
    return jsonify({"ok": True, "calls": voice_call.history()})


@app.get("/api/voicecall/history/<call_id>")
def api_voicecall_events(call_id):
    from core import voice_call
    ev = voice_call.call_events(call_id)
    if ev is None:
        return jsonify({"ok": False, "error": "没有这通电话"}), 404
    keep = ("persona", "prepared", "chat_open", "chat_open_failed", "precall_text", "dialed", "connected",
            "connected_by_voice", "not_connected", "speak_opener", "turn", "rethink", "barge_in", "echo_ignored",
            "fragment_ignored", "remote_hangup", "hangup_click", "call_end", "incoming", "answer_click",
            "vocabulary", "vocabulary_error", "asr_error", "dial_retry", "dial_failed", "answer_delay",
            "caller_gave_up", "call_window")
    return jsonify({"ok": True, "events": [e for e in ev if e.get("kind") in keep]})


@app.get("/api/voicecall/history/<call_id>/audio")
def api_voicecall_audio(call_id):
    from core import voice_call
    rec = next((x for x in voice_call.history() if x.get("id") == call_id), None)
    p = os.path.join(rec["dir"], "remote.wav") if rec else ""
    if not p or not os.path.isfile(p):
        return jsonify({"ok": False, "error": "没有录音"}), 404
    return send_file(p, mimetype="audio/wav")


@app.post("/api/bot/persona")
def api_bot_persona():
    # Explicit migration is the sole new global role write path. The old UI must
    # not claim success while silently changing an inactive legacy rule.
    return jsonify({"ok": False, "error": "请在联系人画像与专属人设页面核对迁移并设置全局人设"}), 409


# ---------------- 知识库(RAG) ----------------
@app.get("/api/faq")
def api_faq_get():
    from core import faq
    d = faq.load()
    names = {}
    try:
        from core import bot as botmod
        for u in d.get("enabled_chats") or []:
            names[u] = botmod.send_name_for(u) or u
    except Exception:  # noqa: BLE001
        pass
    return jsonify({"ok": True, "chat_names": names, **d})


@app.post("/api/faq")
def api_faq_set():
    from core import faq
    body = request.get_json(force=True, silent=True) or {}
    try:
        d = faq.save(body)
    except (TypeError, ValueError) as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    return jsonify({"ok": True, **d})


@app.post("/api/faq/image")
def api_faq_image_upload():
    from core import faq
    data = request.get_data() or b""
    f = request.files.get("file") if request.files else None
    if f is not None:
        data = f.read()
    if not data:
        return jsonify({"ok": False, "error": "没有收到图片"}), 400
    try:
        name = faq.save_image(data)
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    return jsonify({"ok": True, "image": name})


@app.get("/api/faq/image/<name>")
def api_faq_image_get(name):
    from core import faq
    p = faq.image_path(name)
    if not p:
        return jsonify({"ok": False, "error": "没有这张图"}), 404
    return send_file(p)


@app.post("/api/faq/test")
def api_faq_test():
    from core import faq
    body = request.get_json(force=True, silent=True) or {}
    return jsonify({"ok": True, "hit": faq.preview(str(body.get("text") or ""))})


@app.get("/api/kb")
def api_kb_list():
    from core import knowledge
    return jsonify(knowledge.list_docs())


@app.get("/api/kb/export")
def api_kb_export():
    """全部知识库块,给另一个微信号导入。"""
    from core import knowledge
    return jsonify({"docs": knowledge.export_docs()})


@app.post("/api/kb/import_docs")
def api_kb_import_docs():
    from core import knowledge
    b = request.get_json(force=True, silent=True) or {}
    docs = b.get("docs")
    if not isinstance(docs, list):
        return jsonify({"ok": False, "error": "docs 必须是列表"}), 400
    n = knowledge.import_docs(docs)
    return jsonify({"ok": True, "chunks": n})


@app.post("/api/kb/add")
def api_kb_add():
    from core import knowledge
    b = request.get_json(force=True, silent=True) or {}
    content = (b.get("content") or "").strip()
    if not content:
        return jsonify({"ok": False, "error": "content 为空"}), 400
    if b.get("chunk"):
        n = knowledge.import_text(content, source=b.get("source", "import"),
                                  title_prefix=b.get("title", ""))
        return jsonify({"ok": True, "chunks": n})
    knowledge.add(b.get("title", ""), content, b.get("source", "manual"))
    return jsonify({"ok": True})


@app.post("/api/kb/import_file")
def api_kb_import_file():
    from core import knowledge, docextract
    f = request.files.get("file") if request.files else None
    data = f.read() if f is not None else (request.get_data() or b"")
    name = (f.filename if f is not None else request.args.get("name")) or "upload"
    if not data:
        return jsonify({"ok": False, "error": "没有收到文件"}), 400
    if len(data) > 30 * 1024 * 1024:
        return jsonify({"ok": False, "error": "文件超过 30MB"}), 400
    try:
        text, kind = docextract.extract(name, data)
    except docextract.ExtractError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    text = (text or "").strip()
    if len(text) < 2:
        return jsonify({"ok": False, "error": "没抽到文字"}), 400
    import os as _os
    n = knowledge.import_text(text, source=request.form.get("source") or _os.path.basename(name),
                              title_prefix=_os.path.splitext(_os.path.basename(name))[0][:30])
    return jsonify({"ok": True, "chunks": n, "chars": len(text), "kind": kind, "name": _os.path.basename(name)})


@app.post("/api/kb/delete")
def api_kb_delete():
    from core import knowledge
    b = request.get_json(force=True, silent=True) or {}
    knowledge.delete(source=b.get("source"), doc_id=b.get("id"))
    return jsonify({"ok": True})


@app.get("/api/kb/search")
def api_kb_search():
    from core import knowledge
    q = request.args.get("q", "")
    return jsonify({"hits": knowledge.search(q, int(request.args.get("k", 5)))})


# ---------------- 人物画像 / 长期记忆 ----------------
@app.get("/api/profiles")
def api_profiles():
    from core import memory
    return jsonify({"profiles": memory.list_profiles()})


@app.get("/api/profiles/<path:wxid>")
def api_profile_detail(wxid):
    from core import memory
    return jsonify(memory.load_profile(wxid))


@app.post("/api/profiles/<path:wxid>/delete")
def api_profile_delete(wxid):
    from core import memory
    import os as _os
    try:
        _os.remove(memory._path(wxid))
    except OSError:
        pass
    return jsonify({"ok": True})


@app.post("/api/profiles/extract")
def api_profiles_extract():
    """立刻抽当前会话画像（不依赖自动开关）。"""
    body = request.get_json(force=True, silent=True) or {}
    chat = (body.get("chat") or "").strip()
    if not chat:
        return jsonify({"ok": False, "error": "缺少 chat"}), 400
    result = botmod.extract_now(chat)
    return jsonify(result)


# ---------------- Agent 开关/工具白名单 ----------------
@app.get("/api/agent/config")
def api_agent_config_get():
    from core import agent, tools
    rules = botmod.load_rules()
    cfg = agent.agent_config(rules)
    return jsonify({"enabled": cfg["enabled"], "tools": cfg["tools"],
                    "all_tools": [s["name"] for s in tools.SPECS]})


@app.post("/api/agent/config")
@_rules_locked
def api_agent_config_set():
    b = request.get_json(force=True, silent=True) or {}
    rules = botmod.load_rules()
    rules["agent"] = {"enabled": bool(b.get("enabled")),
                      "tools": b.get("tools") or []}
    botmod.save_rules(rules)
    return jsonify({"ok": True, "agent": rules["agent"]})


# ---------------- 图片高清存档 ----------------
@app.get("/api/archive")
def api_archive_list():
    from core import imgarchive
    return jsonify({"stats": imgarchive.stats(),
                    **imgarchive.list_archive(limit=int(request.args.get("limit", 200)))})


@app.get("/api/archive/img")
def api_archive_img():
    from core import imgarchive
    chat = request.args.get("chat", "")
    lid = request.args.get("id")
    if not chat or not lid:
        return Response(status=400)
    data = imgarchive.archived_bytes(chat, int(lid))
    if not data:
        return Response(status=404)
    return send_file(io.BytesIO(data), mimetype="image/jpeg")


@app.post("/api/archive/describe")
def api_archive_describe():
    """按需用视觉模型读存档图内容(不再每收图就调)。
    传 {chat,id} 读单张；传 {all:true,limit:N} 补齐最近 N 张未读的。"""
    from core import imgarchive
    body = request.get_json(silent=True) or {}
    if body.get("all"):
        n = imgarchive.describe_undescribed(limit=int(body.get("limit", 12)))
        return jsonify({"ok": True, "described": n})
    chat = body.get("chat", "")
    lid = body.get("id")
    if not chat or lid is None:
        return jsonify({"ok": False, "error": "need chat+id"}), 400
    d = imgarchive.describe(chat, int(lid), force=bool(body.get("force")))
    return jsonify({"ok": bool(d), "desc": d})


@app.get("/api/archive/search")
def api_archive_search():
    from core import imgarchive
    q = request.args.get("q", "")
    # 检索即"需要"→对最近未读图按需补 desc(有上限,避免一次性全量调用)
    if q and request.args.get("describe", "1") != "0":
        imgarchive.describe_undescribed(limit=int(request.args.get("dmax", 12)))
    return jsonify({"hits": imgarchive.search(q, int(request.args.get("k", 20)))})


# ---------------- 定时任务(自然语言) ----------------
@app.get("/api/schedule")
def api_schedule_list():
    from core import schedule
    # 陪伴问候单独在「定时问候」面板管理，这里只列普通提醒任务。
    tasks = [t for t in schedule.list_view() if t.get("kind") != "greeting"]
    return jsonify({"tasks": tasks, "log": schedule.logs()[-20:]})


# 频率 → cron。避开整点重合的常规做法在本地单账号无所谓，问候按用户设定的整点/半点即可。
_GREET_INTERVAL_CRON = {"30m": "*/30 * * * *", "1h": "0 * * * *",
                        "2h": "0 */2 * * *", "3h": "0 */3 * * *"}


@app.get("/api/greeting")
def api_greeting_list():
    from core import schedule
    return jsonify({"tasks": schedule.list_greetings(), "log": schedule.logs()[-10:],
                    "intervals": list(_GREET_INTERVAL_CRON)})


@app.post("/api/greeting")
@sessions.task
def api_greeting_save():
    """新建/编辑一条陪伴型定时问候。body={id?,target,interval,quiet_start,quiet_end,persona?,enabled}。"""
    from core import schedule
    b = request.get_json(force=True, silent=True) or {}
    cron = _GREET_INTERVAL_CRON.get(str(b.get("interval") or "1h"))
    if not cron:
        return jsonify({"ok": False, "message": "频率无效(可选 30m/1h/2h/3h)"}), 400
    qs, qe = (b.get("quiet_start") or "").strip(), (b.get("quiet_end") or "").strip()
    quiet = {"start": qs, "end": qe} if qs and qe else None
    enabled = bool(b.get("enabled", True))
    tid = b.get("id")
    if tid:
        fields = {"cron": cron, "quiet": quiet, "enabled": enabled}
        if (b.get("target") or "").strip():
            fields["target"] = b["target"].strip()
        if b.get("persona") is not None:
            fields["persona"] = (b.get("persona") or "").strip()
        t, err = schedule.update_task(id=int(tid), fields=fields)
        if err:
            return jsonify({"ok": False, "message": err}), 400
        return jsonify({"ok": True, "task": t})
    # 新建:支持一次为多个联系人各建一条问候(targets 列表;兼容旧的单 target)。
    raw = b.get("targets")
    targets = [str(x).strip() for x in raw if str(x).strip()] if isinstance(raw, list) \
        else [t for t in [(b.get("target") or "").strip()] if t]
    if not targets:
        return jsonify({"ok": False, "message": "请选择问候对象"}), 400
    created, failed = [], []
    for target in targets:
        t, err = schedule.add_greeting(target=target, cron=cron, quiet=quiet,
                                       persona=(b.get("persona") or None),
                                       title=(b.get("title") or "定时问候"))
        if err:
            failed.append({"target": target, "message": err})
            continue
        if not enabled:
            schedule.update_task(id=t["id"], fields={"cron": cron, "enabled": False})
            t["enabled"] = False
        created.append(t)
    if not created:
        msg = "；".join(f'{f["target"]}: {f["message"]}' for f in failed) or "创建失败"
        return jsonify({"ok": False, "message": msg}), 400
    return jsonify({"ok": True, "tasks": created, "failed": failed,
                    "task": created[0]})  # task 兼容旧前端


@app.post("/api/schedule/nl")
@sessions.task
def api_schedule_nl():
    """自然语言创建/取消/列出定时任务。"""
    from core import schedule
    text = (request.get_json(force=True, silent=True) or {}).get("text", "").strip()
    if not text:
        return jsonify({"ok": False, "message": "描述为空"}), 400
    return jsonify(schedule.handle_nl(text))


@app.post("/api/greet")
@sessions.task
def api_greet():
    """网页"打招呼"：按该会话最近上下文,用人设生成一句问候并发送。"""
    b = request.get_json(force=True, silent=True) or {}
    chat = b.get("chat")
    if not chat:
        return jsonify({"ok": False, "message": "缺 chat"}), 400
    hint = b.get("hint") or b.get("text") or ""
    if hint is not None and not isinstance(hint, str):
        return jsonify({"ok": False, "message": "hint 必须是文本"}), 400
    try:
        res = botmod.greet(chat, hint=hint)
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "message": str(e)})
    return jsonify(res)


@app.post("/api/schedule")
def api_schedule_create():
    """表单新建提醒任务。JSON:target(微信号/群号或名字)、title、prompt、cron 或 once_at(YYYY-MM-DD HH:MM)、
    mention(群里 @ 谁)、use_llm、persona、enabled(默认 true)。"""
    from core import schedule
    d = request.get_json(force=True, silent=True) or {}
    cron = (d.get("cron") or "").strip() or None
    once_at = (d.get("once_at") or "").strip() or None
    if cron and not schedule._valid_cron(cron):
        return jsonify({"ok": False, "message": f"cron 不合法:{cron}"}), 400
    t, err = schedule.add_task(d.get("title") or "", d.get("target") or "", d.get("prompt") or "",
                               cron=cron, once_at=once_at, mention=(d.get("mention") or "").strip() or None,
                               use_llm=bool(d.get("use_llm")), persona=(d.get("persona") or "").strip() or None,
                               kind="call" if d.get("kind") == "call" else "reminder")
    if err:
        return jsonify({"ok": False, "message": err}), 400
    if d.get("enabled") is False:
        t, _ = schedule.update_task(id=t["id"], fields={"enabled": False})
    return jsonify({"ok": True, "task": t, "schedule_desc": schedule.describe_schedule(t)})


@app.get("/api/schedule/fires")
def api_schedule_fires():
    """定时任务执行记录(新→旧)。query:task_id、chat、limit(默认 50)。"""
    from core import schedule
    try:
        limit = max(1, min(500, int(request.args.get("limit", 50))))
    except ValueError:
        limit = 50
    tid = request.args.get("task_id")
    rows = schedule.recent_fires(chat=request.args.get("chat") or None, limit=2000)
    if tid:
        rows = [r for r in rows if str(r.get("task_id")) == str(tid)]
    return jsonify({"fires": rows[:limit]})


@app.post("/api/schedule/<int:tid>/delete")
def api_schedule_delete(tid):
    from core import schedule
    n = schedule.remove_task(id=tid)
    return jsonify({"ok": n > 0})


@app.post("/api/schedule/<int:tid>/update")
def api_schedule_update(tid):
    """编辑任务(改时间/内容/目标等)。body=要改的字段(cron/once_at/prompt/title/target/mention/use_llm)。"""
    from core import schedule
    fields = request.get_json(force=True, silent=True) or {}
    t, err = schedule.update_task(id=tid, fields=fields)
    if err:
        return jsonify({"ok": False, "message": err}), 400
    return jsonify({"ok": True, "task": t,
                    "schedule_desc": schedule.describe_schedule(t)})


@app.post("/api/schedule/<int:tid>/run")
@sessions.task
def api_schedule_run(tid):
    """立即手动触发一次(测试用)。"""
    from core import schedule
    for t in schedule.load_tasks():
        if t.get("id") == tid:
            threading.Thread(target=schedule.fire, args=(t,),
                kwargs={"session": sessions.capture()}, daemon=True).start()
            return jsonify({"ok": True})
    return jsonify({"ok": False, "error": "任务不存在"}), 404


@app.post("/api/distill/candidates")
def api_distill_candidates():
    g = (request.get_json(force=True, silent=True) or {}).get("group")
    if not g:
        return jsonify({"error": "缺少 group"}), 400
    return jsonify(distill.candidates(g))


@app.post("/api/distill/run")
def api_distill_run():
    b = request.get_json(force=True, silent=True) or {}
    if not b.get("group") or not b.get("wxid"):
        return jsonify({"ok": False, "error": "缺少 group/wxid"}), 400
    if not llm.available():
        return jsonify({"ok": False, "error": "未配置 LLM(先在 llm_config.json 填 api_key)"}), 400
    try:
        data, msg = distill.run(b["group"], b["wxid"], b.get("name"))
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(e)}), 500
    if not data:
        return jsonify({"ok": False, "error": msg}), 400
    return jsonify({"ok": True, "slug": data["slug"], "name": data["name"],
                    "stats": data["stats"], "persona": data["persona"]})


@app.post("/api/distill/self")
def api_distill_self():
    """蒸馏自己：汇总所有群聊+私聊里自己发的话。"""
    if not llm.available():
        return jsonify({"ok": False, "error": "未配置 LLM(先在 AI设置 填 api_key)"}), 400
    b = request.get_json(force=True, silent=True) or {}
    try:
        data, msg = distill.run_self(b.get("name"))
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(e)}), 500
    if not data:
        return jsonify({"ok": False, "error": msg}), 400
    return jsonify({"ok": True, "slug": data["slug"], "name": data["name"],
                    "stats": data["stats"], "persona": data["persona"]})


@app.post("/api/sync")
def api_sync():
    res = do_sync(force=bool(request.args.get("force")))
    return jsonify({"ok": True, "result": res})


_namecache = {"t": 0, "map": {}}


def _name_map():
    now = time.time()
    if now - _namecache["t"] < 30 and _namecache["map"]:
        return _namecache["map"]
    m = {}
    try:
        for u, info in contacts.all_names().items():
            m[u] = {"name": info["name"], "head": info.get("head_url")}
        for g in contacts.list_groups():
            m[g["username"]] = {"name": g["name"], "head": g.get("head_url")}
    except Exception:  # noqa: BLE001
        pass
    _namecache["t"] = now
    _namecache["map"] = m
    return m


_OTHER_ACCOUNTS = {
    "weixin", "filehelper", "fmessage", "medianote", "floatbottle", "newsapp",
    "qqmail", "tmessage", "qmessage", "mphelper", "brandsessionholder",
    "notification_messages", "notifymessage", "exmail_tool", "officialaccounts",
    "helper_entry", "weixinreminder", "qqsync", "blogapp", "masssendapp",
    "shakeapp", "lbsapp", "voipapp", "voicevoipapp",
}


def _is_other(username, name=""):
    """判断会话是否属于「其他」(公众号/服务号/系统/官方通知)，而非私聊/群聊。"""
    u = username or ""
    if u.endswith("@chatroom"):
        return False                      # 群聊
    if u.startswith("gh_"):
        return True                       # 公众号/服务号
    if u in _OTHER_ACCOUNTS:
        return True                       # 系统账号
    if any(sb in u for sb in ("sessionholder", "brandservice", "notification",
                              "@brand")):
        return True                       # 品牌/服务/通知类占位会话
    if "@openim" in u:
        return False                      # 企业微信真人联系人
    if name in ("公众号", "服务号", "订阅号", "微信团队", "微信支付", "腾讯新闻"):
        return True
    return False                          # 其余=私聊


# 折叠占位会话：只是镜像被折叠账号的最新一条，与真实账号重复，直接不显示
_HOLDER_ACCOUNTS = {"brandsessionholder", "brandservicesessionholder",
                    "opencustomerservicemsg", "notification_messages2"}


def _is_holder(u):
    return u in _HOLDER_ACCOUNTS or "sessionholder" in (u or "")


@app.get("/api/sessions")
def api_sessions():
    try:
        decrypt.run(force=False, only=["session", "contact"])   # 保证未读数、置顶(contact.flag)等是最新(变了才重解密)
    except Exception:  # noqa: BLE001
        pass
    try:
        ss = messages.list_sessions(limit=1000)   # 置顶的会话可能很久没消息,不能被 200 条的截断挡在外面
    except FileNotFoundError as e:
        return jsonify({"error": str(e)}), 409
    ss = [s for s in ss if not _is_holder(s["username"])]   # 去掉折叠占位重复项
    ov = _pin_overrides()
    for s in ss:   # 后台手动置顶/取消优先于微信里的置顶状态
        if s["username"] in ov:
            s["pinned"] = bool(ov[s["username"]].get("v"))
    nm = _name_map()
    chats, others = [], []
    for s in ss:
        info = nm.get(s["username"], {})
        s["name"] = info.get("name") or s["username"]
        s["head_url"] = info.get("head")
        if _is_other(s["username"], s["name"]) and not s.get("pinned"):   # 置顶的公众号在微信里单独显示,不收进订阅号
            s["category"] = "other"
            others.append(s)
        else:
            s["category"] = "chat"
            chats.append(s)
    # 微信主列表是私聊和群,公众号/服务号收在「订阅号」里。这里同样收成一组,
    # 用其中最新一条的时间插入主列表,不再和私聊按时间混在一起。
    if others:
        latest = max(others, key=lambda s: s.get("last_timestamp") or 0)
        chats.append({"username": "__subscriptions__", "name": "公众号",
                      "summary": f"{latest['name']}：{latest.get('summary') or ''}",
                      "last_timestamp": latest.get("last_timestamp") or 0,
                      "unread": sum(s.get("unread") or 0 for s in others),
                      "is_group": False, "category": "folder", "children": others})
    # 和微信一样:置顶的排最前(置顶内部、非置顶内部各自按最近消息时间倒序)
    chats.sort(key=lambda s: (bool(s.get("pinned")), s.get("last_timestamp") or 0), reverse=True)
    return jsonify(chats)


def _pin_path():
    return os.path.join(config.WORK_DIR, "pin_overrides.json")


_PIN_DIRECT_TTL = 180   # 直发置顶成功后,界面先按这个值显示几分钟,等微信联系人库同步


def _pin_overrides():
    """{username: {"v": bool, "t": 时间戳, "direct": 是否已同步到微信}}。
    直发成功的条目只做短期过渡(过期后以微信为准);直发失败/不可用的条目是后台本地置顶,一直有效。"""
    try:
        with open(_pin_path(), encoding="utf-8") as f:
            d = json.load(f)
    except Exception:  # noqa: BLE001
        return {}
    out, now = {}, time.time()
    for u, e in (d if isinstance(d, dict) else {}).items():
        if isinstance(e, bool):                      # 兼容旧格式
            e = {"v": e, "t": 0, "direct": False}
        if not isinstance(e, dict):
            continue
        if e.get("direct") and now - float(e.get("t") or 0) > _PIN_DIRECT_TTL:
            continue
        out[u] = e
    return out


def _save_pin_overrides(ov):
    os.makedirs(config.WORK_DIR, exist_ok=True)
    tmp = _pin_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(ov, f, ensure_ascii=False)
    os.replace(tmp, _pin_path())


@app.post("/api/session/pin")
def api_session_pin():
    """会话置顶/取消置顶。优先直发(调微信内部 SetTop,和界面右键同路径,账号上同步);
    直发不可用时退回只改后台本地排序。"""
    d = request.get_json(silent=True) or {}
    u = str(d.get("username") or "").strip()
    pinned = bool(d.get("pinned"))
    if not u or u.startswith("__"):
        return jsonify({"ok": False, "error": "bad username"}), 400
    synced, err = False, ""
    try:
        from core import direct_send
        direct_send.set_top(u, pinned, source="console")
        synced = True
    except Exception as e:  # noqa: BLE001
        err = str(getattr(e, "message", "") or e)
    ov = _pin_overrides()
    ov[u] = {"v": pinned, "t": time.time(), "direct": synced}
    _save_pin_overrides(ov)
    return jsonify({"ok": True, "username": u, "pinned": pinned, "synced": synced, "error": err})


@app.post("/api/session/forward")
def api_session_forward():
    """合并转发:把 chat 里选中的文字消息(local_ids)以「聊天记录」卡片发给 to。走底层直发。"""
    d = request.get_json(silent=True) or {}
    chat = str(d.get("chat") or "").strip()
    to = str(d.get("to") or "").strip()
    ids = d.get("local_ids") or []
    if not chat or not to or not isinstance(ids, list) or not ids:
        return jsonify({"ok": False, "error": "缺少会话/目标/消息"}), 400
    try:
        from core import direct_send
        r = direct_send.forward_merged(chat, to, ids, source="console")
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "code": getattr(e, "code", "failed"),
                        "error": str(getattr(e, "message", "") or e)}), 200
    return jsonify({"ok": True, "count": len(ids), "message": r.get("message", "")})


_EMOJI_HOST = re.compile(r"(?:^|\.)(?:tc\.qq\.com|qpic\.cn|qlogo\.cn|weixin\.qq\.com|wechat\.com)$", re.I)
_emoji_cache = {}


@app.get("/api/emoji")
def api_emoji():
    """代取表情图。聊天里的表情 cdnurl 有的只有 http(vweixinf.tc.qq.com 的 https 证书不对),
    控制台是 https 页面,浏览器直接加载 http 图会被当作混合内容拦掉,所以由后端取了再给页面。
    只允许腾讯图床域名,不接受 IP,不跟随到别的域名(防 SSRF)。"""
    import ipaddress
    import urllib.error
    import urllib.parse
    import urllib.request
    url = (request.args.get("u") or "").strip()
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname or ""
    try:
        ipaddress.ip_address(host)
        return "", 400
    except ValueError:
        pass
    if parts.scheme not in ("http", "https") or not _EMOJI_HOST.search(host):
        return "", 400
    hit = _emoji_cache.get(url)
    if hit is None:
        class _Guard(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                h = urllib.parse.urlsplit(newurl).hostname or ""
                if not _EMOJI_HOST.search(h):
                    raise urllib.error.HTTPError(newurl, code, "blocked redirect", headers, fp)
                return super().redirect_request(req, fp, code, msg, headers, newurl)
        op = urllib.request.build_opener(urllib.request.ProxyHandler({}), _Guard())
        try:
            with op.open(urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=15) as r:
                data = r.read(8 * 1024 * 1024 + 1)
        except Exception:  # noqa: BLE001
            return "", 404
        if not data or len(data) > 8 * 1024 * 1024:
            return "", 404
        mime = ("image/gif" if data[:4] == b"GIF8" else "image/png" if data[:4] == b"\x89PNG"
                else "image/jpeg" if data[:3] == b"\xff\xd8\xff" else "image/webp" if data[8:12] == b"WEBP" else "")
        if not mime:
            return "", 404
        if len(_emoji_cache) >= 80:
            _emoji_cache.pop(next(iter(_emoji_cache)))
        hit = _emoji_cache[url] = (data, mime)
    resp = Response(hit[0], mimetype=hit[1])
    resp.headers["Cache-Control"] = "private, max-age=86400"
    return resp


@app.get("/send-curl")
def send_curl_page():
    return send_from_directory(os.path.join(config.PROJECT_DIR, "static"), "send-curl.html")


@app.get("/direct-send")
def direct_send_page():
    return send_from_directory(os.path.join(config.PROJECT_DIR, "static"), "direct-send.html")


@app.get("/api/direct/status")
def api_direct_status():
    from core import direct_send
    return jsonify(direct_send.status())


@app.get("/api/direct/history")
def api_direct_history():
    from core import direct_send
    return jsonify(history=direct_send.history())


@app.post("/api/direct/send")
def api_direct_send():
    """实验直发:只给后台「直发测试」页手动用,不走 bot 发送链路。
    JSON:chat, content, name;at=[wxid](群里 @ 人,不填时正文里的「@成员名」自动变成真 @);quote=被引用消息 local_id。"""
    from core import direct_send
    data = request.get_json(silent=True) or {}
    at, quote = data.get("at"), data.get("quote")
    try:
        if quote not in (None, ""):
            try:
                quote = int(quote)
            except (TypeError, ValueError):
                raise direct_send.DirectSendError("bad_param", "quote 必须是 local_id 整数")
        else:
            quote = None
        if isinstance(at, str) and at != "auto":
            at = [at]
        row = direct_send.send(data.get("chat"), data.get("content"), data.get("name") or "",
                               at=at or "auto", quote=quote)
    except direct_send.DirectSendError as e:
        return jsonify(ok=False, code=e.code, error=e.message), 409
    return jsonify(row)


@app.get("/api/send_mode")
def api_send_mode_get():
    from core import send_mode
    return jsonify(send_mode.get())


@app.post("/api/send_mode")
def api_send_mode_set():
    """机器人回复的发送方式:ui=界面自动化,direct=直发。立即生效。"""
    from core import send_mode
    data = request.get_json(silent=True) or {}
    flags = {k: data[k] for k in send_mode.FLAGS if isinstance(data.get(k), bool)}
    try:
        cur = send_mode.set(data.get("mode"), **flags)
    except ValueError as e:
        return jsonify(error=str(e)), 400
    return jsonify(cur)


@app.post("/api/direct/send_image")
def api_direct_send_image():
    """直发图片、视频、音频或任意文件(按文件头判断:图片/视频照常发;音频转声波视频或按配置发 mp3 文件;
    其它文件、或表单 as_file=1 时发文件卡片)。表单 file=文件;或 JSON path=/api/upload 返回的路径(仅限 work 下上传目录)。"""
    from core import direct_send
    try:
        f = request.files.get("file")
        if f is not None:
            form = request.form
            chat, name = form.get("chat"), form.get("name") or ""
            label = os.path.basename(f.filename or "") or "图片"
            blob = f.read()
            from core import tts
            mk = direct_send.media_kind(blob[:16])
            if form.get("as_file") == "1" or mk is None:
                kind, path = "file", direct_send.stage_file(blob, label)   # 文档等非媒体文件:发文件卡片
            elif mk == "audio" and tts.send_as() == "file":
                kind, path = "file", direct_send.stage_file(blob, label)   # 音频按配置发成 mp3 文件
            else:
                kind, path = direct_send.stage_media(blob, label)
        else:
            data = request.get_json(silent=True) or {}
            chat, name = data.get("chat"), data.get("name") or ""
            path = os.path.realpath(str(data.get("path") or ""))
            allowed = [os.path.realpath(os.path.join(config.WORK_DIR, d)) + os.sep
                       for d in ("uploads", "direct_media")]
            if not any(path.startswith(a) for a in allowed):
                raise direct_send.DirectSendError("bad_path", "path 只能是 /api/upload 返回的路径")
            label = os.path.basename(path)
            kind = None
        sent_at = time.time()
        if kind == "file":
            row = direct_send.send_file(chat, path, name, label)
            upload_type = 49
        elif kind in ("video", "voice"):
            row = direct_send.send_video(chat, path, name, ("语音 · " if kind == "voice" else "") + label)
            upload_type = 43
        elif kind == "image":
            row = direct_send.send_image(chat, path, name, label)
            upload_type = 3
        else:
            row = direct_send.send_media(chat, path, name, label)
            upload_type = {"image": 3, "video": 43, "file": 49}.get(row.get("kind"))
        # 「已交给微信」只是调用返回。图片/视频/文件要等微信上传完,状态 5 是红色感叹号。
        if upload_type and row.get("ok"):
            upload = direct_send.wait_upload(chat, upload_type, sent_at)
            row["upload"] = upload
            if upload == direct_send.UPLOAD_FAILED:
                row.update(ok=False, code="wechat_upload_failed",
                           error="微信上传失败(红色感叹号)。一次失败后,之后的图片/视频/文件都会失败,需要重启微信")
    except direct_send.DirectSendError as e:
        return jsonify(ok=False, code=e.code, error=e.message), 409
    if row.get("ok") is False:
        return jsonify(row), 409
    return jsonify(row)


@app.get("/api/tts/config")
def api_tts_config():
    """音色配置 + 微软在线可用的中文音色(下拉框用;取不到时 edge_voices 为空并带 edge_error)。"""
    from core import tts
    out = tts.get_config()
    try:
        out["edge_voices"] = tts.list_edge_voices()
    except tts.TTSError as e:
        out.update(edge_voices=[], edge_error=e.message)
    return jsonify(out)


@app.post("/api/tts/config")
def api_tts_config_set():
    """JSON:{voice:{key,label,name,rate,pitch,volume}} 新增/修改;{delete:key} 删除或恢复预设;{default:key};
    {send_as:"video"|"file"} 语音发送形式;{hidden:[预设key]} 隐藏内置音色;{keep_only:[key]} 只留这些音色。"""
    from core import tts
    data = request.get_json(silent=True) or {}
    try:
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
    except tts.TTSError as e:
        return jsonify(ok=False, code=e.code, error=e.message), 400
    return jsonify(dict(out, ok=True))


@app.post("/api/tts/clone")
def api_tts_clone():
    """复刻音色(本人或已授权的声音)。表单:file(音频或视频)或 from_voice(沿用已有音色的录音),
    label, consent=1, provider(aliyun/minimax/volcengine/elevenlabs,默认 aliyun), model, speaker_id(火山引擎已购音色号)。"""
    from core import voice_clone, tts
    form = request.form
    if form.get("consent") != "1":
        return jsonify(ok=False, error="请确认这是本人或已获授权的声音"), 400
    f = request.files.get("file")
    from_voice = (form.get("from_voice") or "").strip()
    if f is None and not from_voice:
        return jsonify(ok=False, error="缺少录音文件"), 400
    label = (form.get("label") or "").strip()[:30] or "复刻音色"
    src = None
    if f is not None:
        d = os.path.join(config.WORK_DIR, "voice_clone")
        os.makedirs(d, exist_ok=True)
        src = os.path.join(d, time.strftime("%Y%m%d-%H%M%S") + "-upload" + os.path.splitext(f.filename or "")[1][:8])
        f.save(src)
    try:
        key, vid, secs = voice_clone.create_voice(src, label, provider=form.get("provider") or "aliyun",
                                                  model=form.get("model") or None,
                                                  opts={"speaker_id": form.get("speaker_id") or ""},
                                                  from_voice=from_voice or None)
    except voice_clone.CloneError as e:
        return jsonify(ok=False, code=e.code, error=e.message), 400
    except tts.TTSError as e:
        return jsonify(ok=False, code=e.code, error=e.message), 400
    return jsonify(dict(tts.get_config(), ok=True, key=key, sample_seconds=round(secs, 1)))


@app.get("/api/voice/providers")
def api_voice_providers():
    """语音厂商(可复刻的模型、计费提示)和各家 API Key 的状态(key 打码)。"""
    from core import voice_keys, voice_providers
    keys = voice_keys.view()
    out = []
    for p in voice_providers.catalog():
        k = keys.get(p["id"]) or {"keys": [], "auto_enroll": None}
        out.append(dict(p, keys=k["keys"], auto_enroll=p["auto_enroll_default"] if k["auto_enroll"] is None
                        else k["auto_enroll"]))
    return jsonify(providers=out)


@app.post("/api/voice/keys")
def api_voice_keys():
    """管理 API Key。JSON:provider + action:
    add {key, label, group} / update {id, label, group, enabled} / reset {id} / delete {id} / auto_enroll {on}。"""
    from core import voice_keys, voice_providers
    data = request.get_json(silent=True) or {}
    pid, action = data.get("provider"), data.get("action")
    if pid not in voice_providers.PROVIDERS:
        return jsonify(ok=False, error="不支持的厂商"), 400
    try:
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
            return jsonify(ok=False, error="action 不对"), 400
    except ValueError as e:
        return jsonify(ok=False, error=str(e)), 400
    return api_voice_providers()


@app.post("/api/tts/preview")
def api_tts_preview():
    """试听:返回 mp3。JSON:text, voice, 可选 rate/pitch/volume 临时覆盖(不保存)。"""
    from core import tts
    data = request.get_json(silent=True) or {}
    try:
        path = tts.synth(data.get("text") or "你好，这是试听。", data.get("voice"), data.get("rate"),
                         data.get("pitch"), data.get("volume"),
                         out_dir=os.path.join(config.WORK_DIR, "tts_preview"))
    except tts.TTSError as e:
        return jsonify(ok=False, code=e.code, error=e.message), 400
    with open(path, "rb") as f:
        body = f.read()
    try:
        os.remove(path)
    except OSError:
        pass
    return app.response_class(body, mimetype="audio/mpeg")


@app.post("/api/direct/send_tts")
def api_direct_send_tts():
    """文字转语音后直发。JSON:chat, text, voice(音色 key,可空=默认), name, send_as(video/file,可空=配置)。"""
    from core import direct_send
    data = request.get_json(silent=True) or {}
    try:
        row = direct_send.send_tts(data.get("chat"), data.get("text"), data.get("voice") or None,
                                   data.get("name") or "", source=data.get("source") or "manual",
                                   send_as=data.get("send_as") or None)
    except direct_send.DirectSendError as e:
        return jsonify(ok=False, code=e.code, error=e.message), 409
    return jsonify(row)


@app.get("/api/voice_reply")
def api_voice_reply_get():
    """机器人语音回复设置。available=微信版本支持「发语音」(4.1.9+)。"""
    from core import voice_reply
    return jsonify(dict(voice_reply.get_config(), available=voice_reply.available(), modes=list(voice_reply.MODES)))


@app.post("/api/voice_reply")
def api_voice_reply_set():
    """JSON:{global:{enabled,mode,chance,voice,max_chars}} 改全局;{chat, set:{...}} 改单个会话;
    {chat, clear:true} 去掉会话覆盖。"""
    from core import voice_reply, tts
    data = request.get_json(silent=True) or {}
    try:
        if isinstance(data.get("global"), dict):
            out = voice_reply.set_global(**data["global"])
        elif data.get("chat") and data.get("clear"):
            out = voice_reply.clear_chat(str(data["chat"]))
        elif data.get("chat") and isinstance(data.get("set"), dict):
            out = voice_reply.set_chat(str(data["chat"]), **data["set"])
        else:
            return jsonify(ok=False, error="参数不对"), 400
    except (ValueError, TypeError, tts.TTSError) as e:
        return jsonify(ok=False, error=getattr(e, "message", None) or str(e)), 400
    return jsonify(dict(out, ok=True, available=voice_reply.available()))


@app.post("/api/direct/revoke")
def api_direct_revoke():
    """撤回我发的消息(底层直调,2 分钟内)。JSON:chat=wxid/群号,local_id 可选(不填=该会话我最近发的一条)。"""
    from core import direct_send
    data = request.get_json(silent=True) or {}
    lid = data.get("local_id")
    try:
        if lid not in (None, ""):
            try:
                lid = int(lid)
            except (TypeError, ValueError):
                raise direct_send.DirectSendError("not_found", "local_id 必须是整数")
        row = direct_send.revoke(data.get("chat"), lid if lid not in (None, "") else None,
                                 data.get("name") or "", source=data.get("source") or "manual")
    except direct_send.DirectSendError as e:
        return jsonify(ok=False, code=e.code, error=e.message), 409
    return jsonify(row)


@app.get("/api/send/targets")
def api_send_targets():
    """登录后的复制清单。to 是微信显示名，chat 是微信号或群号。"""
    try:
        people = contacts.list_contacts()
        groups = contacts.list_groups()
    except FileNotFoundError as e:
        return jsonify({"error": str(e)}), 409
    rows = [{"kind": "私聊", "to": p.get("name") or p.get("username") or "",
             "chat": p.get("username") or ""} for p in people]
    rows += [{"kind": "群", "to": g.get("name") or g.get("username") or "",
              "chat": g.get("username") or ""} for g in groups]
    rows = [r for r in rows if r["to"] and r["chat"]]
    return jsonify(
        targets=rows,
        url=request.host_url.rstrip("/") + "/api/send",
        token=os.environ.get("WXBOT_API_TOKEN") or "")


@app.get("/api/contacts")
def api_contacts():
    try:
        return jsonify(contacts.list_contacts())
    except FileNotFoundError as e:
        return jsonify({"error": str(e)}), 409


@app.get("/api/groups")
def api_groups():
    try:
        return jsonify(contacts.list_groups())
    except FileNotFoundError as e:
        return jsonify({"error": str(e)}), 409


@app.get("/api/groups/<path:chatroom>/members")
def api_group_members(chatroom):
    try:
        return jsonify(contacts.group_members(chatroom))
    except FileNotFoundError as e:
        return jsonify({"error": str(e)}), 409


@app.get("/api/messages")
def api_messages():
    chat = request.args.get("chat")
    if not chat:
        return jsonify({"error": "缺少 chat 参数"}), 400
    limit = int(request.args.get("limit", 50))
    before = request.args.get("before")
    before = int(before) if before else None
    try:
        # 已有解密库就先读它。整库重解密(一个号的消息库有几十 MB)放到后台,
        # 不然每次点开会话都要等解密完,页面一直是空的。
        if not (os.path.exists(config.decrypted_path("message"))
                or os.path.exists(config.decrypted_path("biz_message"))):
            decrypt.run(force=False, only=["message", "biz_message"])
        else:
            threading.Thread(target=lambda: decrypt.run(force=False, only=["message", "biz_message"]),
                             daemon=True).start()
    except Exception:  # noqa: BLE001
        pass
    try:
        rows=messages.get_messages(chat, limit=limit, before=before)
        from core import local_media
        states=local_media.observe(chat,rows)
        for row in rows:
            if row.get('type') in (3,34,43):
                state=states.get(row.get('local_id'),{})
                row['media_status']=state.get('status','pending')
                row['media_label']=local_media.LABELS.get(row['media_status'],'等待媒体就绪')
                row['media_updated']=state.get('updated',0)
        # 控制台里点「转文字」转过的语音:把缓存的文字带上(微信自带转写优先,已在 row 里)
        voice_ids=[r['local_id'] for r in rows if r.get('type')==34 and not r.get('voice_transcript') and r.get('local_id')]
        if voice_ids:
            from core import voice_transcripts
            cached=voice_transcripts.get_many(chat, voice_ids)
            for row in rows:
                if row.get('local_id') in cached and not row.get('voice_transcript'):
                    row['voice_transcript']=cached[row['local_id']]
                    row['voice_transcript_source']='console_stt'
        return jsonify(rows)
    except FileNotFoundError as e:
        return jsonify({"error": str(e)}), 409


@app.get('/static/avatar-placeholder.svg')
def avatar_placeholder():
    return send_file(os.path.join(config.PROJECT_DIR, 'static', 'avatar-placeholder.svg'))


@app.get('/static/nav.css')
def nav_css():
    return send_file(os.path.join(config.PROJECT_DIR, 'static', 'nav.css'), mimetype='text/css')


@app.get('/static/nav.js')
def nav_js():
    return send_file(os.path.join(config.PROJECT_DIR, 'static', 'nav.js'), mimetype='application/javascript')


@app.get("/api/avatar")
def api_avatar():
    username = request.args.get("username", "")
    data, mime = avatars.get_avatar(username) 
    if not data:
        data, mime = avatars.cached(username)
    if not data:
        if username == 'newsapp':
            return send_file(os.path.join(config.PROJECT_DIR, 'static', 'news-avatar.svg'))
        info = contacts.all_names().get(username, {})
        url = info.get('head_url') or ''
        if url.startswith(('https://', 'http://')):
            data, mime = avatars.fetch_remote(username, url)
        if not data:
            return send_file(os.path.join(config.PROJECT_DIR, 'static', 'avatar-placeholder.svg'))
    resp = send_file(io.BytesIO(data), mimetype=mime)
    # 头像很少变。浏览器按这个缓存一天,刷新页面不再逐个回微信要。
    resp.headers["Cache-Control"] = "private, max-age=86400"
    return resp


@app.get("/api/msgimage")
def api_msgimage():
    from core import imgdec
    chat = request.args.get("chat", "")
    lid = request.args.get("id")
    if not chat or not lid:
        return Response(status=400)
    # 本地没有这份图的文件时直接 404。get_msg_image 会把每个候选都读出来用
    # PIL 量尺寸，一张不存在的图也能拖住工作线程几秒。
    if not imgdec.image_file_present(chat, int(lid)):
        return Response(status=404)
    data, mime = imgdec.get_msg_image(chat, int(lid))
    if not data:
        return Response(status=404)
    resp = send_file(io.BytesIO(data), mimetype=mime)
    resp.headers["Cache-Control"] = "private, max-age=86400"
    return resp


@app.post("/api/harvest")
def api_harvest():
    # Cached older pages may still call this endpoint. They cannot drive UI.
    return jsonify(ok=True, decrypted=0, mode='local_hook', ui_navigation=False,
                   log=['已停用界面翻图，媒体由本地读取与进程捕获提供'])


@app.get('/api/media/status')
def api_media_status():
    from core import local_media
    return jsonify(local_media.hook_status())


@app.post('/api/media/refresh')
def api_media_refresh():
    from core import local_media
    body = request.get_json(force=True, silent=True) or {}
    chat = body.get('chat')
    if not isinstance(chat,str) or not chat or len(chat)>256:
        return jsonify(error='请选择一个聊天'),400
    rows=messages.get_messages(chat,limit=60)
    states=local_media.observe(chat,rows,reset=True)
    local_media.start()
    return jsonify(ok=True, queued=len(states), ui_navigation=False)


@app.post("/api/voice_text")
def api_voice_text():
    """把一条语音消息转成文字(手动点「转文字」才调,结果缓存)。JSON:chat, id=消息 local_id。"""
    from core import llm, media, stt, voice_transcripts
    data = request.get_json(silent=True) or {}
    chat, lid = str(data.get("chat") or ""), data.get("id")
    if not chat or not lid:
        return jsonify(ok=False, error="缺少 chat / id"), 400
    cached = voice_transcripts.get(chat, lid)
    if cached:
        return jsonify(ok=True, text=cached, cached=True)
    cfg = llm.load_cfg()
    if not cfg.get("enable_stt"):
        return jsonify(ok=False, error="这个微信还没开启语音转文字（公共设置 → AI 模型里打开「语音转写」并配好阿里云密钥）"), 409
    audio, mime = media.get_msg_voice(chat, int(lid))
    if not audio:
        return jsonify(ok=False, error="这条语音还没下载到本地，没法转文字（先在微信里点播放一次）"), 404
    try:
        text = stt.transcribe(audio, mime=mime, cfg=cfg, strict=True)
    except llm.CapabilityError as e:
        return jsonify(ok=False, error=str(e) or "语音转文字没配置好"), 409
    except Exception as e:  # noqa: BLE001
        return jsonify(ok=False, error="识别服务出错：" + (str(e)[:120] or e.__class__.__name__)), 502
    text = (text or "").strip()
    if not text:
        return jsonify(ok=False, error="没识别出内容（可能太短或没声音）"), 422
    voice_transcripts.put(chat, lid, text)
    return jsonify(ok=True, text=text)


@app.get("/api/msgvoice")
def api_msgvoice():
    from core import media
    chat = request.args.get("chat", "")
    lid = request.args.get("id")
    if not chat or not lid:
        return Response(status=400)
    data, mime = media.get_msg_voice(chat, int(lid))
    if not data:
        return Response(status=404)
    resp = send_file(io.BytesIO(data), mimetype=mime)
    resp.headers["Cache-Control"] = "private, max-age=86400"
    return resp


@app.get("/api/msgvideo")
def api_msgvideo():
    """完整视频(微信已下载到本地的才有)。直接按文件发,浏览器能拖进度条;没下载返回 404 + 原因。"""
    from core import media
    chat = request.args.get("chat", "")
    lid = request.args.get("id")
    if not chat or not lid:
        return Response(status=400)
    path, mime = media.get_msg_video_path(chat, int(lid))
    if not path and request.args.get("dl") == "1" and mime == "not-downloaded":
        # 微信没下载过:让微信自己的 CDN 核心现下(libwxdirect.so op 11),下完再播
        from core import video_dl
        try:
            path, mime = video_dl.download(chat, int(lid)), "video/mp4"
        except video_dl.VideoDlError as e:
            return Response(f"{e.code}: {e.message}", status=404)
    if not path:
        return Response(mime, status=404)
    resp = send_file(path, mimetype=mime, conditional=True)
    resp.headers["Cache-Control"] = "private, max-age=86400"
    return resp


@app.get("/api/msgvideothumb")
def api_msgvideothumb():
    from core import media
    chat = request.args.get("chat", "")
    lid = request.args.get("id")
    if not chat or not lid:
        return Response(status=404)
    data, mime = media.get_msg_video_thumb(chat, int(lid))
    if not data:
        return Response(status=404)
    resp = send_file(io.BytesIO(data), mimetype=mime)
    resp.headers["Cache-Control"] = "private, max-age=86400"
    return resp


@app.post("/api/send")
@sessions.task
def api_send():
    """Create a durable send job; receipt uncertainty never triggers automatic resend."""
    from core import sendq
    body = request.get_json(force=True, silent=True) or {}
    to = body.get("to")
    kind = body.get("type", "text")
    chat = body.get("chat")            # stable target requested; UI proof is still required
    if not to:
        return jsonify({"ok": False, "error": "缺少 to（会话显示名）"}), 400
    content = body.get("content", "")
    path = body.get("path", "")
    if kind == "text" and not content:
        return jsonify({"ok": False, "error": "content 为空"}), 400
    if kind == "image" and (not path or not os.path.exists(path)):
        return jsonify({"ok": False, "error": f"图片不存在：{path}"}), 400
    if kind not in ("text", "image"):
        return jsonify({"ok": False, "error": "type 必须是 text/image"}), 400
    # 群里 @ 人:at=[wxid...](名字自动补到正文开头);quote=被引用消息的 local_id(引用回复)。
    # 直发(微信 4.1.13+)才有真 @ 提醒和引用;界面发送时降级成普通文字。
    at, quote = body.get("at"), body.get("quote")
    if kind == "text" and (at or quote not in (None, "")):
        from core import direct_send
        try:
            if at:
                if not (chat or "").endswith("@chatroom"):
                    raise direct_send.DirectSendError("bad_at", "只有群聊能 @ 人(要带 chat 群号)")
                content, _ = direct_send.mention_text(chat, [at] if isinstance(at, str) else list(at), content)
            if quote not in (None, ""):
                if not chat:
                    raise direct_send.DirectSendError("bad_param", "引用回复要带 chat")
                if not sender.supports(chat, "quote"):
                    raise direct_send.DirectSendError("quote_unsupported", "当前发送方式做不了引用回复(要直发 + 微信 4.1.13)")
                kind, content = "quote", {"text": content, "local_id": int(quote)}
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "quote 必须是 local_id 整数"}), 400
        except direct_send.DirectSendError as e:
            return jsonify({"ok": False, "code": e.code, "error": e.message}), 400
    if body.get("sync"):
        try:
            res = (sender.send_text(to, content, chat_username=chat) if kind == "text"
                   else sender.send_quote(to, chat, content["local_id"], content["text"]) if kind == "quote"
                   else sender.send_image(to, path, chat_username=chat))
            return jsonify(res), (200 if res.get("ok") else 500)
        except Exception as e:  # noqa: BLE001
            return jsonify({"ok": False, "error": str(e)}), 500
    job_id, ahead = sendq.enqueue(kind, to, chat, content, path)
    return jsonify({"ok": True, "queued": True, "job": job_id, "ahead": ahead})


@app.get("/api/send/status")
def api_send_status():
    from core import sendq
    return jsonify(sendq.status(request.args.get("job", "")))


@app.post("/api/upload")
def api_upload():
    """接收前端上传的图片，落地到 work/uploads，返回本地路径供 /api/send 使用。"""
    if "file" not in request.files:
        return jsonify({"ok": False, "error": "无文件"}), 400
    f = request.files["file"]
    updir = os.path.join(config.WORK_DIR, "uploads")
    os.makedirs(updir, exist_ok=True)
    path = os.path.join(updir, f.filename)
    f.save(path)
    return jsonify({"ok": True, "path": path})


# ---------------- 静态前端 ----------------
@app.get("/")
def index():
    return send_from_directory(os.path.join(config.PROJECT_DIR, "static"), "index.html")


def main():
    config.ensure_dirs()
    from core import humanize
    humanize.configure(botmod.load_rules())   # 发送节奏按后台配置(总开关默认关=不限速)
    from core import img_capture
    img_capture.start()                   # 收图秒抢(外部 inotify,独立于机器人开关)
    from core import media_health
    media_health.start()                  # 发图管线卡死(status=5)自愈:自动重启微信恢复
    from core import recall_guard
    recall_guard.start()                  # 撤回防护:收到图/表情立刻拍快照;开了「取图」还会打开会话让微信下原图
    from core import moments
    moments.start_loop()
    from core import sender
    if isinstance(sender._adapter, sender.NativeContactAdapter) and sender._adapter.available:
        sessions.install_identity_probe(lambda: sender._adapter.ui.call('state')['signature'])
    t = threading.Thread(target=poller, daemon=True)
    t.start()
    # 机器人随后台自启（有 reply_ai 人设或规则时）
    try:
        if os.environ.get('WXBOT_BOT_AUTOSTART', '1') != '0':
            _start_bot()
            print("机器人已自启")
        else:
            # 容器常被设成 AUTOSTART=0，进程重启后监听是停的。默认仍自启；要停用再点停止。
            _start_bot()
            print("机器人已自启（忽略 WXBOT_BOT_AUTOSTART=0）")
    except Exception as e:  # noqa: BLE001
        print("机器人自启失败:", e)
    try:
        from core import schedule
        schedule.start_loop()             # 定时任务调度线程随后台自启
    except Exception as e:  # noqa: BLE001
        print("定时任务调度自启失败:", e)
    try:
        from core import voice_call
        voice_call.start_watcher()        # 自动接听(只在设置里打开时才截图检测)
    except Exception as e:  # noqa: BLE001
        print("来电检测自启失败:", e)
    try:
        _ensure_archiver()                # 图片高清存档线程随后台自启
    except Exception as e:  # noqa: BLE001
        print("图片存档自启失败:", e)
    bind = os.environ.get("WXBOT_BIND", "127.0.0.1")  # 容器内设 0.0.0.0，宿主默认只本地
    print(f"wxbot 后台启动： http://localhost:{config.PORT} (bind {bind})")
    app.run(host=bind, port=config.PORT, debug=False, threaded=True)


if __name__ == "__main__":
    main()
