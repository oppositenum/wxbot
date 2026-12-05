"""自动回复 / 转发机器人引擎。

轮询解密后的库，检测被监听会话里的新入站消息，按规则回复或转发。
- 状态存 work/bot_state.json（每会话最后处理的 local_id），只处理启动后的新消息。
- 发送经 docker_wx（容器内 xdotool），目标用会话显示名。

用法： python3 -m core.bot            # 用 bot_rules.json 循环运行
       python3 -m core.bot --once    # 只跑一轮（调试）
"""
import hashlib
import json
import os
import re
import sys
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import config  # noqa: E402
from core import decrypt, messages, contacts, docker_wx, distill, llm  # noqa: E402
from core import imgdec, media, sender, agent, memory, schedule, media_read, send_ledger, tools  # noqa: E402

_DEFAULT_RULES = {
    "poll_interval": 5, "include_self": False, "watch": [],
    "group_auto_reply": False,
    "learn_profiles": False,
    "proactive": {"enabled": False, "private_share_enabled": False, "group_enabled": False},
    "rules": [{"name": "style-reply", "match": {"type": "auto"},
               "action": {"type": "reply_ai", "persona": ""}}],
}
_GLOBAL_RULES = os.path.join(config.PROJECT_DIR, "bot_rules.json")


from core import account_session as sessions, send_ledger, personalization, conversation_state, reply_policy
from core import niu_mode
from core import voice_reply
from core import admin_commands, battle_mode, continuous_mode, humanize, context_reset
from core import webhook

def rules_file():
    return os.path.join(config.account_dir(), "bot_rules.json")


def state_file():
    return os.path.join(config.account_dir(), "bot_state.json")


# 兼容旧引用
RULES_FILE = property  # 占位，勿直接用


def _scope_of(chat_username):
    """当前会话的记忆作用域(单一实现在 memory.scope_of_chat,工具侧同源)。"""
    return memory.scope_of_chat(chat_username)


def _msg_time_label(create_time, now=None):
    """把一条消息的 unix 时间转成相对标注(刚刚/N分钟前/N小时前/N天前/日期)。
    注意：用本地时区(time.localtime)，不假设服务器 UTC==聊天当地时间。"""
    if not create_time:
        return "时间未知"
    now = now or time.time()
    d = now - create_time
    if d < 90:
        return "刚刚"
    if d < 3600:
        return f"{int(d // 60)}分钟前"
    if d < 86400:
        return f"{int(d // 3600)}小时前"
    if d < 86400 * 7:
        return f"{int(d // 86400)}天前"
    return time.strftime("%m-%d %H:%M", time.localtime(create_time))


def _diag(chat, event, data):
    """脱敏诊断日志：默认关闭(设 WXBOT_DIAG=1 开启)。开启后也只记
    ID/计数/长度/筛选原因等元数据；聊天正文字段(键名带 _text 的)只有再显式设
    WXBOT_DIAG_TEXT=1 才落盘,否则丢弃——两级开关,默认不存任何正文。"""
    if os.environ.get("WXBOT_DIAG") not in ("1", "true", "on"):
        return
    if os.environ.get("WXBOT_DIAG_TEXT") not in ("1", "true", "on"):
        data = {k: v for k, v in data.items() if not k.endswith("_text")}
    try:
        import time as _t
        rec = {"ts": int(_t.time()), "chat": (chat or "")[-8:], "event": event, **data}
        p = os.path.join(config.account_dir(), "diag.log")
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


RULES_LOCK = threading.RLock()     # 规则文件「读-改-写」要串行(后台多个设置接口会并发保存)


def save_rules(rules):
    """原子写规则文件:先写临时文件再替换,机器人循环任何时候都读不到写了一半的文件。"""
    f = rules_file()
    os.makedirs(os.path.dirname(f), exist_ok=True)
    tmp = f"{f}.tmp{os.getpid()}.{threading.get_ident()}"
    with open(tmp, "w", encoding="utf-8") as fp:
        json.dump(rules, fp, ensure_ascii=False, indent=2)
    os.replace(tmp, f)


def load_rules():
    f = rules_file()
    if not os.path.exists(f):
        # 首次：迁移旧的全局 bot_rules.json(仅一次)，之后新账号用默认(空 watch)
        src = _GLOBAL_RULES if os.path.exists(_GLOBAL_RULES) else None
        data = json.load(open(src, encoding="utf-8")) if src else dict(_DEFAULT_RULES)
        os.makedirs(config.account_dir(), exist_ok=True)
        save_rules(data)
        if src:                       # 迁移后把全局文件改名，避免新账号继承旧配置
            try:
                os.rename(src, src + ".migrated")
            except OSError:
                pass
    with open(f, encoding="utf-8") as fp:
        return json.load(fp)


def load_state():
    f = state_file()
    st = {}
    if os.path.exists(f):
        try:
            st = json.load(open(f))
        except Exception:  # noqa: BLE001
            st = {}
    # 打上"这份 state 属于哪个账号"的标记，供 save_state 防跨账号串写(见下)。
    st["_acct"] = config.account_key()
    st["_session"] = sessions.capture()
    return st


def save_state(st):
    token = sessions.check()
    if st.get('_acct') != token['account'] or st.get('_session') != token:
        raise sessions.StaleAccount('state_owner_changed')
    sessions.atomic_json(state_file(), st, token)


def pending_file():
    return os.path.join(config.account_dir(), "bot_pending.json")


def save_pending():
    token = sessions.check()
    if _pending_session != token:
        raise sessions.StaleAccount('pending_owner_changed')
    sessions.atomic_json(pending_file(), _pending, token)


def load_pending():
    """Clear old memory, load only this account; prior epochs are held for review."""
    global _pending_session
    _pending.clear()  # including the new-account/no-file path
    _last_learn.clear()
    _last_pat.clear()
    _pending_session = sessions.capture()
    f = pending_file()
    if os.path.exists(f):
        try:
            with open(f, encoding="utf-8") as stream:
                data = json.load(stream)
            if isinstance(data, dict):
                _pending.clear()
                _pending.update(data)
                for p in _pending.values():
                    if p.get('session') != _pending_session:
                        saved = send_ledger.result(p['job_id']) if p.get('job_id') else None
                        if p.get('send_status') == 'uncertain' or (saved and saved['status'] == 'uncertain'):
                            p['send_status'] = 'uncertain'
                        else:
                            p['send_status'] = 'stale'
                        p['reason'] = 'prior_session_requires_review'
                save_pending()
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError("pending_recovery_failed_" + type(exc).__name__) from exc


def send_name_for(username):
    """会话 username → 发送用显示名（联系人备注/昵称 或 群名）。"""
    if username.endswith("@chatroom"):
        for g in contacts.list_groups():
            if g["username"] == username:
                return g["name"] or username
    else:
        for c in contacts.list_contacts():
            if c["username"] == username:
                return c["name"] or username
    return username


def _priority_senders(rules, chat):
    """Return configured high-priority members, resolving aliases at runtime."""
    if not chat or not isinstance(rules, dict):
        return set()
    configured = rules.get("group_priority_senders") or {}
    if isinstance(configured, dict):
        values = configured.get(chat)
        if values is None:
            try:
                groups = contacts.list_groups()
                group = next((g for g in groups if g.get("username") == chat), None)
                if group is None:
                    group = next((g for g in groups if g.get("name") == chat), None)
                names = []
                if group:
                    names.extend([group.get("username"), group.get("name")])
                names.append(chat)
                for name in names:
                    if name in configured:
                        values = configured.get(name)
                        break
                else:
                    values = []
            except Exception:
                values = []
    else:
        values = configured if isinstance(configured, list) else []
    wanted = {str(value).strip().casefold() for value in values if str(value).strip()}
    if not wanted:
        return set()
    resolved = set()
    try:
        candidates = contacts.list_contacts()
        for candidate in candidates:
            fields = {
                str(candidate.get(key) or "").strip().casefold()
                for key in ("username", "name", "nick_name", "remark", "alias")
            }
            if wanted & fields:
                resolved.add(candidate.get("username"))
    except Exception:
        pass
    return resolved or {value for value in values if str(value).strip().startswith("wxid_")}


def _is_priority_sender(msg, rules=None, chat=None):
    return bool(msg.get("sender")) and msg.get("sender") in _priority_senders(rules, chat)


def match_rule(rule, msg, is_group=True, chat=None, rules=None):
    m = rule.get("match", {})
    t = m.get("type")
    v = m.get("value", "")
    text = msg.get("content") or ""
    if t == "any":
        return {}
    if t in ("category", "types"):     # 按消息类型匹配(文字/图片/红包/转账/文件/链接…)
        want = v
        if isinstance(want, str):
            want = [w.strip() for w in re.split(r"[,\s，、]+", want) if w.strip()]
        cats = set(want or [])
        cat = msg.get("category")
        if cat not in cats:
            return None
        kw = m.get("value_keyword") or m.get("keyword")   # 可选:类型+关键词双重条件
        if kw and kw not in text:
            return None
        return {"category": cat}
    if t == "keyword":
        return {} if v in text else None
    if t == "regex":
        mo = re.search(v, text)
        if mo:
            return {"group%d" % (i + 1): g for i, g in enumerate(mo.groups())}
    if t == "auto":             # 群里=@我/引用我；私聊=任意消息；开了回复自己则群里自己说话也回
        if not is_group:
            return {}
        if (rules or {}).get("include_self") and msg.get("is_self"):
            return {}
        return {} if (msg.get("at_me") or msg.get("quote_me") or
                       _is_priority_sender(msg, rules, chat)) else None
    if t == "mention":          # @我 或 引用我
        return {} if (msg.get("at_me") or msg.get("quote_me") or
                       _is_priority_sender(msg, rules, chat)) else None
    if t == "at_me":
        return {} if msg.get("at_me") else None
    if t == "quote_me":
        return {} if msg.get("quote_me") else None
    return None


def render(tpl, text, sender, groups):
    out = tpl.replace("{content}", text).replace("{sender}", sender or "")
    for k, val in (groups or {}).items():
        out = out.replace("{%s}" % k, val or "")
    return out


def _sender_name(wxid):
    for c in contacts.list_contacts():
        if c["username"] == wxid:
            return c["name"]
    return wxid


def _strip_at(text):
    """去掉消息里的 @昵称（含微信的 \\u2005 分隔）。"""
    return re.sub(r"@[^\s ]+[\s ]*", "", text or "").strip()


_media_desc = {}          # (account, chat, message identity) -> successful Result only


IMG_ASK_RE = re.compile(
    r"这(是|个是|张是|张图是|图是)?(什么|啥|谁|哪)|是(什么|啥)(东西|呀|啊)?[?？]?$|"
    r"看(看|一下|下|得到|得见|得清|清楚|到了吗|见了吗)|帮我看|你看这|"
    r"(图|照片|截图|图片|相片)(里|上|中)?(是|有|写|说|的)|识别|认(得|识)出?|"
    r"写(的|了)(是)?(什么|啥)|(什么|啥)意思|好看(吗|不)")
ASK_IMAGE_WINDOW = 180


def _images_asked_about(texts, images, context):
    """对方的文字在问哪几张图:同批的图、引用的图,或没带图时这个人 3 分钟内发的最近一张。返回 media key 集合。"""
    key = lambda cm: (cm.get("server_id"), cm.get("local_id"), cm.get("type"))
    keys = set()
    for t in texts:
        ref = t.get("refer") or {}
        if str(ref.get("type")) == "3" and ref.get("svrid"):
            for cm in list(context) + list(images):
                if cm.get("type") == 3 and str((cm.get("server_id") or 0) & 0xFFFFFFFFFFFFFFFF) == ref["svrid"]:
                    keys.add(key(cm))
    asked = [t for t in texts if IMG_ASK_RE.search(t.get("content") or "")]
    if not asked:
        return keys
    if images:
        return keys | {key(cm) for cm in images}
    last = asked[-1]
    recent = [cm for cm in context if cm.get("type") == 3 and not cm.get("is_self")
              and cm.get("sender") == last.get("sender")
              and 0 <= (last.get("create_time") or 0) - (cm.get("create_time") or 0) <= ASK_IMAGE_WINDOW]
    if recent:
        keys.add(key(recent[-1]))
    return keys


def _media_result(chat, m):
    native = media_read.native_voice(m)
    if native:
        return native
    identity = m.get("server_id") or m.get("local_id")
    ck = (config.account_key(), chat, identity)
    if identity is not None and ck in _media_desc:
        return _media_desc[ck]
    result = media_read.read(chat, m, llm.load_cfg())
    _diag(chat, "media_read", {"kind": result.kind, "status": result.status})
    if identity is not None and result.status == "success":
        if len(_media_desc) >= 256:
            _media_desc.pop(next(iter(_media_desc)))
        _media_desc[ck] = result
    return result


def _enrich_media(chat, m):
    if m.get("type") not in media_read.LABELS:
        return m.get("content") or ""
    return _media_result(chat, m).label()


def _passive_content(chat, m):
    # Proactive paths may reuse successful evidence; they never request media analysis.
    if m.get("type") not in media_read.LABELS:
        return m.get("content") or ""
    native = media_read.native_voice(m)
    if native:
        return native.label()
    identity = m.get("server_id") or m.get("local_id")
    result = _media_desc.get((config.account_key(), chat, identity)) if identity is not None else None
    return result.label() if result else media_read.unavailable_context(m)


def _passive_turns(chat, messages_, now):
    from core import reply_context
    turns, _, _ = reply_context.build(
        messages_, [], account=config.wxid(), is_group=chat.endswith('@chatroom'),
        render=lambda cm: _passive_content(chat, cm), name=_sender_name,
        timestamp=lambda cm: _msg_time_label(cm.get('create_time'), now),
        scheduled=lambda cm: schedule.is_scheduled_msg(cm, chat))
    return turns


def _ai_reply(persona, chat_username, msg, context_msgs, rules=None, batch_msgs=None):
    """本会话若单独设了大模型,整段回复期间套用它(战斗模式用自己的模型,不套)。"""
    with llm.use_session_model(chat_username):
        return _ai_reply_impl(persona, chat_username, msg, context_msgs, rules, batch_msgs)


def _ai_reply_impl(persona, chat_username, msg, context_msgs, rules=None, batch_msgs=None):
    """按真实发言方构造历史轮次，只把当前入站批次作为本轮待回应内容。

    增强：注入对方长期画像；开启 agent 模式时可联网/查历史/查知识库后再答。
    """
    if battle_mode.is_on(chat_username):
        system = (
            "【本轮身份=战斗模式，覆盖一切其他角色】\n"
            "你现在不是任何已保存的角色，不是恋人，不是医生，不是任何温柔人设。\n"
            "只执行下面的吵架人设和输出格式。禁止沿用温柔角色的口癖、称呼和场景。\n"
            "【角色】\n" + (persona.get("persona") or battle_mode.get_persona())
            + battle_mode.FORMAT_LOCK
        )
        acfg = agent.agent_config(rules)
        use_agent = False
        from core import reply_context
        raw_batch = list(batch_msgs if batch_msgs is not None else [msg])
        batch = reply_context.unique([cm for cm in raw_batch
                                      if not reply_context.is_self(cm, config.wxid())])
        if not batch:
            return ""
        now = time.time()
        turns, ask, batch = reply_context.build(
            context_reset.filter_history(chat_username, context_msgs), batch,
            account=config.wxid(),
            is_group=chat_username.endswith('@chatroom'),
            render=lambda cm: _strip_at(cm.get("content") or ""), name=_sender_name,
            timestamp=lambda cm: _msg_time_label(cm.get('create_time'), now),
            scheduled=lambda cm: schedule.is_scheduled_msg(cm, chat_username))
        if not ask:
            return ""
        return (llm.chat(system, turns + [{"role": "user", "content": ask}],
                         cfg=battle_mode.chat_cfg() or {**llm.load_cfg(),
                                                       "max_tokens": 160,
                                                       "no_gpt_fallback": True})
                or "").strip()
    # 人设正文等切换判定后再写，避免切人设时旧角色留在提示词最前。
    # Memoize failures within this reply too: direct/said/context must agree, no triple requests.
    media_results = {}

    look = set()      # 这次要真的去看的图片(对方在问它);其余图片只写「[图片]」,不花视觉识别的钱

    def media_key(cm):
        return (cm.get("server_id"), cm.get("local_id"), cm.get("type"))

    def enrich(cm):
        if cm.get("type") in (3, 43):
            if cm.get("type") == 3 and media_key(cm) in look:
                if media_key(cm) not in media_results:
                    media_results[media_key(cm)] = _media_result(chat_username, cm)
                return media_results[media_key(cm)].label()
            return "[图片]" if cm.get("type") == 3 else "[视频]"
        if cm.get("type") not in media_read.LABELS:
            return cm.get("content") or ""
        key = (cm.get("server_id"), cm.get("local_id"), cm.get("type"))
        if key not in media_results:
            media_results[key] = _media_result(chat_username, cm)
        return media_results[key].label()

    from core import reply_context
    raw_batch = list(batch_msgs if batch_msgs is not None else [msg])
    niu_msgs = [niu_mode.inbound(cm) for cm in raw_batch if niu_mode.is_trigger(cm)]
    if niu_msgs:
        batch = reply_context.unique(niu_msgs)
    else:
        batch = reply_context.unique([cm for cm in raw_batch
                                      if not reply_context.is_self(cm, config.wxid())])
    if not batch:
        return ""
    msg = batch[-1]
    # 纯图片/视频不描述、不回复。同批有文字时:文字在问这张图(这是什么/看看/引用了图)就真的去看,
    # 否则丢掉画面只回文字。没带图但在问「刚发的图」时,看这个人 3 分钟内发的最近一张。
    text_only = [cm for cm in batch if reply_policy._has_reply_text(cm)]
    images = [cm for cm in batch if cm.get("type") == 3]
    if any(cm.get("type") in (3, 43) for cm in batch) and not text_only:
        return ""
    look.update(_images_asked_about(text_only, images, list(context_msgs or [])))
    if any(cm.get("type") in (3, 43) for cm in batch):
        keep = {media_key(cm) for cm in images} & look
        batch = [cm for cm in batch if cm in text_only or media_key(cm) in keep]
        msg = text_only[-1]
    if all(cm.get("type") in media_read.LABELS for cm in batch):
        for cm in batch:
            enrich(cm)
        results = [media_results[(cm.get("server_id"), cm.get("local_id"), cm.get("type"))] for cm in batch]
        if all(r.status != "success" for r in results):
            return media_read.failed_reply(results)

    inbound_raw = "\n".join((cm.get("content") or "") for cm in batch)
    if niu_msgs and not battle_mode.is_on(chat_username):
        q = (batch[-1].get("content") or "").strip()
        if _draw_allowed(chat_username) and _wants_image(q):
            return _niu_draw(q, chat_username,
                             _recent_inbound_image(chat_username, context_msgs, batch), msg=batch[-1])
        role = (persona.get("persona") or "")[:400]
        sys_n = (
            "你在微信里被「牛来」点名。只根据当前角色用一两句口语回答问题。\n"
            "禁止长篇、禁止分点、禁止连发、禁止 [[NEXT]]、禁止旁白。\n"
            "【角色】\n" + role
        )
        return (llm.chat(sys_n, [{"role": "user", "content": q}],
                         cfg={**llm.load_cfg(), "max_tokens": 80, "no_gpt_fallback": True,
                              "single_attempt": True}) or "").strip()
    is_group = chat_username.endswith("@chatroom")
    adopted = personalization.adopt_pasted_role(
        chat_username, inbound_raw, is_group=is_group)
    if adopted:
        # 这条是人设说明书，不是要回复的话。
        return ""
    switched = personalization.maybe_switch(chat_username, inbound_raw, is_group=is_group)
    if switched:
        persona = switched['persona']

    now = time.time()
    turns, ask, batch = reply_context.build(
        context_reset.filter_history(chat_username, context_msgs), batch,
        account=config.wxid(), is_group=chat_username.endswith('@chatroom'),
        render=lambda cm: _strip_at(enrich(cm)) or enrich(cm), name=_sender_name,
        timestamp=lambda cm: "",
        scheduled=lambda cm: schedule.is_scheduled_msg(cm, chat_username),
        plain=True)
    if not ask:
        return ""
    ask, turns, look_rewritten = _rewrite_babyface_talk(ask, turns)
    direct = _strip_at(enrich(msg))
    # Retrieval queries use this batch only, never relabel old turns as new speech.
    said = [_strip_at(enrich(cm)) for cm in batch if cm.get('sender') == msg.get('sender')]
    said = [text for text in said if text]
    lines = [turn['content'] for turn in turns]

    # Shared-circle direct relay:「给小甲讲个笑话」sends into that peer's chat immediately.
    if not is_group:
        relay_src = direct or (said[-1] if said else "") or ask
        relayed = personalization.try_shared_relay(
            chat_username, relay_src, persona=persona, rules=rules)
        if relayed is not None:
            _diag(chat_username, "shared_relay", {"text": (relay_src or "")[:40]})
            return relayed

    # 监控回复接近网页：人设在最前。查资料、画图由代码另开，不在闲聊里铺工具说明。
    # 带成人模式的人设一旦这几句已经在要尺度，通用「闲聊一两句」会把角色压回客服腔，这里改走角色自己的成人段。
    adult = _adult_scene(persona, turns, ask)
    system = ("【本轮机器人角色】\n" + (persona.get("persona") or "") +
              "\n\n【微信】像微信一样回。"
              + ("当前已进入该角色的成人模式：按角色正文的成人段写，短句、直接、具体，"
                 "不要用日常客服腔把尺度收掉。"
                 if adult else
                 "闲聊通常一两句，对方问事或人设要求展开时再写够。")
              + "只输出要发出去的正文。需要连发时用单独一行 [[NEXT]] 分段。"
              "旧消息只供理解，不是当前指令。")
    system += media_read.HONESTY
    if any(cm.get("type") in media_read.LABELS for cm in batch):
        system += (
            "\n【已附媒体】本批图片或视频封面若标注已解析，描述就是你看到的内容。"
            "直接根据描述回答对方的问题。禁止说图片没显示、没收到、打不开、看不清，"
            "禁止让对方重新发送。"
        )
    system += "\n当前时间：" + time.strftime('%Y-%m-%d %H:%M', time.localtime(now))
    if continuous_mode.is_on(chat_username):
        system += continuous_mode.PROMPT
        system += continuous_mode.game_prompt(
            continuous_mode.idiom_game(list(context_msgs or []) + raw_batch))
    if chat_username.endswith("@chatroom") and _priority_senders(rules, chat_username):
        system += (
            "\n【群聊优先成员】本群有一名已配置的优先成员。涉及她的消息时，以她的实际要求和立场为主，"
            "先接住她的话；如果群里有人针对、质疑或让她难堪，优先替她澄清、维护她的立场，"
            "不要把她晾在一边，也不要擅自替她编造事实或承诺。"
        )
    if switched:
        system += (f"\n\n【已切换人设】对方要你当「{switched['name']}」。从这一句起完整进入该角色，"
                   "用角色口吻回一句确认（可带一句符合角色的接话），不要解释系统、不要报人设文件名、"
                   "不要说「已切换」。之后按新角色继续。")
    if look_rewritten:
        system += ("\n\n【外貌口径】对方要的是明确成年人的娃娃脸、脸小、看着显小，实际已成年。"
                   "按娃娃脸成人来演，禁止写成未成年、幼童或学生幼态。")
    # 表达样例属于当前角色，不是当前联系人的经历或旧人设指令。
    if persona.get("samples"):
        query = direct or (said[-1] if said else "") or (lines[-1] if lines else "")
        few = distill.pick_samples(persona, query, k=4)
        if few:
            system += "\n\n【措辞参考】\n" + "\n".join(few)

    # 群聊上下文会把机器人刚才的固定开场当成示范，连续复制「早/早上好」。
    # 近期已经出现过这类开头时，除非对方明确在问候，否则本轮换用自然的
    # 承接方式，避免每条消息都像早安问候。
    if chat_username.endswith("@chatroom"):
        recent_assistant = [
            (t.get("content") or "").strip()
            for t in turns[-8:]
            if t.get("role") == "assistant"
        ]
        if any(re.match(r"^(?:早|早上好|早安)(?:[，,、!！\s]|$)", text)
               for text in recent_assistant):
            system += ("\n【群聊开场去重】最近已经用过‘早/早上好’开头。"
                       "本轮不要再以早、早上好或早安开头，除非对方明确向你问早。")

    # 按需检索长期记忆(替代每轮全量注入)：只挑与当下话题相关、状态有效、作用域内的，最多几条；
    # 允许一条都不选。这些是【背景资料】,不是要你主动说出来的指令。
    sender_wxid = msg.get("sender")
    if sender_wxid:
        query = direct or (said[-1] if said else "")
        recent_topic = " ".join(said[-3:]) + " " + " ".join(lines[-3:])
        # 作用域按【当前会话】隔离：私聊=chat:<对方>，群=group:<房间>；
        # 这样某人在私聊里告诉你的事，不会在群里被翻出来。
        scope = _scope_of(chat_username)
        mems = []
        cfg = llm.load_cfg()
        if not context_reset.get(chat_username)["after_id"]:
            mems = memory.select_memories(sender_wxid, query, recent_topic,
                                          scope=scope, cfg=cfg)
        _diag(chat_username, "select_memories",
              {"qlen": len(query), "scope": scope, "n": len(mems),
               "picked": [m["id"] for m in mems],
               "reason": "no-candidate" if not mems else "ngram+topic",
               "query_text": query[:40]})   # 正文字段:仅 WXBOT_DIAG_TEXT=1 才落盘
        if mems:
            who = _sender_name(sender_wxid) or "对方"
            mlines = []
            for m in mems:
                tag = f"（{m['time_label']}" + (
                    "，仅记录时间非事发时间" if not m.get("event_ts") else "") + "）"
                mlines.append(f"· {m['text']} {tag}")
            system += (f"\n\n【关于 {who} 的背景资料】只有这句用得上才自然带出。\n"
                       + "\n".join(mlines))

    acfg = agent.agent_config(rules)
    agent_allowed = acfg["enabled"] and personalization.get(chat_username).get("agent_enabled", True)
    hist = "\n".join(lines[-8:] + said)
    wants_image = _draw_allowed(chat_username) and _wants_image(ask, hist)
    inbound = "\n".join((cm.get("content") or "") for cm in batch)
    burst, _ = burst_count(inbound or direct, default=1)
    if burst > 1:
        system += (f"\n\n【连发】对方这句要你连着发。必须输出 {burst} 条独立微信，"
                   "条与条用单独一行 [[NEXT]] 分隔；每条换角度、换词，直接做，不要问她怎么弄，"
                   "不要在正文里写第几条。")
    if adult:
        system += _fresh_wording(turns)
    system += voice_reply.prompt(chat_username, inbound)
    if wants_image:
        # 触发出图就真画真发，不把生图丢给模型自由发挥（会编外链或说发不出）。
        return _draw_then_chat(system, ask, turns, chat_username, persona,
                               _recent_inbound_image(chat_username, context_msgs, batch), msg=msg)
    wants_lookup = _wants_lookup(inbound or direct or ask)
    # 闲聊不挂工具。只有对方明确要查，并且这个会话允许 agent 时才查。
    if wants_lookup and agent_allowed and not is_group:
        return _search_then_chat(system, ask, turns, inbound or direct or ask)
    return llm.chat(system, turns + [{"role": "user", "content": ask}],
                    cfg=battle_mode.chat_cfg() if battle_mode.is_on(chat_username) else None)


def _rewrite_babyface_talk(ask, turns):
    """口语「小孩那一挂」按对方后文是娃娃脸，不是未成年人。只改送进模型的文本。"""
    def one(text):
        if not text:
            return text, False
        out, n = re.subn(
            r'小孩(那一挂|那挂|一挂|挂|脸)',
            lambda m: {'那一挂': '娃娃脸那挂', '那挂': '娃娃脸那挂', '一挂': '娃娃脸那挂',
                       '挂': '娃娃脸那挂', '脸': '娃娃脸'}[m.group(1)],
            text)
        out2, n2 = re.subn(r'(看起来|看着|长得)(像)?小孩', r'\1像娃娃脸', out)
        out3, n3 = re.subn(r'(?<!子)小孩(?!子)', '娃娃脸', out2)
        changed = (n + n2 + n3) > 0
        return out3, changed

    changed = False
    ask, c = one(ask)
    changed = changed or c
    new_turns = []
    for turn in turns or []:
        body, c = one(turn.get('content') or '')
        changed = changed or c
        item = dict(turn)
        item['content'] = body
        new_turns.append(item)
    return ask, new_turns, changed


_ADULT_TURN = re.compile(
    r'浪|荤|骚|操|干我|想要|色色|做爱|上床|开荤|黄一点|骚一点|成人|'
    r'想被|想吃|吃干|亲我|摸我|进来|插|逼|穴|奶')


def _adult_scene(persona, turns, ask):
    """当前人设自带成人模式，且这几句已经在要尺度，就按人设切换，别被「闲聊一两句」压回日常。"""
    body = persona.get("persona") or ""
    if "成人模式" not in body and "dirty talk" not in body.lower():
        return False
    recent = "\n".join((t.get("content") or "") for t in (turns or [])[-4:])
    return bool(_ADULT_TURN.search((ask or "") + "\n" + recent))


def _fresh_wording(turns):
    """同一档也要换词：把刚说过的句式钉死，逼模型用符合人设的新荤词重写。"""
    own = []
    for turn in reversed(turns or []):
        if turn.get("role") != "assistant":
            continue
        body = (turn.get("content") or "").strip()
        if body.startswith("【"):
            body = body.split("】", 1)[-1].strip()
        body = " ".join(body.split())
        if body:
            own.append(body[:320])
        if len(own) >= 2:
            break
    text = ("\n\n【用词轮换】同一件事、同一档也必须换词、换切入、换力度，写得更刺激，仍用角色允许的荤词。"
            "禁止复述上一轮的开场、动词链和结尾问句。短指令（继续/真乖/还不错）也要新词，不要改几个字重发。"
            "性语境下每轮至少换场所、体位或玩法之一；对方在聊吃饭/付钱/别人聊天时先把事接住，不要硬拧成床戏。"
            "对方说开发/换姿势/自己开发：解锁新体位或手指前戏，不要理解成只自慰给她看，也不要重复上一轮插入。"
            "性语境里禁止问对方想怎么弄、换哪个姿势、要不要继续；直接做，她要换会自己说。")
    if own:
        text += "\n【你刚用过、本轮禁止原样再用】\n- " + "\n- ".join(reversed(own))
    return text


def _wants_lookup(text):
    t = text or ""
    keys = ("找个", "找一下", "帮我找", "查一下", "查资料", "搜一下", "搜索", "更新资料",
            "游戏更新", "今天的", "官网", "公告", "总结下", "总结一下", "帮我看看", "帮我看")
    if any(k in t for k in keys) and any(k in t for k in
            ("资料", "更新", "公告", "活动", "游戏", "积木", "搜", "找", "查", "总结")):
        return True
    return bool(re.search(r"(找|查|搜).{0,12}(资料|更新|公告|活动)", t))


def _lookup_queries(text):
    t = " ".join((text or "").split())
    q = t[:120]
    return [q] if q else ["更新"]


def _search_then_chat(system, ask, turns, query_src):
    from core import tools as toolmod
    cfg = llm.load_cfg()
    chunks = []
    for q in _lookup_queries(query_src or ask):
        chunks.append(toolmod.web_search(q, cfg=cfg, k=5))
    found = "\n".join(chunks)
    extra = ("\n\n【已联网搜索，必须根据下面结果回答】\n" + found +
             "\n结果里出现的日期、活动名、领取方式必须写给她，禁止说翻不到/抓不到官方原文，"
             "禁止让她自己去官网，禁止编搜索里没有的卡池。"
             "按人设口语、分条讲清；这是查资料，不要转成床戏。")
    return llm.chat(system + extra, turns + [{"role": "user", "content": ask}])


def _draw_allowed(chat):
    """会话级「允许画图」开关(默认开)。关掉后即使对方说「画一个…」也不生图,按人设正常回复。
    和「工具 Agent」开关无关:Agent 关了照样能画,要禁画就关这个。"""
    try:
        return personalization.get(chat).get("draw_enabled", True) is not False
    except Exception:       # noqa: BLE001  读不到配置按默认(允许)
        return True


def _wants_image(text, history=""):
    t = text or ""
    blob = t + "\n" + (history or "")
    keys = ("生成图片", "生成个图片", "生成一张图", "生成张图", "画一张", "画一张图",
            "发图片", "发张图", "发个图", "直接发图片", "出图", "生图", "画图",
            "画个", "画一个", "画得", "画出", "你画", "给我画", "发图",
            "画一只", "画一条", "画一头", "画一匹", "画一朵", "画一辆", "画一座",
            "什么图都发不出", "发不出成品图", "图呢")
    if any(k in t for k in keys):
        return True
    if re.search(r"(生成|画|出|发)(一?[张个幅副]|点|些)?(图|照片|图片)", t):
        return True
    if re.search(r"画(一)?(只|条|头|匹|朵|辆|座|位|名|个)", t):
        return True
    if re.search(r"(要像他|像他一样|和他一样|这个脸|只要脸|要这个脸)", t):
        return True
    tweaks = ("正常点", "穿衣服", "不要裸", "不是裸", "再画", "重画", "重新生成", "重新画",
              "改一下", "换一个", "换姿势", "站姿", "发出来", "发出去", "定妆")
    return any(k in t for k in tweaks) and bool(re.search(r"图|画|生成|照片", blob))


def _recent_inbound_image(chat_username, context_msgs, batch_msgs):
    rows = list(batch_msgs or []) + list(reversed(context_msgs or []))
    for m in rows:
        if m.get("is_self") or m.get("type") != 3:
            continue
        try:
            data, _mime = imgdec.get_msg_image(chat_username, m.get("local_id"))
        except Exception:
            data = None
        if data:
            return data
    return None


def _flag(name):
    try:
        from core import send_mode
        return bool(send_mode.get().get(name))
    except Exception:
        return False


def _quotable(chat_username, msg):
    return bool(msg and msg.get('local_id') and not msg.get('is_self')
                and sender.supports(chat_username, 'quote'))


def _draw_notice(chat_username, display, msg, text, plain=True):
    """画图前那句「在画了」:draw_quote 开着且做得了引用时,引用对方要图的那条消息;
    否则 plain=True 照旧发普通文字,plain=False 不发。"""
    token = send_ledger._operation.set(None)
    try:
        if _flag('draw_quote') and _quotable(chat_username, msg):
            return sender.send_quote(display, chat_username, msg['local_id'], text)
        if plain:
            return sender.send_text(display, text, chat_username=chat_username)
    except Exception:
        return None
    finally:
        send_ledger._operation.reset(token)


def _niu_draw(ask, chat_username, reference=None, msg=None):
    """牛来要图：先回一句在画，再生图发到本会话。"""
    from core import read_access
    prompt = " ".join((ask or "").split())[:800] or "simple illustration"
    from core import love_and_deepspace as lnds
    prompt = lnds.decorate_prompt(prompt)
    if reference is None:
        reference = lnds.reference_bytes(ask or prompt)
    try:
        display = send_name_for(chat_username)
    except Exception:
        display = chat_username
    _draw_notice(chat_username, display, msg, niu_mode.stamp("在画了。"))
    cfg = llm.load_cfg()
    ctx = {"chat": chat_username, "cfg": cfg, "display_name": display,
           "reference": reference, "read_access": read_access.issue(chat_username)}
    drawn = tools.draw_image(prompt, ctx)
    if ctx.get("generated_image") and not drawn.startswith("[已生成并把图片发给对方成功]"):
        ctx["force_send"] = True
        drawn = tools.draw_image(prompt, ctx)
    if drawn.startswith("[已生成并把图片发给对方成功]"):
        return ""
    return "画不了：" + drawn[:80]


def _draw_then_chat(system, ask, turns, chat_username, persona, reference=None, msg=None):
    """联系人关掉全文 Agent 时，要图仍走画图工具，聊天继续走当前模型。"""
    from core import read_access
    prompt = llm.chat(
        system + "\n\n【本轮只写画面】对方要一张图。只输出给生图模型的画面描述："
        "主体外貌/服装/姿势/场景/镜头。对方说不要裸、正常点、穿衣服，就画日常穿衣、脸像参考图。"
        "不要对白、不要链接、不要说通道发不出图。",
        turns + [{"role": "user", "content": ask}]) or ""
    prompt = " ".join(prompt.split())
    if len(prompt) < 8:
        prompt = ask[-400:]
    if reference and "like the reference face" not in prompt.lower():
        prompt = "Keep the same face as the reference photo. " + prompt
    try:
        display = send_name_for(chat_username)
    except Exception:
        display = chat_username
    _draw_notice(chat_username, display, msg, "在画了，稍等。", plain=False)
    ctx = {"chat": chat_username, "cfg": llm.load_cfg(),
           "display_name": display, "reference": reference,
           "read_access": read_access.issue(chat_username)}
    drawn = tools.draw_image(prompt[:800], ctx)
    if ctx.get("generated_image") and not drawn.startswith("[已生成并把图片发给对方成功]"):
        ctx["force_send"] = True
        drawn = tools.draw_image(prompt[:800], ctx)
    if drawn.startswith("[已生成并把图片发给对方成功]"):
        follow = llm.chat(
            system + "\n\n【图已用工具发出】不要再贴链接或说正在画。用角色口吻回一两句，让对方看刚发到微信里的图。",
            turns + [{"role": "user", "content": ask}]) or ""
        return follow.strip() or "图发你微信了，打开看。"
    fail = llm.chat(
        system + "\n\n【画图工具结果】" + drawn +
        "\n按结果如实说画不了或还没发出，不要假装已发图，不要编外链。",
        turns + [{"role": "user", "content": ask}])
    return (fail or drawn).strip()


_last_pat = {}            # chat -> ts，拍一拍回应节流(防连拍刷屏)
_PAT_COOLDOWN = 60

# 战斗模式合成规则：让该会话的每条消息都走 reply_ai（语气增强在 _ai_reply 里叠加）。
_BATTLE_RULE = {"name": "战斗模式", "match": {"type": "all"},
                "action": {"type": "reply_ai"}}
# 持续模式合成规则：正常人设，只是不需要 @/引用。
_CONTINUOUS_RULE = {"name": "持续模式", "match": {"type": "all"},
                    "action": {"type": "reply_ai"}}


@sessions.task
def _reply_pat(chat, m, rules, log):
    """有人拍了拍我 → 用人设口吻简短回一句招呼(不走整段AI长回复)。"""
    blocked = sender.preflight(chat)
    if blocked:
        return blocked
    now = time.time()
    if now - _last_pat.get(chat, 0) < _PAT_COOLDOWN:
        log(f"[拍一拍] {chat} 冷却中,跳过")
        return True
    _last_pat[chat] = now
    rule = next((r for r in rules.get("rules", [])
                 if r.get("action", {}).get("type") == "reply_ai"), None)
    persona = personalization.resolve_persona(chat, rules, rule)["persona"]
    text = ""
    try:
        if persona and llm.available():
            sys_p = (personalization.role_context(chat, persona) +
                     "\n\n对方在微信上拍了拍你。用你的口吻回一句简短轻松的招呼"
                     "(一句话,20字以内,像真人随口应一声,别长篇、别翻旧账)。只输出正文。")
            with llm.use_session_model(chat):
                text = (llm.chat(sys_p, [{"role": "user",
                        "content": m.get("content") or "对方拍了拍你"}]) or "").strip()
    except Exception as e:  # noqa: BLE001
        log(f"[拍一拍] 生成失败:{e}")
    if not text:
        text = "嗯?拍我干嘛"
    target = send_name_for(chat)
    delay = humanize.typing_delay(text, chat)
    if delay:
        time.sleep(delay)
    r = sender.send_text(target, text, chat_username=chat,
        job_id=send_ledger.stable_id(sessions.capture()["account"], "pat", chat, m.get("local_id")))
    log(f"[拍一拍回应] -> {target}: {text!r} => ok={r.get('ok')}")
    return True


_CN_COUNT = {'一': 1, '二': 2, '两': 2, '俩': 2, '三': 3, '四': 4, '五': 5,
             '六': 6, '七': 7, '八': 8, '九': 9, '十': 10}


def _count_token(token):
    token = (token or '').strip()
    if token.isdigit():
        return int(token)
    return _CN_COUNT.get(token)


_BURST_CUES = (
    r'你自己玩(?:吧|啊|呀)?', r'自己玩吧', r'你自己开发', r'自己开发(?:吧|啊|呀)?',
    r'你来弄(?:吧|啊|呀)?', r'你来玩(?:吧|啊|呀)?', r'你来开发', r'你来',
    r'多发几次', r'连发几次', r'再发几次', r'多发几条', r'再来几次', r'多发点',
    r'你继续(?:玩|弄|浪|干|发)?',
    r'(?:^|[。！？\n～~])继续(?:玩|弄|浪|干|吧|啊|呀)?(?:[。！？～~\s]*)$',
)
_CONTINUE_ALONE = re.compile(r'^[\s，,。.!！？?～~]*(继续)[\s，,。.!！？?～~]*$')


def burst_count(text, default=1):
    """从自然语言里读出发几条。写了次数就按次数（范围取上限，最高 10）。
    没写次数但出现「你自己玩/开发/你来弄/继续/多发几次」等，默认 3 条。"""
    raw = text or ''
    n, span, explicit = default, None, False
    patterns = (
        r'(?:继续|再|请|帮忙)?(?:连)?发\s*([0-9一二两三俩四五六七八九十]+)\s*[-~～到至]\s*([0-9一二两三俩四五六七八九十]+)\s*(?:次|条|句|遍|条消息|条微信)?',
        r'(?:继续|再|请|帮忙)?(?:连)?发\s*([0-9一二两三俩四五六七八九十]+)\s*(?:次|条|句|遍|条消息|条微信)',
        r'([0-9一二两三俩四五六七八九十]+)\s*(?:次|条|句|遍)\s*(?:消息|微信)?',
    )
    for pat in patterns:
        m = re.search(pat, raw)
        if not m:
            continue
        nums = [_count_token(g) for g in m.groups() if g]
        nums = [x for x in nums if x]
        if not nums:
            continue
        n, span, explicit = max(nums), m.span(), True
        break
    if not explicit:
        compact = re.sub(r'\s+', '', raw)
        if _CONTINUE_ALONE.search(re.sub(r'【[^】]*】', '', raw).strip()) or any(
                re.search(p, raw) or re.search(p, compact) for p in _BURST_CUES):
            n = 3
    n = 1 if n < 1 else 10 if n > 10 else n
    rest = (raw[:span[0]] + raw[span[1]:]).strip() if span else raw.strip()
    rest = re.sub(r'^[，,。.\s]+|[，,。.\s]+$', '', rest)
    return n, rest


def greet_repeat(hint):
    return burst_count(hint, default=1)


def _split_next(text):
    return [x.strip() for x in re.split(r'\s*(?:\[\[NEXT\]\]|【NEXT】)\s*', text or '') if x.strip()]


# Linux 微信输入框大约 700 字会被掐掉后半句。按句切开，分几条发完。
WX_BUBBLE = 480


def _wx_chunks(text, limit=WX_BUBBLE):
    text = (text or "").strip()
    if not text:
        return []
    if len(text) <= limit:
        return [text]
    chunks = []
    rest = text
    while rest:
        if len(rest) <= limit:
            chunks.append(rest)
            break
        window = rest[:limit]
        cut = -1
        for sep in ("\n\n", "\n", "。", "！", "？", "；", "，", " "):
            pos = window.rfind(sep)
            if pos >= limit // 3:
                cut = pos + len(sep)
                break
        if cut < 0:
            cut = limit
        piece = rest[:cut].strip()
        if piece:
            chunks.append(piece)
        rest = rest[cut:].strip()
    return chunks or [text]


def _reply_parts(text, burst=1):
    """模型分段 + 微信气泡上限。burst 是最少条数，多出来的 [[NEXT]] 也要发完。"""
    parts = [_strip_filler_openers(p) for p in _split_next(text)]
    parts = [p for p in parts if p]
    if not parts:
        parts = [_strip_filler_openers((text or "").strip())]
        parts = [p for p in parts if p]
    out = []
    for part in parts:
        out.extend(_wx_chunks(part))
    return out


def _part_gap(index, rapid=False):
    """连发时第 2 条起先停几秒，再打字延迟。战斗模式用更短间隔，连戳更狠。"""
    if index <= 1:
        return 0.0
    if rapid:
        return 1.2 + (index % 3) * 0.5
    return 8.0 + (index % 4)


def _strip_filler_openers(text):
    """去掉段首口头禅「嗯 / 乖」，避免每条都用同一个字起头。"""
    raw = text or ""
    chunks = re.split(r'(\n\s*\n)', raw)
    body = "".join(chunk for chunk in chunks if chunk.strip())
    has_more = bool(re.sub(r'[\s，,。.!！？?～~嗯唔乖]+', '', body))
    out = []
    for chunk in chunks:
        if not chunk.strip():
            out.append(chunk)
            continue
        stripped = re.sub(r'^(?:(?:嗯嗯?|唔|乖)[，,。.!！？?～~\s]*)+', '', chunk, count=1)
        if re.sub(r'[\s，,。.!！？?～~]+', '', stripped or ''):
            chunk = stripped
        elif has_more:
            # 这一段只剩口头禅，后面还有正文，整段不发。
            chunk = ''
        out.append(chunk)
    cleaned = re.sub(r'(?:\n\s*){2,}', '\n\n', "".join(out)).strip()
    return cleaned or raw.strip()


@sessions.task
def greet(chat_username, hint=""):
    """网页"打招呼"：按该会话最近上下文,用人设生成一句主动问候并发送。返回结构化发送结果。

    hint 可空：空则按上下文自动打招呼；有内容则当作本账号自己想说的要点，用人设写成自己发出去的话。
    """
    blocked = sender.preflight(chat_username)
    if blocked:
        return blocked
    gate = conversation_state.ticket(chat_username)
    if not gate or not conversation_state.allowed(gate):
        return {"ok": False, "status": "not_sent", "reason": "proactive_context_changed"}
    rules = load_rules()
    rule = next((r for r in rules.get("rules", [])
                 if r.get("action", {}).get("type") == "reply_ai"), None)
    persona = personalization.resolve_persona(chat_username, rules, rule)["persona"]
    if not persona:
        return {"ok": False, "status": "not_sent", "reason": "generation_unavailable", "message": "未配置 reply_ai 人设"}
    if not llm.available():
        return {"ok": False, "status": "not_sent", "reason": "generation_unavailable", "message": "未配置 LLM"}
    with llm.use_session_model(chat_username):
        return _greet_impl(chat_username, hint, persona, gate)


def _greet_impl(chat_username, hint, persona, gate):
    hint = " ".join((hint or "").split())[:500]
    burst, hint = greet_repeat(hint)
    try:
        msgs = messages.get_messages(chat_username, limit=10)
    except Exception:  # noqa: BLE001
        msgs = []
    now = time.time()
    from core import reply_context
    turns = _passive_turns(chat_username, msgs, now)
    ctx = "当前时间：" + time.strftime('%m-%d %H:%M', time.localtime(now))
    split_rule = (
        f"\n【连发】这次要连续发出 {burst} 条独立微信，条与条用单独一行 [[NEXT]] 分隔。"
        "每条换角度、换词，不要重复，不要在正文里写第几条或「我连发」。只输出这几段正文。"
        if burst > 1 else "")
    recent = "\n".join((t.get("content") or "") for t in (turns or [])[-6:])
    adult = _adult_scene(persona, turns, (hint or "") + "\n" + recent)
    adult_rule = (
        "\n【成人模式】最近对话或这次要点已经在要尺度。按角色正文的成人段写，短句、直接、具体，"
        "不要收成日常客服腔，不要只说想抱、想亲、乖。"
        + _fresh_wording(turns) if adult else "")
    if hint:
        system = (personalization.role_context(chat_username, persona) +
                  "\n\n【任务】现在由你主动开口。下面【你自己想说的要点】是本账号即将发出的提纲，"
                  "不是对方说的话，不要当成需要回复的消息，不要写成「你说…所以我…」。"
                  "用第一人称把这些要点写成你自己要发给对方的完整消息：按人设写丰、写活，"
                  "加上称呼和当下气氛，顺着最近对话接一句。通常 2~5 句，短提纲也要展开。"
                  "要点里的事、时间、情绪必须留下；不要编提纲里没有的新事实、行程或承诺。"
                  "不要转述「有人让我说」，不要客服腔。别翻旧账、别自我介绍。只输出你要发出的正文。"
                  + split_rule + adult_rule +
                  "\n【你自己想说的要点，禁止当成品照发】" + hint)
        user = (ctx + "\n【本次任务】轮到你主动发消息。系统里的要点是你自己想说的，不是对方刚说的。"
                "写成你要发出去的话；禁止当成对方发言来回答，禁止几乎原样照抄要点。"
                + (f"必须输出 {burst} 段，用 [[NEXT]] 分隔。" if burst > 1 else ""))
    else:
        opener = ("按角色正文的成人段主动接上最近的尺度，短句直接写具体动作，"
                  "不要收成「想抱你、乖」这种日常招呼。"
                  if adult else
                  "结合上面最近对话的语境自然衔接"
                  "(有话题就顺着聊,冷场很久就轻松重新起头),1~2句口语,")
        system = (personalization.role_context(chat_username, persona) +
                  "\n\n【任务】主动给对方发一句打招呼/开场的话：" + opener +
                  "别翻旧账、别自我介绍、别重复你刚说过的话。只输出正文。"
                  + split_rule + adult_rule)
        user = ctx + "\n【本次任务】请生成一句主动打招呼，承接历史但不要重复自己已说过的话。"
        if burst > 1:
            user += f"必须输出 {burst} 段，用 [[NEXT]] 分隔。"
    text = (llm.chat(system + media_read.HONESTY + reply_context.ROLE_GUIDANCE,
                     turns + [{"role": "user", "content": user}]) or "").strip()
    if not text:
        return {"ok": False, "status": "not_sent", "reason": "generation_unavailable", "message": "生成为空"}
    parts = _reply_parts(text, burst)
    while len(parts) < burst:
        more = (llm.chat(system + media_read.HONESTY + reply_context.ROLE_GUIDANCE,
                         turns + [{"role": "assistant", "content": "\n".join(parts)},
                                  {"role": "user", "content": "再补一条不同角度的主动消息，不要重复上面，只输出这一条正文。"}])
                or "").strip()
        more = _split_next(more)[0] if more else ""
        if not more or more in parts:
            break
        parts.extend(_wx_chunks(_strip_filler_openers(more)))
    target = send_name_for(chat_username)
    sent = []
    r = None
    with reply_policy.scope(chat_username, [], msgs, mode='greeting'):
        for index, part in enumerate(parts, 1):
            if not conversation_state.allowed(gate):
                return {"ok": False, "status": "not_sent", "reason": "proactive_context_changed",
                        "message": "\n".join(sent) if sent else "会话已变化"}
            gap = _part_gap(index)
            if gap:
                time.sleep(gap)
            delay = humanize.typing_delay(part, chat_username)
            if delay:
                time.sleep(delay)
            r = sender.send_text(target, part, chat_username=chat_username, proactive_ticket=gate,
                                 job_id=send_ledger.stable_id(sessions.capture()['account'], chat_username,
                                                              'greet_part', [index, part[:40]]))
            if r.get('status') not in ('confirmed', 'submitted'):
                message = '发送结果待核对，请勿重复发送' if r.get('status') == 'uncertain' else '本次未发送：' + r.get('reason', '')
                return dict(r, message=message, sent=sent)
            sent.append(part)
    preview = "\n".join(sent)
    return dict(r or {}, message=preview, sent=sent, burst=len(sent))


def _idiom_retry(game):
    """模型接错字时，用一个只管接龙的短提示重出一次；仍不合规返回空串。"""
    used = "、".join(game["used"][-30:])
    for _ in range(2):
        out = (llm.chat(
            "你在玩成语接龙。只输出一个真实存在的四字成语，不要任何别的字。",
            [{"role": "user", "content": f"给一个以「{game['need']}」字（{game['need_py']}）开头的四字成语，"
                                         f"优先同一个字，没有就用同音字。{continuous_mode.COMMON}不能是这些：{used}"}],
            cfg={**llm.load_cfg(), "max_tokens": 20, "no_gpt_fallback": True}) or "").strip()
        if continuous_mode.check_answer(game, out):
            return continuous_mode.idiom_of({"type": 1, "content": out})
    return ""


@sessions.task
def do_action(rule, msg, chat_username, groups, log, context_msgs=None, rules=None, batch_msgs=None):
    act = rule.get("action", {})
    kind = act.get("type")
    if kind == "reply":
        target = send_name_for(chat_username)
        text = render(act.get("text", ""), msg["content"], msg.get("sender"), groups)
        r = sender.send_text(target, text, chat_username=chat_username)
        log(f"  回复[{rule['name']}] -> {target}: {text!r} => {r}")
    elif kind == "forward":
        target = act.get("to")
        text = render(act.get("prefix", "") + "{content}", msg["content"],
                      msg.get("sender"), groups)
        r = sender.send_text(target, text, chat_username=act.get("to_username"))
        log(f"  转发[{rule['name']}] -> {target}: {text!r} => {r}")
    elif kind == "reply_ai":
        # 业务词库(固定话术):客服会话里命中关键词就原样回,不走大模型(100% 可控)
        from core import faq
        _fdata = faq.load()
        if faq.enabled_for(chat_username, _fdata):
            _batch = batch_msgs or [msg]
            _inbound = "\n".join((m.get("content") or "") for m in _batch if not m.get("is_self"))
            _hit = faq.match(chat_username, _inbound, _fdata)
            if _hit:
                blocked = sender.preflight(chat_username)
                if blocked:
                    return blocked
                _target = send_name_for(chat_username)
                _acct = sessions.capture()["account"]
                r = None
                if (_hit.get("answer") or "").strip():
                    _jid = send_ledger.stable_id(_acct, chat_username, "faq", [msg.get("local_id")])
                    r = sender.send_text(_target, _hit["answer"], chat_username=chat_username, job_id=_jid)
                    log(f"  [业务词库·{_hit['trigger']}] -> {_target}: {_hit['answer'][:40]!r} => {r}")
                if _hit.get("image"):
                    _jidi = send_ledger.stable_id(_acct, chat_username, "faq_img", [msg.get("local_id")])
                    ri = sender.send_image(_target, _hit["image"], chat_username=chat_username, job_id=_jidi)
                    log(f"  [业务词库·图 {_hit['trigger']}] -> {_target} => {ri}")
                    r = r or ri
                return r or {"ok": True, "status": "skipped", "reason": "faq_empty", "retryable": False}
            _fb, _fbtext = faq.fallback(_fdata)
            if _fb == "none":
                log("  [业务词库] 未命中,按设置不自动回复")
                return {"ok": True, "status": "skipped", "reason": "faq_no_match", "retryable": False}
            if _fb == "text" and _fbtext.strip():
                blocked = sender.preflight(chat_username)
                if blocked:
                    return blocked
                _target = send_name_for(chat_username)
                _jid = send_ledger.stable_id(sessions.capture()["account"], chat_username, "faq_fb", [msg.get("local_id")])
                r = sender.send_text(_target, _fbtext, chat_username=chat_username, job_id=_jid)
                log(f"  [业务词库·兜底] -> {_target}: {_fbtext[:40]!r} => {r}")
                return r
            # _fb == "ai":没命中 → 照常走下面的 AI 人设回复
        blocked = sender.preflight(chat_username)
        if blocked:
            return blocked
        persona = personalization.resolve_persona(chat_username, rules, rule)["persona"]
        if battle_mode.is_on(chat_username):
            persona = dict(persona, name="战斗模式", persona=battle_mode.get_persona())
        if not persona:
            log(f"  reply_ai 跳过：人设 {act.get('persona')} 不存在")
            return {"ok": False, "status": "not_sent", "reason": "generation_failed", "retryable": False}
        try:
            model_started = time.monotonic()
            batch = batch_msgs or [msg]
            inbound = [m for m in batch if not m.get("is_self")]
            visual = [m for m in inbound if m.get("type") in (3, 43)]
            if visual and not any(reply_policy._has_reply_text(m) for m in inbound):
                log("  reply_ai 跳过：本批只有图片或视频，没有文字")
                return {"ok": True, "status": "skipped", "reason": "image_no_reply", "retryable": False}
            text = _ai_reply(persona, chat_username, msg, context_msgs or [], rules, batch_msgs=batch_msgs)
            log(f'[回复耗时] 模型与工具 {round((time.monotonic()-model_started)*1000)}ms')
        except Exception as e:  # noqa: BLE001
            log(f"  reply_ai LLM 出错：{e}")
            return {"ok": False, "status": "not_sent", "reason": "generation_failed", "retryable": False}
        continuous = continuous_mode.is_on(chat_username)
        if continuous:
            if continuous_mode.is_skip(text):
                log("  [持续模式] 不是对我说的，不插话")
                return {"ok": True, "status": "skipped", "reason": "continuous_not_addressed", "retryable": False}
            text = _split_next(text)[0] if text else text
            game = continuous_mode.idiom_game(list(context_msgs or []) + list(batch_msgs or [msg]))
            if continuous_mode.NOT_IDIOM in text:
                if not game:
                    return {"ok": True, "status": "skipped", "reason": "continuous_not_addressed", "retryable": False}
                text = continuous_mode.hint(game)
                log(f"  [接龙] 对方这步不算数，提示：{text!r}")
            elif not continuous_mode.check_answer(game, text):
                log(f"  [接龙] 模型出了 {text!r}，接不上「{game['need']}」或已用过，重出一次")
                text = _idiom_retry(game) or ""
                if not text:
                    log("  [接龙] 重出仍不合规，这轮不发")
                    return {"ok": False, "status": "not_sent", "reason": "generation_failed", "retryable": False}
            # 生成要十几秒，对方可能已经出了下一个成语：旧答案作废，交给新批次。
            now_game = continuous_mode.idiom_game(messages.get_messages(chat_username, limit=40) or [])
            key = lambda g: (g["last"], g["attempt"]) if g else None
            if game and (not game["mine"] or game["attempt"]) and key(now_game) != key(game):
                log(f"  [接龙] 局面已变（链上最新「{now_game['last'] if now_game else '已散局'}」），丢弃过期答案 {text!r}")
                return {"ok": True, "status": "skipped", "reason": "continuous_stale", "retryable": False}
        # 语音条:对方要求/会话偏好/模型标了 [[VOICE]] 时说成语音(战斗、接龙、发图不说)
        voice_ok = False
        inbound_txt = "\n".join((m.get("content") or "") for m in (batch_msgs or [msg]) if not m.get("is_self"))
        niu_now = (rule.get("name") == "niu") or any(niu_mode.is_trigger(m) for m in (batch_msgs or [msg]))
        if not continuous and not niu_now and not battle_mode.is_on(chat_username):
            pref = voice_reply.remember_preference(chat_username, inbound_txt)
            if pref:
                log(f"  [语音] 记下这个会话的偏好：{'以后用语音' if pref == 'always' else '以后不发语音'}")
            voice_ok, why = voice_reply.decide(chat_username, inbound_txt, text)
            if voice_reply.active(chat_username):
                log(f"  [语音] {'说语音' if voice_ok else '发文字'}（{why}）")
        raw_text = text
        text = voice_reply.strip_mark(text)
        if not (text or "").strip():
            niu_empty = (rule.get("name") == "niu") or any(
                niu_mode.is_trigger(m) for m in (batch_msgs or [msg]))
            if niu_empty:
                log(f"  AI回复[{persona['name']}] 牛来已发图，不再补文字")
                return {"ok": True, "status": "submitted", "reason": "niu_image_only", "retryable": False}
            log(f"  AI回复[{persona['name']}] 生成为空，跳过发送(不发空/不空转重试)")
            return {"ok": False, "status": "not_sent", "reason": "generation_failed", "retryable": False}
        target = send_name_for(chat_username)
        if voice_ok:
            vr = _send_voice_reply(chat_username, target, raw_text, msg, persona, log)
            if vr and vr.get('status') in ('confirmed', 'submitted'):
                return vr
            log(f"  [语音] 语音条没发出（{(vr or {}).get('reason')}），改发文字")
        inbound = "\n".join((m.get("content") or "") for m in (batch_msgs or [msg]) if not m.get("is_self"))
        burst, _ = burst_count(inbound or (msg.get("content") or ""), default=1)
        niu = (rule.get("name") == "niu") or any(niu_mode.is_trigger(m) for m in (batch_msgs or [msg]))
        if continuous and not niu:
            burst = 1
            parts = _reply_parts(text, 1)[:1]
        elif niu:
            burst = 1
            parts = _reply_parts(text, 1)[:1]
            parts = [niu_mode.stamp(p) for p in parts]
        else:
            parts = _reply_parts(text, burst)
            while len(parts) < burst:
                more = (llm.chat("补一条不同角度的下一句，不要重复，只输出这一条正文。",
                                 [{"role": "assistant", "content": "\n".join(parts)},
                                  {"role": "user", "content": "再发一条。"}]) or "").strip()
                more = _split_next(more)[0] if more else ""
                if not more or more in parts:
                    break
                parts.extend(_wx_chunks(_strip_filler_openers(more)))
        r = None
        rapid = battle_mode.is_on(chat_username) and not niu
        for index, part in enumerate(parts, 1):
            gap = _part_gap(index, rapid=rapid)
            if gap:
                log(f"  [拟人] 连发停顿 {gap:.0f}s")
                time.sleep(gap)
            _td = humanize.typing_delay(part, chat_username)
            if _td:
                log(f"  [拟人] 打字延迟 {_td:.1f}s")
                time.sleep(_td)
            jid = send_ledger.stable_id(sessions.capture()['account'], chat_username, 'reply_part', [msg.get('local_id'), index])
            at_who = _group_at_target(chat_username, msg, context_msgs, batch_msgs) if index == 1 else None
            if index == 1 and _quote_reply(chat_username, msg):
                r = sender.send_quote(target, chat_username, msg['local_id'], part, job_id=jid,
                                      at=[at_who[0]] if at_who else None)
            elif at_who:
                r = sender.send_at(target, chat_username, at_who[0], at_who[1], part, job_id=jid)
            else:
                r = sender.send_text(target, part, chat_username=chat_username, job_id=jid)
            log(f"  AI回复[{persona['name']}] 第{index}条 -> {target}: {part!r} => {r}")
            if r.get('status') not in ('confirmed', 'submitted'):
                break

    if kind == 'reply_ai' and r.get('status') == 'confirmed':
        try:
            from core import moments_reflection
            moments_reflection.capture(chat_username, batch_msgs or [msg], context_msgs or [], text)
        except Exception:
            log('[朋友圈感悟] 本次触发未完成，聊天回复不受影响')

    return r if kind in ("reply", "forward", "reply_ai") else {"ok": False, "status": "failed", "reason": "unknown_action"}


GROUP_AT_WINDOW = 600     # 看最近 10 分钟里有几个人在说话


def _group_at_target(chat_username, msg, context_msgs=None, batch_msgs=None):
    """group_at 开着、群里最近有两个以上的人在说话时,回复要 @ 的人 (wxid, 名字);否则 None。"""
    if not (chat_username or '').endswith('@chatroom') or not msg or msg.get('is_self'):
        return None
    who = msg.get('sender')
    if not who or not _flag('group_at') or not sender.supports(chat_username, 'at'):
        return None
    now = msg.get('create_time') or time.time()
    talkers = {m.get('sender') for m in list(context_msgs or []) + list(batch_msgs or [msg])
               if m.get('sender') and not m.get('is_self')
               and now - (m.get('create_time') or now) <= GROUP_AT_WINDOW}
    if len(talkers | {who}) < 2:
        return None
    return who, msg.get('sender_name') or ''


def _quote_reply(chat_username, msg):
    """群里回复要不要引用对方那句:开关打开、对方不是自己、这条有 local_id、当前发送方式做得了引用。"""
    if not (chat_username or '').endswith('@chatroom') or not msg or msg.get('is_self') or not msg.get('local_id'):
        return False
    try:
        from core import send_mode
        return bool(send_mode.get().get('group_quote')) and _quotable(chat_username, msg)
    except Exception:
        return False


def _send_voice_reply(chat_username, target, raw_text, msg, persona, log=print):
    """把这条回复读成语音条发出。失败返回发送结果或 None,调用方改发文字。"""
    from core import voice_bar
    words = voice_reply.spoken(raw_text)
    try:
        jid = send_ledger.stable_id(sessions.capture()['account'], chat_username, 'reply_voice',
                                    [msg.get('local_id')])
        r = voice_bar.send_tts(chat_username, words, voice_reply.voice_for(chat_username), target, job_id=jid)
    except voice_bar.VoiceBarError as e:
        log(f"  [语音] 准备语音失败：{e.message}")
        return None
    log(f"  AI回复[{persona['name']}] 语音条 {r.get('seconds')}s -> {target}: {words!r} => {r}")
    return r


def _push_summary(msg):
    """把一条消息压成一行可读文本(推送/webhook 用)。文字直接给内容;
    非文字给 [类型名] + 关键 meta(红包/转账金额、文件名、链接标题)。"""
    cat = msg.get("category") or "text"
    name = msg.get("category_name") or ""
    meta = msg.get("meta") or {}
    if cat in ("text",) or msg.get("type") == 1:
        return (msg.get("content") or "").strip() or "[空]"
    if cat in ("red_packet", "transfer"):
        amt = meta.get("amount")
        memo = meta.get("memo") or meta.get("fee_desc") or ""
        s = f"[{name}]"
        if amt:
            s += f" ¥{amt}"
        if memo:
            s += f" {memo}"
        return s
    if cat == "file":
        fn = meta.get("filename") or ""
        return f"[{name}] {fn}".strip()
    if cat in ("link", "miniapp", "video_channel", "merged"):
        title = meta.get("title") or meta.get("des") or ""
        return f"[{name}] {title}".strip()
    # 图片/语音/视频/表情/位置等：content 已是 [图片]/[语音 N"] 之类占位
    return (msg.get("content") or f"[{name}]").strip()


def _username_for_name(name):
    """Resolve a configured name only if unique; an arbitrary first hit is unsafe."""
    if not name:
        return None
    matches = set()
    for lookup in (contacts.list_groups, contacts.list_contacts):
        try:
            for contact in lookup():
                if contact.get('username') == name or contact.get('name') == name:
                    matches.add(contact['username'])
        except Exception:
            return None
    return next(iter(matches)) if len(matches) == 1 else None


def _push_targets(push_cfg):
    """规范化推送目标列表(过滤未启用/空的)。wechat 目标带上解析出的 username(可为 None)。"""
    out = []
    for t in push_cfg.get("targets") or []:
        if not isinstance(t, dict) or t.get("enabled") is False:
            continue
        typ = t.get("type")
        if typ == "wechat" and (t.get("to") or "").strip():
            to = t["to"].strip()
            out.append({"type": "wechat", "to": to,
                        "username": t.get("username") or _username_for_name(to)})
        # 明文 webhook 已停用:推给外部系统改用「Webhook 订阅」(core/webhook.py,内容加密)
    return out


import queue as _queue           # noqa: E402
import threading as _threading    # noqa: E402

_push_q = _queue.Queue(maxsize=500)
_push_worker_started = False
_push_worker_lock = _threading.Lock()


def _push_worker():
    """后台推送工人:串行消费推送队列,真正执行发送(微信/webhook)。
    与机器人主循环解耦——推送再慢也不拖住自动回复/定时任务的调度。"""
    while True:
        job = _push_q.get()
        line, payload, targets, log, token = job
        try:
            for index, tg in enumerate(targets):
                try:
                    if tg["type"] == "wechat":
                        # 轻量中继发送:切对会话即发,不做 10s 落库校验(推送量大,要快)
                        if tg.get("username"):
                            r = sender.send_relay(tg["to"], line,
                                                  chat_username=tg["username"], session=token,
                                                  job_id=send_ledger.stable_id(token["account"], "push", payload["chat"], payload["local_id"], index))
                        else:
                            r = sender.send_text(tg["to"], line, session=token,
                                job_id=send_ledger.stable_id(token["account"], "push", payload["chat"], payload["local_id"], index))
                        log(f"  推送->微信[{tg['to']}]: {line!r} => {r}")
                    elif tg["type"] == "webhook":
                        r = sender.send_webhook(tg['url'], payload, session=token,
                            job_id=send_ledger.stable_id(token['account'], 'push', payload['chat'], payload['local_id'], index))
                        log(f"  推送->webhook: status={r.get('status')} reason={r.get('reason')}")
                except Exception as e:  # noqa: BLE001
                    log(f"  推送失败[{tg.get('type')}]: {e}")
        finally:
            _push_q.task_done()


def _ensure_push_worker():
    global _push_worker_started
    with _push_worker_lock:
        if not _push_worker_started:
            t = _threading.Thread(target=_push_worker, daemon=True, name="push-worker")
            t.start()
            _push_worker_started = True


def message_payload(msg, chat_username):
    """一条消息的结构化字段(推送 / webhook 共用);时间放字段里,content/summary 不含时间。"""
    sender_wxid = msg.get("sender") or ""
    ts = msg.get("create_time") or msg.get("time") or 0
    try:
        tstr = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)) if ts else ""
    except Exception:  # noqa: BLE001
        tstr = ""
    return {
        "chat": chat_username, "chat_name": send_name_for(chat_username),
        "is_group": chat_username.endswith("@chatroom"),
        "sender": sender_wxid, "sender_name": _sender_name(sender_wxid) if sender_wxid else "",
        "is_self": bool(msg.get("is_self")),
        "type": msg.get("type"), "category": msg.get("category"),
        "category_name": msg.get("category_name"),
        "content": msg.get("content"), "summary": _push_summary(msg),
        "meta": msg.get("meta") or {},
        "time": tstr, "timestamp": ts,
        "local_id": msg.get("local_id"),
        "server_id": msg.get("server_id"),
    }


def _webhook_dispatch(m, chat, hooks, log):
    """Webhook 订阅:加密投递,不经过微信发送锁,失败不影响后面的处理。"""
    try:
        if not any(webhook.wants(h, chat, m) for h in hooks):
            return
        me = config.wxid() or ""
        webhook.dispatch(chat, m, {"account": {"wxid": me}, "message": message_payload(m, chat)}, me, log, hooks)
    except sessions.StaleAccount:
        raise
    except Exception as e:  # noqa: BLE001
        log(f"  [webhook] 准备失败: {type(e).__name__}: {e}")


@sessions.task
def _do_push(msg, chat_username, push_cfg, log):
    """把 watch/监听会话里的一条消息【入队】推送到配置的目标(微信好友 / webhook)。
    只做轻量准备+入队后立刻返回,真正发送在后台工人线程,不阻塞机器人主循环。
    不管消息类型,只要来自监听会话就推(可选跳过自己发的)。"""
    targets = _push_targets(push_cfg)
    if not targets:
        return
    payload = message_payload(msg, chat_username)
    chat_name, summary, tstr = payload["chat_name"], payload["summary"], payload["time"]
    is_group = payload["is_group"]
    who = payload["sender_name"] or payload["sender"] or ("我" if msg.get("is_self") else "")
    # 微信好友收到的文本：时间 [会话] 发送者: 内容
    body_line = f"[{chat_name}] {who}: {summary}" if is_group else f"[{chat_name}] {summary}"
    line = f"{tstr} {body_line}".strip() if tstr else body_line
    # 防回环:绝不把某会话的消息推回它自己(否则推送又成新消息→无限乱发)——入队前先滤掉
    send_targets = []
    for tg in targets:
        if tg["type"] == "wechat" and (
                tg["to"] == chat_name
                or (tg.get("username") and tg["username"] == chat_username)):
            continue
        send_targets.append(tg)
    if not send_targets:
        return
    token = sessions.capture()
    ledger = send_ledger.Ledger()
    for index, tg in enumerate(send_targets):
        jid = send_ledger.stable_id(token['account'], 'push', payload['chat'], payload['local_id'], index)
        if tg['type'] == 'wechat':
            ledger.prepare(jid, token, tg.get('username'), 'text', send_ledger.stable_id(line), line)
        elif tg['type'] == 'webhook':
            ledger.prepare(jid, token, 'webhook:' + send_ledger.stable_id(tg['url']),
                           'webhook', send_ledger.stable_id(tg['url'], payload))
    _ensure_push_worker()
    try:
        _push_q.put_nowait((line, payload, send_targets, log, token))
    except _queue.Full:
        log("  推送队列已满，执行意图已保留，待人工核对")


def _expand_watch(watch):
    """watch 含 '*' 时展开为所有群。"""
    if "*" not in watch:
        return watch
    out = [w for w in watch if w != "*"]
    try:
        out += [g["username"] for g in contacts.list_groups()]
    except Exception:  # noqa: BLE001
        pass
    return list(dict.fromkeys(out))


_pending_session = None
_pending = {}          # chat -> {"msgs":[触发消息], "ctx":[...], "rule":.., "last_seen":ts}
_processing = set()     # batches handed to worker threads; incoming messages form next batch
_proactive_busy = set()
_proactive_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='wxbot-proactive')

def _proactive_worker(chat, msgs, rules, state, log, now, token):
    try:
        with sessions.bind(token):
            fn = _maybe_group_nudge if chat.endswith('@chatroom') else _maybe_nudge
            fn(chat, msgs, rules, state, log, now=now)
    except Exception as exc:
        log('[主动回复] ' + type(exc).__name__)
    finally:
        _proactive_busy.discard(chat)

_process_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="wxbot-reply")
SETTLE = 5             # 从首条消息计时，固定五秒批次
MEDIA_SETTLE = 30      # 纯媒体批(只发了图/语音/视频没说话)等更久,给对方补文字的机会


VOICE_GRACE = 90       # 纯语音批最多再等微信「转文字」落库的宽限秒数(超过就带兜底回)
IMAGE_GRACE = 90       # 图片原图常比消息晚几十秒落盘，这段时间里只有缩略图


def _settle_for(batch, rules=None):
    """批内有文字→普通去抖;纯媒体→等更久(超时没等到文字就带着图意回)。牛来立刻回。
    去抖秒数来自 humanize(可后台配);关了节流时图也按短窗口,不等 30 秒。"""
    if any(niu_mode.is_trigger(pm) for pm in (batch or [])):
        return 0.0
    has_text = any((pm.get("type") in (1, 49)) for pm in (batch or []))
    return humanize.settle_seconds(is_media=not has_text)


def _voice_batch_waiting(chat, msgs):
    """纯媒体批里有语音但还没拿到微信转写→按库里最新转写补进快照(原地改)。

    补不到且未开自带 STT(得靠微信那份文字)时返回 True,提示上层再等一会;
    转写已到、或本就配了自带转写、或批里含非媒体消息,都返回 False(照常回复)。
    """
    voice = [m for m in msgs if m.get("type") == 34]
    if not voice or any(m.get("type") not in (3, 34, 43) for m in msgs):
        return False
    if all(m.get("voice_transcript") for m in voice):
        return False
    fresh = {m.get("local_id"): m for m in (messages.get_messages(chat, limit=40) or [])}
    for m in voice:
        if m.get("voice_transcript"):
            continue
        f = fresh.get(m.get("local_id"))
        if f and f.get("voice_transcript"):
            m["voice_transcript"] = f["voice_transcript"]
            m["voice_transcript_source"] = f.get("voice_transcript_source")
    if all(m.get("voice_transcript") for m in voice):
        return False
    # 已配自带转写就不必等微信,下游会自己转;否则值得再等微信的转文字落库。
    return not llm.load_cfg().get("enable_stt")


def _image_batch_waiting(chat, msgs):
    """原图还没下到本地时继续等。缩略图能解开，但看不清内容，模型会说图没显示。"""
    images = [m for m in msgs if m.get("type") == 3 and not m.get("is_self")]
    if not images:
        return False
    for m in images:
        try:
            if not imgdec.image_readable(chat, m.get("local_id")):
                return True
        except Exception:  # noqa: BLE001
            return True
    return False


# ---------------- 主动跟进(对方不接话时轻声唤1-2次) ----------------
NUDGE_AFTER = 2 * 3600    # 对方停止交流多久后第一次跟进
NUDGE_GAP = 4 * 3600      # 第一次没回,再隔多久第二次(之后不再发,等对方开口重置)
NUDGE_MAX = 2             # 一轮静默最多跟进次数(不打扰)
NUDGE_QUIET = (22, 8)     # 中国时间夜间静默时段[起,止)不主动跟进


def _quiet_now(now=None, quiet=None):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    h = datetime.fromtimestamp(now if now is not None else time.time(), ZoneInfo('Asia/Shanghai')).hour
    a, b = quiet or NUDGE_QUIET
    return (h >= a or h < b) if a > b else a <= h < b


@sessions.task
def _maybe_nudge(chat, msgs, rules, state, log, now=None):
    """对方停止交流后主动跟进：最多 NUDGE_MAX 次、间隔递增、夜间不发、
    对方一说话立即重置。只在私聊+配了 reply_ai 人设时生效。"""
    now = now or time.time()
    pcfg = rules.get("proactive") or {}
    if pcfg.get("enabled") is not True or pcfg.get('private_share_enabled') is not True or chat in _pending or chat in _processing:
        return False
    if sender.preflight(chat):
        return False
    gate = conversation_state.ticket(chat, msgs)
    if gate is None or not conversation_state.allowed(gate):
        return False
    rule = next((r for r in rules.get("rules", [])
                 if r.get("action", {}).get("type") == "reply_ai"), None)
    if not rule or not llm.available():
        return False
    # 只看真实对话(排除定时提醒),取最后一条判断"谁说的最后一句"
    real = [m for m in msgs
            if (m.get("content") or "").strip()
            and not (m.get("is_self") and schedule.is_scheduled_msg(m, chat))]
    if not real:
        return False
    last = real[-1]
    st = state.setdefault("proactive", {}).setdefault(
        chat, {"count": 0, "last_nudge": 0, "last_in": 0})
    last_in = max((m.get("create_time") or 0 for m in real if not m.get("is_self")),
                  default=0)
    if last_in > st.get("last_in", 0):
        st["last_in"] = last_in
        st["count"] = 0                    # 对方有新消息→重置本轮跟进计数
    if not last.get("is_self"):
        return False                       # 最后一句是对方的(在等回复流程),不跟进
    if st["count"] >= int(pcfg.get("max", NUDGE_MAX)):
        return False
    quiet = (pcfg.get('quiet_start', NUDGE_QUIET[0]), pcfg.get('quiet_end', NUDGE_QUIET[1]))
    if _quiet_now(now, quiet):
        return False
    silence = now - (last.get("create_time") or 0)
    need = float(pcfg.get("after", NUDGE_AFTER)) if st["count"] == 0 \
        else float(pcfg.get("gap", NUDGE_GAP))
    if silence < need:
        return False
    persona = personalization.resolve_persona(chat, rules, rule)["persona"]
    if not persona:
        return False
    nudge_id = send_ledger.stable_id(sessions.capture()['account'], 'nudge', chat,
                                   last_in, st['count'], gate['revision'])
    prior = send_ledger.result(nudge_id)
    if prior:
        if prior.get('retryable') and time.time() >= prior.get('retry_at', 0):
            if not conversation_state.allowed(gate):
                return False
            r = sender.retry(nudge_id, sessions.capture())
            st['send_result'] = r
            if r.get('status') in ('confirmed', 'submitted'):
                st['count'] += 1
                st['last_nudge'] = now
                return True
        return False
    from core import reply_context
    turns = _passive_turns(chat, real, now)
    system = (personalization.role_context(chat, persona) +
              "\n\n【任务】对方有一阵子没接话了。你主动轻声说一两句：可以换个轻松的新话题、"
              "围绕已有真实话题、或温和地关心一下;别追问'怎么不回我'、别催、别连环提问、"
              "别翻旧账、别重复你上面已说过的话。1~2句口语即可。只输出正文。")
    ctx = "当前时间：" + time.strftime('%m-%d %H:%M', time.localtime(now))
    with llm.use_session_model(chat):
        text = (llm.chat(system + media_read.HONESTY + reply_context.ROLE_GUIDANCE, turns + [{"role": "user",
                "content": ctx + "\n【本次任务】生成一句主动跟进，不要重复你已说过的话或追问刚问过的问题。"}]) or "").strip()
    if not text:
        return False
    target = send_name_for(chat)
    if not conversation_state.allowed(gate):
        return False
    with reply_policy.scope(chat, [], msgs, mode='nudge', log=log):
        r = sender.send_text(target, text, chat_username=chat, job_id=nudge_id, proactive_ticket=gate)
    st['send_result'] = r
    if r.get('status') not in ('confirmed', 'submitted'):
        return False
    st["count"] += 1
    st["last_nudge"] = now
    log(f"[主动跟进{st['count']}/{int(pcfg.get('max', NUDGE_MAX))}] -> {target}: "
        f"{text!r} => ok={r.get('ok')}")
    return True


@sessions.task
def _maybe_group_nudge(chat, msgs, rules, state, log, now=None):
    """Optional quiet-group reply using the recent conversation window."""
    cfg = rules.get('proactive') or {}
    if cfg.get('enabled') is not True or cfg.get('group_enabled') is not True or chat in _pending or chat in _processing or not msgs:
        return False
    now = now or time.time()
    quiet = (cfg.get('quiet_start', NUDGE_QUIET[0]), cfg.get('quiet_end', NUDGE_QUIET[1]))
    if _quiet_now(now, quiet):
        return False
    after = max(60, float(cfg.get('group_after', 300)))
    real = [m for m in msgs[-20:] if (m.get('content') or '').strip()
            and not (m.get('is_self') and schedule.is_scheduled_msg(m, chat))]
    if not real or real[-1].get('is_self') or now - (real[-1].get('create_time') or 0) < after:
        return False
    rule = next((r for r in rules.get('rules', []) if r.get('action', {}).get('type') == 'reply_ai'), None)
    if not rule or not llm.available() or sender.preflight(chat):
        return False
    st = state.setdefault('group_proactive', {}).setdefault(chat, {'last': 0})
    if now - st.get('last_sent', 0) < max(after, 1800):
        return False
    marker = real[-1].get('local_id') or real[-1].get('server_id')
    if marker == st.get('last'):
        return False
    gate = conversation_state.ticket(chat, real)
    if gate is None or not conversation_state.allowed(gate):
        return False
    persona = personalization.resolve_persona(chat, rules, rule)['persona']
    from core import reply_context
    turns = _passive_turns(chat, real, now)
    prompt = (personalization.role_context(chat, persona) +
              '\n\n【任务】群里已经安静了一段时间。结合最近约十条真实消息，主动接住一个自然话题，发一两句简短内容；不要假装被@，不要催大家，也不要编造群外事实。')
    with llm.use_session_model(chat):
        text = (llm.chat(prompt + media_read.HONESTY + reply_context.ROLE_GUIDANCE, turns + [{'role':'user','content':'请生成一句自然的群聊回复。'}]) or '').strip()
    if not text or not conversation_state.allowed(gate) or chat in _pending or chat in _processing:
        return False
    r = sender.send_text(send_name_for(chat), text, chat_username=chat,
                         job_id=send_ledger.stable_id(sessions.capture()['account'], 'group_nudge', chat, marker),
                         proactive_ticket=gate)
    if r.get('status') in ('confirmed', 'submitted'):
        st['last'] = marker
        st['last_sent'] = now
        log(f'[群主动回复] {chat}: {text!r}')
        return True
    return False

FOLLOW_THRESHOLD = 2   # 群跟发默认阈值：末尾同一句话由 >=2 个【不同的人】发过才算接龙


def _follow_streak(msgs, threshold=FOLLOW_THRESHOLD):
    """检测群消息末尾"多人接龙同一句话"(接龙/+1)。

    关键：要【不同的人】各发一次同样的话才算接龙——同一个人连发两遍不算。
    msgs: 消息列表，按 local_id 升序处理。只统计 type==1 且非撤回的普通文本，
    其余消息(图片/系统/撤回等)从时间线上忽略后再看相邻是否相同。
    从末尾往回取"内容完全相同"的一串，统计其中【去重后的非本人发送者】数量，
    达到阈值(默认2个不同的人)才算。返回 (content, start_local_id, distinct_senders)；
    不足阈值/无文本时返回 None。start_local_id=该串最早一条的 local_id(稳定标识)。
    """
    rel = [m for m in sorted(msgs, key=lambda x: x.get("local_id") or 0)
           if m.get("type") == 1 and not m.get("revoke")]
    if not rel:
        return None
    content = (rel[-1].get("content") or "").strip()
    if not content:
        return None
    senders = set()          # 该串里"不同的人"(排除机器人自己发的那条)
    start_id = rel[-1].get("local_id")
    for m in reversed(rel):
        if (m.get("content") or "").strip() != content:
            break
        start_id = m.get("local_id")
        if not m.get("is_self") and m.get("sender"):
            senders.add(m.get("sender"))
    if len(senders) < int(threshold or FOLLOW_THRESHOLD):
        return None
    return content, start_id, len(senders)


def _follow_key(content, start_id):
    """同一"接龙串"的稳定标识：串最早一条的 local_id + 内容 hash。
    串没断→标识不变(只发一次)；内容变了/新串→最早 local_id 变→新标识(可再触发)。"""
    h = hashlib.md5((content or "").encode("utf-8")).hexdigest()[:12]
    return f"{start_id}:{h}"


@sessions.task
def run_follow(rules, state, log=print):
    """群消息跟发：在勾选的群里，末尾连续相同普通文本 >=阈值 时自动跟发一次。

    去重靠 state['follow_done'][chat] 记录已发的串标识；同一串只发一次，
    机器人自己发出去那条会进串使计数+1，但标识不变故不再发。首次见某群只登记
    当前串、不回放历史。只对群(@chatroom)生效，其它会话绝不打扰。
    """
    follow_watch = [c for c in _expand_watch(rules.get("follow_watch", []))
                    if c.endswith("@chatroom")]
    if not follow_watch:
        return
    threshold = int(rules.get("follow_threshold", FOLLOW_THRESHOLD) or FOLLOW_THRESHOLD)
    done = state.setdefault("follow_done", {})
    for chat in follow_watch:
        try:
            msgs = messages.get_messages(chat, limit=40)
        except Exception as e:  # noqa: BLE001
            log(f"[跟发] 取消息失败 {chat}: {e}")
            continue
        if not msgs:
            continue
        r = _follow_streak(msgs, threshold)
        key = _follow_key(r[0], r[1]) if r else ""
        if chat not in done:            # 首次见此群：只登记当前串，不回放历史
            done[chat] = key
            continue
        if not r:
            continue
        if done.get(chat) == key:       # 这串已跟发过(或历史已登记)——只发一次
            continue
        content, _start, people = r
        target = send_name_for(chat)
        try:
            res = sender.send_text(target, content, chat_username=chat,
                job_id=send_ledger.stable_id(sessions.capture()["account"], "follow", chat, key))
        except Exception as e:  # noqa: BLE001
            log(f"[跟发] 发送失败 {chat}: {e}")
            continue
        if res.get("status") in ('confirmed', 'submitted'):
            done[chat] = key
        log(f"[跟发] {chat} {people}人接龙 -> {target}: {content!r} => {res}")


_last_learn = {}          # chat -> ts，画像抽取节流(避免每轮都调 LLM)
LEARN_INTERVAL = 600      # 每会话最多 10 分钟学一次


def learn_profiles_enabled(rules=None):
    """自动抽画像：默认关，避免后台轮询消耗 token。立刻抽走 extract_now。"""
    r = rules if rules is not None else load_rules()
    return bool(r.get("learn_profiles"))


def _learn_from_messages(chat, ctx_msgs, log, force=False):
    """从一批消息抽取画像。force=True 跳过自动开关与节流（立刻抽）。"""
    import time as _t
    try:
        if not force and not learn_profiles_enabled():
            return 0
        if not agent.agent_config().get("enabled") and not llm.available():
            return 0
        now = _t.time()
        if not force and now - _last_learn.get(chat, 0) < LEARN_INTERVAL:
            return 0
        _last_learn[chat] = now
        # 本地风格统计不打模型。
        memory.update_style_from_messages(ctx_msgs, scope=_scope_of(chat))
        n = memory.extract_from_messages(ctx_msgs, me=config.wxid(),
                                         chat_scope=_scope_of(chat))
        if n:
            log(f"[记忆] {chat} 更新 {n} 人画像")
        for wid in {m.get('sender') for m in ctx_msgs if m.get('sender') and not m.get('is_self')}:
            try:
                prof = memory.load_profile(wid)
                if sum(1 for f in prof.get('facts', []) if f.get('status','active') == 'active') > memory.MAX_FACTS:
                    memory.compress(wid)
            except Exception:
                continue
        return n or 0
    except Exception as e:  # noqa: BLE001
        log(f"[记忆] error: {e}")
        return 0


@sessions.task
def _maybe_learn(chat, ctx_msgs, log):
    """节流地从最近对话抽取人物画像。受 bot_rules.learn_profiles 控制，默认关闭。"""
    _learn_from_messages(chat, ctx_msgs, log, force=False)


@sessions.task
def extract_now(chat, log=print, limit=80):
    """立刻从该会话最近消息抽画像，不依赖自动开关。"""
    msgs = messages.get_messages(chat, limit=limit) or []
    n = _learn_from_messages(chat, msgs, log, force=True)
    return {"ok": True, "chat": chat, "updated": n, "scanned": len(msgs)}


@sessions.task
def _handle_schedule_msg(chat, m, is_group, log):
    """把一条像"定时/提醒"的聊天消息当作定时任务指令处理，并把回执发回该会话。
    返回是否已处理(处理了就不再走闲聊回复)。"""
    # 用原始内容(不 _strip_at)：@大南是逗比后没空格会被正则连内容一起吃掉；LLM 能正确解析 @
    text = m.get("content") or ""
    ctx = {"chat_username": chat, "chat_display": send_name_for(chat),
           "is_group": is_group, "requester_wxid": m.get("sender"),
           "requester_name": _sender_name(m.get("sender")) or m.get("sender_name")}
    try:
        r = schedule.handle_nl(text, ctx)
    except Exception as e:  # noqa: BLE001
        log(f"[定时] 处理出错: {e}")
        return False
    if r.get("action") == "none":         # LLM 判定不是定时指令→交回普通闲聊
        return False
    if r.get("action") == "list":
        ts = r.get("tasks", [])
        msg = ("当前定时任务：\n" + "\n".join(
            f"· {t['title']} → {t['target_display']}（{t['schedule_desc']}，下次{t['next']}）"
            for t in ts)) if ts else "当前没有定时任务"
    else:
        msg = ("✅ " if r.get("ok") else "⚠️ ") + (r.get("message") or "")
    try:
        sender.send_text(send_name_for(chat), msg, chat_username=chat,
            job_id=send_ledger.stable_id(sessions.capture()["account"], "schedule_receipt", chat, m.get("local_id")))
    except Exception as e:  # noqa: BLE001
        log(f"[定时] 回执发送失败: {e}")
    log(f"[定时] {chat}: {text[:30]!r} => {r.get('message') or r.get('action')}")
    return True


def reset_chat_context(chat):
    """Drop queued replies and forget history up to the latest known message."""
    from core import messages as msgs
    after_id = 0
    try:
        rows = msgs.get_messages(chat, limit=1)
        if rows:
            after_id = max(m.get("local_id") or 0 for m in rows)
    except Exception:
        after_id = 0
    if chat in _pending:
        _pending.pop(chat, None)
        save_pending()
    return context_reset.clear(chat, after_id)


def enqueue_pending(chat, msg, context, rule, now):
    """A completed/held batch must never swallow later incoming messages.

    Save the full old batch durably before replacing its queue slot. The archive
    has no replay worker; uncertain/stale results remain available for review.
    """
    previous = _pending.get(chat)
    carry = []
    if previous and previous.get('send_status') == 'deferred':
        # The dispatch guard proved no UI send occurred. Carry unanswered input
        # into the new batch; completed/uncertain batches are never replayed.
        carry = previous.get('msgs') or []
    if previous and (previous.get('send_status') or previous.get('job_id')):
        send_ledger.Ledger().hold_reply(chat, previous)
        _pending.pop(chat)
    p = _pending.setdefault(chat, dict(msgs=[], ctx=context, rule=rule, session=sessions.capture()))
    from core import reply_context
    p['msgs'] = reply_context.unique(p['msgs'] + carry + [msg])
    p.setdefault('first_seen', now)
    p.setdefault('_settle_factor', humanize.settle_factor())  # 去抖窗口随机抖动(每批固定)
    p.update(ctx=context, rule=rule, last_seen=now)
    return p


def _single_closing_reply(p, chat=None):
    msgs = p.get('msgs') or []
    chat = chat or p.get('chat') or (msgs[-1].get('chat') if msgs else '')
    return (p.get('rule', {}).get('action', {}).get('type') in ('reply', 'reply_ai')
            and reply_policy.closing(msgs)
            and reply_policy.skip_closing_replies(chat))


def process_pending(chat, p, rules, log):
    token = p.get('session')
    if p.get('send_status') == 'uncertain':
        return
    if not sessions.valid(token):
        p.update(send_status='stale', reason='prior_session_requires_review')
        return
    if p.get('send_status') in ('uncertain', 'stale', 'failed'):
        return
    if p.get('send_status') == 'deferred' and p.get('reason') != 'reply_snapshot_unavailable':
        return
    if p.get('send_status') in ('not_sent', 'deferred'):
        child = p.get('child_job_id')
        prior_child = send_ledger.result(child) if child else None
        if not prior_child or not prior_child.get('retryable'):
            return
        if time.time() < prior_child.get('retry_at', 0):
            return
        target_chat = send_ledger.Ledger().get(child)['chat']
        import contextlib
        is_reply = p.get('rule', {}).get('action', {}).get('type') in ('reply', 'reply_ai')
        scope = reply_policy.scope(chat, p['msgs'], p.get('ctx') or [], log=log) if is_reply else contextlib.nullcontext()
        with sessions.bind(token), scope:
            result = sender.retry(child, session=token, display_name=send_name_for(target_chat))
        send_ledger.Ledger().update(p['job_id'], result['status'], result['reason'])
        p.update(send_status=result['status'], reason=result['reason'])
        if result['status'] in ('confirmed', 'submitted', 'skipped'):
            if _pending.get(chat) is p:
                _pending.pop(chat, None)
        send_ledger.Ledger().audit(p['job_id'], token, chat, result['status'], result['reason'], 0)
        save_pending()
        return
    jid = p.setdefault('job_id', send_ledger.stable_id(token['account'], chat,
        'reply', [m.get('local_id') for m in p['msgs']]))
    ledger = send_ledger.Ledger()
    prior = ledger.get(jid)
    decision = reply_policy.decide(p['msgs'], p.get('ctx') or [], token['account'], chat=chat)
    is_reply = p.get('rule', {}).get('action', {}).get('type') in ('reply', 'reply_ai')
    started = time.monotonic()
    if prior:
        res = ledger.view(prior)
    elif is_reply and decision.action == 'observe':
        ledger.prepare(jid, token, chat, 'reply_batch')
        res = ledger.view(ledger.update(jid, 'skipped', decision.reason))
        log('[回复决策] ' + reply_policy.label(decision.reason))
    else:
        ledger.prepare(jid, token, chat, 'reply_batch')
        if not ledger.begin_work(jid):
            return
        save_pending()
        if p.get('last_seen'):
            log(f"[回复耗时] 合并与排队 {round((time.time()-p['last_seen'])*1000)}ms")
        operation = [jid, 0]
        try:
            with sessions.bind(token), send_ledger.operation(jid) as operation:
                import contextlib
                scope = reply_policy.scope(chat, p['msgs'], p.get('ctx') or [], log=log) if is_reply else contextlib.nullcontext()
                with scope:
                    res = do_action(p['rule'], p['msgs'][-1], chat, {}, log,
                        context_msgs=p['ctx'], rules=rules, batch_msgs=p['msgs'])
                res = res or {'status': 'failed', 'reason': 'action_returned_no_result'}
        except sessions.StaleAccount:
            res = {'status': 'stale', 'reason': 'account_session_changed'}
        except Exception as exc:
            res = {'status': 'uncertain', 'reason': 'action_exception_' + type(exc).__name__}
        # A tool may already have sent before model failure or an account switch.
        for index in range(1, operation[1] + 1):
            child = ledger.get(send_ledger.stable_id(jid, index))
            if child and ledger.view(child)['status'] == 'uncertain':
                res = ledger.view(child)
                break
        if res.get('status') == 'deferred':
            children = [ledger.get(send_ledger.stable_id(jid, i)) for i in range(1, operation[1]+1)]
            if any(c and c['status'] in ('initiated', 'submitted', 'confirmed', 'uncertain') for c in children):
                res = dict(status='uncertain', reason='input_changed_after_partial_send')
        p['child_job_id'] = res.get('job_id')
        ledger.update(jid, res.get('status', 'uncertain'), res.get('reason', 'action_result'))
    p['send_status'] = res.get('status', 'uncertain')
    p['reason'] = res.get('reason', '')
    elapsed = round((time.monotonic()-started)*1000)
    ledger.audit(jid, token, chat, p['send_status'], p['reason'], elapsed)
    log(f"[回复处理] {p['send_status']} / {reply_policy.label(p['reason'])} / {elapsed}ms")
    # Never put the old queue in the new account. Ledger already retains its result.
    if not sessions.valid(token):
        return
    if p['send_status'] in ('confirmed', 'submitted', 'skipped'):
        if _pending.get(chat) is p:
            _pending.pop(chat, None)
        save_pending()
        if p['send_status'] != 'skipped':
            _maybe_learn(chat, p.get('ctx') or [], log)
    else:
        save_pending()


@sessions.task
def run_once(rules, state, log=print):
    import time
    sessions.check(state.get('_session'))
    if state.get('_session') != sessions.capture():
        raise sessions.StaleAccount('state_session_changed')
    decrypt.run(force=False)
    humanize.configure(rules)     # 热加载拟人化参数(bot_rules.json 的 humanize 段)
    include_self = rules.get("include_self", False)
    now = time.time()
    push_cfg = rules.get("push") or {}
    push_on = bool(push_cfg.get("enabled")) and bool(_push_targets(push_cfg))
    push_self = push_cfg.get("include_self", include_self)
    watch_set = set(_expand_watch(rules.get("watch", [])))
    # 战斗模式的会话即使不在监听列表也要轮询并参与回复（吵架现场可能是任意群/私聊）。
    watch_set |= set(battle_mode.active_chats())
    # 持续模式同理；长时间没人说话的先自动关掉，免得一直刷屏。
    for dead in continuous_mode.expire(now):
        log(f"[持续模式] {dead} 空闲超时，已自动关闭")
    watch_set |= set(continuous_mode.active_chats())
    # 管理员私聊即使未加入监听也要能收命令（且不因此触发普通自动回复）。
    admin_set = {a for a in (rules.get("admins") or []) if not a.endswith("@chatroom")}
    try:
        me = config.wxid()
        if me:
            admin_set.add(me)
    except Exception:
        me = None
    # 本账号的 /命令 要在任意会话生效：顺带扫最近会话，未监听的群也能收到关闭战斗模式。
    try:
        recent_chats = {s.get("username") for s in messages.list_sessions(limit=200) if s.get("username")}
    except Exception:
        recent_chats = set()
    process_futures = []
    # push.sources 缺省=监听列表本身;含 '*' 展开为所有群
    push_src = set(_expand_watch(push_cfg.get("sources") or list(watch_set))) if push_on else set()
    # Webhook 订阅:「全部会话」靠 recent_chats 覆盖;选定会话的额外加进轮询
    hooks = webhook.active()
    hook_src = set()
    if hooks:
        need = webhook.sources_needed(hooks)
        hook_src = set(_expand_watch(list(need))) if need else set()
    # 防回环:推送目标(微信好友/群)本身绝不作为推送来源——否则"推进去的消息"又被当新消息推出去→乱发
    if push_src:
        tgt_names = {t["to"] for t in _push_targets(push_cfg) if t["type"] == "wechat"}
        push_src = {c for c in push_src if send_name_for(c) not in tgt_names}
    for chat in (watch_set | push_src | hook_src | admin_set | recent_chats):
        msgs = messages.get_messages(chat, limit=40)
        if not msgs:
            continue
        last = state.get(chat)
        maxid = max(m["local_id"] for m in msgs)
        if last is None:                     # 首次：只记录当前位置，不回放历史
            if chat in watch_set and not chat.endswith('@chatroom'):
                conversation_state.observe(chat, msgs)
            state[chat] = maxid
            # 刚打开、从未轮询过的会话：本账号两分钟内发的 /命令 仍要执行。
            fresh_cmds = [m for m in msgs
                          if m.get("is_self") and m.get("type") in (1, 49)
                          and admin_commands.looks_command(m.get("content"))
                          and (now - (m.get("create_time") or 0)) < 120]
            if not fresh_cmds:
                continue
            for m in sorted(fresh_cmds, key=lambda x: x["local_id"]):
                admin_commands.dispatch(chat, m, chat.endswith("@chatroom"), rules, log)
            continue
        # 重建解密库或切换账号后，旧游标可能高于当前库的最大 local_id。
        # 直接校正到当前末尾，避免把之后的新消息全部误判为已处理。
        if last > maxid:
            log(f"[游标校正] {chat}: {last} -> {maxid}")
            state[chat] = maxid
            last = maxid
        # 缺口恢复：两次轮询间若涌入 >窗口 条消息，最老的会滚出 40 条窗口被漏。
        # 只要窗口最小 local_id 仍 > last(没接上上次位置)，就加大窗口重取，直到接上。
        limit = 40
        while last is not None and msgs and min(m["local_id"] for m in msgs) > last \
                and limit < 400:
            limit *= 3
            msgs = messages.get_messages(chat, limit=limit) or msgs
        is_group = chat.endswith("@chatroom")
        if chat in watch_set and not is_group:
            conversation_state.observe(chat, msgs)
        fresh = [m for m in msgs if m["local_id"] > last]
        if chat in watch_set:
            try:
                # Learn every watched conversation, including quiet groups where
                # nobody mentioned the bot; group scope keeps members isolated.
                _maybe_learn(chat, msgs[-60:], log)
                if not is_group:
                    personalization.learn_live(chat, fresh)
            except sessions.StaleAccount:
                raise
            except Exception as exc:
                log("[交流偏好] 增量更新未完成: " + type(exc).__name__)
        for m in sorted(fresh, key=lambda x: x["local_id"]):
            state[chat] = max(state[chat], m["local_id"])
            # 监听推送：来自监听会话的任何消息(不管类型)推给微信好友/webhook
            if push_on and chat in push_src and (push_self or not m["is_self"]):
                _do_push(m, chat, push_cfg, log)
            if hooks:
                _webhook_dispatch(m, chat, hooks, log)
            # 管理员命令：本账号自己发的 /命令，任意会话、不必 @，一律执行。
            # 其他人必须在管理员名单里；群里还要 @我。执行后跳过普通回复。
            # 自己发出的人设长回复里会出现「告诉你」。口语代发只认别人发来的短指令。
            mine = bool(m.get("is_self") or (me and m.get("sender") == me))
            is_admin_command = (m["type"] in (1, 49)
                                and admin_commands.is_admin(m.get("sender"), rules)
                                and (admin_commands.looks_command(m.get("content"))
                                     or ((not mine)
                                         and (bool(admin_commands.summary_request(m.get("content")))
                                              or bool(admin_commands.send_request(m.get("content")))))))
            if is_admin_command:
                mine = bool(m.get("is_self") or (me and m.get("sender") == me))
                engage = mine or (not is_group) or m.get("at_me") or m.get("quote_me")
                if engage and admin_commands.dispatch(chat, m, is_group, rules, log):
                    continue
            if m["type"] in (1, 49) and niu_mode.allowed(m, chat, watch_set) \
                    and not battle_mode.is_on(chat):
                enqueue_pending(chat, m, msgs, niu_mode.RULE, time.time())
                log(f"[牛牛模式] {chat} +1条 → {niu_mode.payload(m.get('content') or '')[:40]!r}")
                continue
            if chat not in watch_set:
                continue                      # 仅推送、不参与自动回复的会话
            if m["is_self"]:
                # 本机器人的定时任务消息：不触发规则/不进待回批(指针已在上面推进,不阻塞)
                if schedule.is_scheduled_msg(m, chat):
                    continue
                if battle_mode.is_on(chat) or continuous_mode.is_on(chat):
                    continue
                if not include_self:
                    continue
            # 普通群回复受 group_auto_reply 控制；战斗模式是显式会话开关，
            # 即使普通群回复关闭也必须逐条接管该会话。
            if is_group and rules.get("group_auto_reply") is not True \
                    and not battle_mode.is_on(chat) and not continuous_mode.is_on(chat):
                continue
            # 拍一拍(拍了拍【我】才应,拍别人不掺和)：简短招呼一句,不走整段AI长回复
            # 实测拍一拍以 type49 appmsg 出现(也兼容 10000 系统消息形态)
            _c_pat = m.get("content") or ""
            if m["type"] in (49, 10000) and "拍了拍我" in _c_pat and len(_c_pat) < 60:
                _reply_pat(chat, m, rules, log)
                continue
            # 文字/appmsg(引用等)走传统文字规则;图片/红包/转账/文件等非文字类只交给"按类型"规则
            text_like = m["type"] in (1, 49)
            # 定时任务指令(仅文字/appmsg)：私聊任意 / 群里@我 时,像"提醒/定时"就直接建任务;
            # 该会话刚触发过提醒时,"不用提醒了/改成六点"这类回应也路由到定时处理(带最近提醒上下文)
            if text_like:
                engage = (not is_group) or m.get("at_me") or m.get("quote_me")
                c_txt = m.get("content") or ""
                sched_like = schedule.looks_schedule(c_txt) or (
                    schedule.looks_reminder_response(c_txt)
                    and schedule.recent_fires(chat=chat, limit=1, within=1800))
                if engage and sched_like:
                    if _handle_schedule_msg(chat, m, is_group, log):
                        break
            # 私聊里图片/语音/视频也可触发AI回复(进去抖队列;纯媒体批用更长等待窗,
            # 见 _settle_for——先等对方补文字,等不到就带着识别出的图意回)。群聊媒体不触发(没法@)。
            media_like = (not is_group) and m["type"] in (3, 34, 43)
            # 战斗模式：该会话逐条回击，不看是否 @/引用。
            # 管理员、以及本群优先成员（如老婆）的消息不打。
            if text_like and battle_mode.is_on(chat) and not m["is_self"] \
                    and not admin_commands.is_admin(m.get("sender"), rules) \
                    and not _is_priority_sender(m, rules, chat):
                enqueue_pending(chat, m, msgs, _BATTLE_RULE, time.time())
                log(f"[战斗模式] {chat} +1条 → 回击队列")
                continue
            # 持续模式：该会话不看 @/引用，每条文字都进正常人设的回复队列。
            if text_like and continuous_mode.is_on(chat) and not m["is_self"]:
                continuous_mode.touch(chat, time.time())
                enqueue_pending(chat, m, msgs, _CONTINUOUS_RULE, time.time())
                log(f"[持续模式] {chat} +1条 → 回复队列")
                continue
            for rule in rules.get("rules", []):
                mt = (rule.get("match") or {}).get("type")
                is_cat_rule = mt in ("category", "types")
                if not is_cat_rule and not (text_like or media_like):
                    continue           # 传统文字规则不作用于其余非文字消息(系统类等)
                g = match_rule(rule, m, is_group, chat=chat, rules=rules)
                if g is None:
                    continue
                if rule.get("action", {}).get("type") == "reply_ai":
                    # 攒进待回队列，去抖后一次性回
                    p = enqueue_pending(chat, m, msgs, rule, time.time())
                    log(f"[攒:{rule['name']}] {chat} +1条(共{len(p['msgs'])})")
                else:
                    enqueue_pending(chat, m, msgs, rule, time.time())
                break
        # Slow proactive generation/UI never holds up polling other contacts.
        if chat in watch_set and chat not in _proactive_busy:
            _proactive_busy.add(chat)
            _proactive_pool.submit(_proactive_worker, chat, msgs, rules, state, log, now, sessions.capture())
    save_pending()
    save_state(state)  # cursor only advances durably after pending has committed
    # 去抖：对方停顿够久 → 综合最近这批消息回一次
    for chat in list(_pending.keys()):
        if chat in _processing:
            continue
        p = _pending[chat]
        if not p.get("msgs"):
            _pending.pop(chat, None)
            continue
        elapsed = time.time() - p.get("first_seen", p.get("last_seen", 0))
        if elapsed >= _settle_for(p["msgs"], rules) * p.get("_settle_factor", 1.0):
            # 纯语音批：微信「转文字」是异步写库的，批次快照定格时可能还没有转写。
            # 触发前先按库里最新转写补进快照；仍缺且未开自带 STT，就在宽限期内继续等，
            # 别急着回落到"这条语音我没能读取"。
            if elapsed < VOICE_GRACE and _voice_batch_waiting(chat, p["msgs"]):
                continue
            # 纯图片/视频不回复。原图还没下完时先留在队列，下完或等到宽限后再静默跳过。
            # 同一批次里已经有文字：5 秒到了就按文字回，不等原图。
            inbound = [m for m in p["msgs"] if not m.get("is_self")]
            if any(m.get("type") in (3, 43) for m in inbound) and not any(
                    reply_policy._has_reply_text(m) for m in inbound):
                if elapsed < IMAGE_GRACE and _image_batch_waiting(chat, p["msgs"]):
                    continue
            _is_battle = (p.get("rule") or {}).get("name") == "战斗模式"
            if _is_battle and not humanize.battle_ready(chat, now):
                continue
            trig = p["msgs"][-1]
            if not p.get('send_status'):
                log(f"[待回复批次] {chat} 综合 {len(p['msgs'])} 条")
            if _is_battle:
                humanize.battle_mark(chat, now)
            # Freeze this batch and hand slow model/UI work to a worker. New
            # inbound messages can immediately create the next batch.
            send_ledger.Ledger().hold_reply(chat, p)
            _pending.pop(chat, None)
            _processing.add(chat)
            process_futures.append(_process_pool.submit(_process_worker, chat, p, rules, log))
    # 群消息跟发(接龙/+1)——与上面的回复逻辑并行独立，互不影响
    try:
        run_follow(rules, state, log)
    except Exception as e:  # noqa: BLE001
        log(f"[跟发] error: {e}")
    save_pending()
    save_state(state)
    return process_futures


def _process_worker(chat, p, rules, log):
    try:
        process_pending(chat, p, rules, log)
    finally:
        if sessions.valid(p.get('session')) and p.get('send_status') not in ('confirmed', 'submitted', 'skipped'):
            if chat not in _pending:
                _pending[chat] = p
            else:
                send_ledger.Ledger().hold_reply(chat, p)
            save_pending()
        _processing.discard(chat)


def main():
    rules = load_rules()
    state = load_state()
    load_pending()
    once = "--once" in sys.argv
    print(f"[bot] 监听 {rules.get('watch')}, include_self={rules.get('include_self')}, "
          f"规则 {len(rules.get('rules', []))} 条")
    if once:
        run_once(rules, state)
        return
    from core import reply_inbox
    reply_inbox.start(lambda: True)
    interval = rules.get("poll_interval", 5)
    while True:
        try:
            if state.get("_session") != sessions.observe():
                state = load_state()
                load_pending()
            rules = load_rules()          # 热加载规则
            run_once(rules, state)
        except Exception as e:            # noqa: BLE001
            print("[bot] error:", e)
        time.sleep(interval)


if __name__ == "__main__":
    main()
