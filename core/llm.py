"""统一 LLM 客户端：支持 Claude / GPT / Grok 三套独立中转，走可选代理。
仅用标准库 urllib，避免额外依赖。配置读 llm_config.json。
Claude 走 Anthropic Messages；GPT 与 Grok 走 OpenAI 兼容 Chat Completions。
"""
import contextlib
import contextvars
import json
import logging
import threading
import uuid
from collections import deque
import os
import sys
import urllib.request
from urllib.error import HTTPError

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import config  # noqa: E402

# 可用 WXBOT_LLM_CONFIG 指定(容器部署时放到持久化卷里)
CONFIG_FILE = os.environ.get("WXBOT_LLM_CONFIG") or \
    os.path.join(config.PROJECT_DIR, "llm_config.json")

# 有些中转在 Cloudflare 后面，按 UA 拦截(error 1010)，用浏览器 UA 绕过
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36")


def _file_cfg():
    if os.path.exists(CONFIG_FILE):
        with open(CONFIG_FILE, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    return None


def _configured(cfg):
    """这份配置里有没有能拿来聊天的密钥。没有就算「这个号还没设置」，改用全局。"""
    if not isinstance(cfg, dict) or not cfg:
        return False
    for p in ("claude", "gpt", "grok"):
        block = cfg.get(p)
        if isinstance(block, dict) and (block.get("api_key") or "").strip():
            return True
    if (cfg.get("api_key") or "").strip():
        return True
    image = cfg.get("image")
    if isinstance(image, dict) and (image.get("api_key") or "").strip():
        return True
    return False


def account_configured():
    """本号 llm_config.json 自己有密钥。全局页要用这个判断要不要盖掉本号。"""
    try:
        return _configured(_file_cfg())
    except (OSError, ValueError):
        return False


def load_cfg():
    """本号文件有密钥就用本号。没有文件、空文件、或只有模型名没有密钥时，用控制台的全局配置。
    公共设置页把 WXBOT_GLOBAL_HOME=1，文件本身就是全局，不再去远端读。"""
    own = None
    try:
        own = _file_cfg()
    except (OSError, ValueError):
        own = None
    if _configured(own) or os.environ.get("WXBOT_GLOBAL_HOME") == "1":
        return own or {}
    from core import shared_config
    shared = shared_config.load("llm_config.json")
    if _configured(shared):
        return shared
    return own or {}


def config_scope():
    own = None
    try:
        own = _file_cfg()
    except (OSError, ValueError):
        own = None
    if _configured(own):
        return "account"
    from core import shared_config
    if _configured(shared_config.load("llm_config.json")):
        return "global"
    return "account" if own else "global"


class ConfigError(ValueError):
    """页面提交的模型配置字段不对。"""


def apply_config(cfg, body):
    """把页面提交合并进 cfg 并写回。密钥留空不覆盖。字段不对时抛 ConfigError。"""
    if not isinstance(body, dict):
        raise ConfigError("配置必须是对象")
    cfg = dict(cfg or {})
    for k in ("provider", "vision_provider", "tools_provider"):
        choices = PROVIDERS if k == "provider" else ("",) + PROVIDERS
        if k in body and body[k] not in choices:
            raise ConfigError("不支持的 provider")
    if "tools_model" in body and not isinstance(body["tools_model"], str):
        raise ConfigError("工具模型必须是文本")
    if "image" in body:
        sub = body["image"]
        if not isinstance(sub, dict):
            raise ConfigError("生图配置必须是对象")
        follow = (sub.get("follow") or "").strip()
        if follow not in IMAGE_FOLLOWS:
            raise ConfigError("不支持的生图中转")
        quality = (sub.get("quality") or "").strip()
        if quality and quality not in IMAGE_QUALITIES:
            raise ConfigError("不支持的生图质量")
        if sub.get("model") is not None and not isinstance(sub.get("model"), str):
            raise ConfigError("生图模型必须是文本")
        cur = dict(cfg.get("image") if isinstance(cfg.get("image"), dict) else {})
        if "follow" in sub:
            cur["follow"] = follow
        if sub.get("base_url") is not None:
            cur["base_url"] = sub["base_url"].strip()
        if sub.get("model") is not None:
            cur["model"] = sub["model"].strip()
        if quality:
            cur["quality"] = quality
        if sub.get("api_key"):
            cur["api_key"] = sub["api_key"].strip()
        cfg["image"] = cur
        cfg["image_model"] = cur.get("model") or cfg.get("image_model", "")
        if cur.get("quality"):
            cfg["image_quality"] = cur["quality"]
    for k in ("tools_provider", "tools_model"):
        if k in body:
            cfg[k] = body[k].strip()
    for k in ("grok_reasoning_effort", "gpt_reasoning_effort"):
        if k in body:
            v = (body[k] or "").strip().lower()
            if v not in REASONING_EFFORTS:
                raise ConfigError("不支持的 reasoning：" + v)
            cfg[k] = v
    for k in ("provider", "vision_provider", "proxy", "max_tokens", "temperature"):
        if k in body:
            cfg[k] = body[k]
    for p in PROVIDERS:
        sub = body.get(p)
        if isinstance(sub, dict):
            cur = dict(cfg.get(p) if isinstance(cfg.get(p), dict) else {})
            if sub.get("base_url") is not None:
                cur["base_url"] = sub["base_url"].strip()
            if sub.get("model"):
                cur["model"] = sub["model"].strip()
            if sub.get("api_key"):
                cur["api_key"] = sub["api_key"].strip()
            cfg[p] = cur
    save_cfg(cfg)
    return cfg


def save_cfg(cfg):
    """整份写回本号文件。导入别的微信的配置时用,调用方负责内容是一份完整配置。"""
    parent = os.path.dirname(CONFIG_FILE)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = CONFIG_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CONFIG_FILE)


PROVIDERS = ("claude", "gpt", "grok")
_DEFAULT_MODELS = {
    "claude": "claude-sonnet-5",
    "gpt": "gpt-4o",
    "grok": "grok-4.5",
}
_DEFAULT_BASE = {
    "claude": "https://api.anthropic.com",
    "gpt": "https://api.openai.com/v1",
    "grok": "https://api.x.ai/v1",
}


def with_model(cfg, provider=None, model=None):
    """返回 cfg 副本,把主 provider 和/或 model 覆盖掉(按会话覆盖用)。
    model 写到 creds() 会读的位置:该 provider 有独立中转块(dict)就改块里的 model,
    否则改扁平字段(claude→model, gpt→gpt_model, grok→grok_model)。只动聊天主模型,
    不碰 vision/stt/image。"""
    if provider not in PROVIDERS and not model:
        return cfg
    out = dict(cfg)
    p = provider if provider in PROVIDERS else out.get("provider", "claude")
    if provider in PROVIDERS:
        out["provider"] = provider
    if model:
        if isinstance(out.get(p), dict):
            out[p] = {**out[p], "model": model}
        elif p == "gpt":
            out["gpt_model"] = model
        elif p == "grok":
            out["grok_model"] = model
        else:
            out["model"] = model
    return out


# 按会话的聊天模型覆盖:bot._ai_reply/greet 在该会话回复期间 push,chat()/chat_tools()
# 自动套用;只影响聊天补全,战斗模式等显式 cfg 不受影响(回复路径自己判断不 push)。
_reply_override = contextvars.ContextVar("reply_model_override", default=None)


def push_reply_model(provider=None, model=None):
    """开始一段「本会话用这个聊天模型」。返回 token,结束时 pop_reply_model(token)。"""
    if provider not in PROVIDERS and not model:
        return None
    return _reply_override.set({"provider": provider if provider in PROVIDERS else None, "model": model or None})


def pop_reply_model(token):
    if token is not None:
        _reply_override.reset(token)


@contextlib.contextmanager
def use_session_model(chat):
    """这个会话单独设了聊天模型时，套到本段里的 chat()/chat_tools()。
    没设置、战斗模式、或读配置失败时不动，调用方继续用全局模型。"""
    ov = {}
    if chat:
        try:
            from core import battle_mode, personalization
            if not battle_mode.is_on(chat):
                ov = personalization.get(chat).get("llm") or {}
        except Exception:  # noqa: BLE001
            ov = {}
    token = push_reply_model(ov.get("provider"), ov.get("model")) if (ov.get("provider") or ov.get("model")) else None
    try:
        yield ov
    finally:
        pop_reply_model(token)


def _apply_reply_override(cfg):
    ov = _reply_override.get()
    return with_model(cfg, ov.get("provider"), ov.get("model")) if ov else cfg


def _default_model(provider):
    return _DEFAULT_MODELS.get(provider, "gpt-4o")


def _default_base(provider):
    return _DEFAULT_BASE.get(provider, "https://api.openai.com/v1")


def _api_key(cfg_or_sub, provider=""):
    key = (cfg_or_sub.get("api_key") if isinstance(cfg_or_sub, dict) else "") or ""
    if key:
        return key
    if provider == "grok":
        return os.environ.get("XAI_API_KEY") or os.environ.get("WXBOT_LLM_KEY", "")
    return os.environ.get("WXBOT_LLM_KEY", "")


def creds(cfg, provider):
    """取某 provider 的凭据 (base_url, api_key, model)。

    支持【独立中转】：cfg 里 cfg['claude']/cfg['gpt']/cfg['grok'] 各含 base_url/api_key/model。
    没有独立配置时退回扁平旧字段(单中转)：base_url/api_key/(model 或 gpt_model)。
    按会话切到 Grok 时，全局往往只配了 GPT/Claude 中转。Grok 块缺密钥就借用已配置中转的
    地址和密钥，模型仍用本会话指定的 id。
    """
    sub = cfg.get(provider)
    if isinstance(sub, dict) and (sub.get("api_key") or sub.get("base_url")):
        base = (sub.get("base_url") or cfg.get("base_url") or "").rstrip("/")
        key = _api_key(sub, provider)
        model = sub.get("model") or _default_model(provider)
        return base, key, model
    if provider == "grok":
        for donor_name in ("gpt", "claude"):
            donor = cfg.get(donor_name)
            if isinstance(donor, dict) and (donor.get("api_key") or donor.get("base_url")):
                base = (donor.get("base_url") or cfg.get("base_url") or "").rstrip("/")
                key = _api_key(donor, "grok")
                # 会话覆盖写在 grok 块的 model 上。块里只有模型、没有密钥时，
                # 上面的独立中转分支进不去，这里必须先读块里的 model，否则会掉回默认 grok-4.5。
                block = cfg.get("grok") if isinstance(cfg.get("grok"), dict) else {}
                model = block.get("model") or cfg.get("grok_model") or _default_model(provider)
                return base, key, model
    base = (cfg.get("base_url") or "").rstrip("/")
    key = _api_key(cfg, provider)
    if provider == "claude":
        model = cfg.get("model") or _default_model(provider)
    elif provider == "grok":
        model = cfg.get("grok_model") or cfg.get("model") or _default_model(provider)
    else:
        model = cfg.get("gpt_model") or cfg.get("model") or _default_model(provider)
    return base, key, model


# Adapter protocol support, not a claim about any gateway model's capabilities.
TOOL_PROVIDERS = frozenset(PROVIDERS)
_ROUTE_LOG = deque(maxlen=100)
_ROUTE_LOCK = threading.Lock()


class CapabilityError(RuntimeError):
    pass


def route_info(cfg, purpose="chat"):
    independent = purpose == "tools" and bool(cfg.get("tools_provider") or cfg.get("tools_model"))
    provider = (cfg.get("tools_provider") if purpose == "tools" else None) or cfg.get("provider", "claude")
    _, _, model = creds(cfg, provider)
    if purpose == "tools":
        model = cfg.get("tools_model") or model
    return {"provider": provider, "model": model, "independent": bool(independent),
            "adapter_supports_tools": provider in TOOL_PROVIDERS}


def route_diagnostics():
    with _ROUTE_LOCK:
        return list(_ROUTE_LOG)


def _request_route(provider, model, phase, request_id):
    # Allowlist only: never headers, endpoint, exception body or private prompt.
    rec = {"request_id": request_id, "phase": phase, "provider": provider, "model": model}
    with _ROUTE_LOCK:
        _ROUTE_LOG.append(rec)
    logging.getLogger(__name__).info("llm_route %s", json.dumps(rec, ensure_ascii=False))


def _opener(proxy):
    if proxy:
        h = urllib.request.ProxyHandler({"http": proxy, "https": proxy})
        return urllib.request.build_opener(h)
    return urllib.request.build_opener()


REASONING_EFFORTS = ("none", "low", "medium", "high", "xhigh")


def reasoning_effort(provider, cfg=None):
    """Grok/GPT 的 reasoning_effort。none=不发送该字段（适合非推理模型）。"""
    cfg = cfg or {}
    if provider == "grok":
        v = (cfg.get("grok_reasoning_effort") or "low").strip().lower()
    elif provider == "gpt":
        v = (cfg.get("gpt_reasoning_effort") or "low").strip().lower()
    else:
        return ""
    return v if v in REASONING_EFFORTS else "low"


def _compat_extras(provider, cfg):
    effort = reasoning_effort(provider, cfg)
    if not effort or effort == "none":
        return {}
    return {"reasoning_effort": effort}


def _openai_text(r):
    msg = ((r.get("choices") or [{}])[0].get("message") or {})
    return (msg.get("content") or "").strip()


def _chat_truncated(provider, response):
    if provider == "claude":
        return response.get("stop_reason") == "max_tokens"
    choice = (response.get("choices") or [{}])[0]
    return choice.get("finish_reason") in ("length", "max_tokens")


def _post(url, headers, body, proxy, timeout=60, retries=3):
    import time
    import urllib.error
    data = json.dumps(body).encode("utf-8")
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
        try:
            with _opener(proxy).open(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except HTTPError as e:
            if (e.code >= 500 or e.code == 429) and attempt < retries:
                # 网关抖动(502/503/504)或并发限流(429)重试；429 退避更久
                time.sleep((3.0 if e.code == 429 else 1.5) * (attempt + 1))
                continue
            detail = ""
            try:
                detail = (e.read() or b"").decode("utf-8", "ignore")[:240]
            except Exception:
                detail = ""
            raise RuntimeError(
                f"模型接口 HTTP {e.code}；未切换 provider/model"
                + (f"：{detail}" if detail else "")) from None
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            if attempt < retries:                         # 超时/连接抖动重试
                time.sleep(1.5 * (attempt + 1))
                continue
            raise RuntimeError("模型接口连接失败；未切换 provider/model") from None


def _endpoint(base, tail):
    """拼接端点，避免重复 /v1。tail 如 'messages' 或 'chat/completions'。
    base 可填到域名(补 /v1/<tail>)、带 /v1(补 /<tail>)、或完整端点(原样)。"""
    base = base.rstrip("/")
    if base.endswith(tail):
        return base
    if base.endswith("/v1"):
        return base + "/" + tail
    return base + "/v1/" + tail


def _transient_chat_error(err):
    text = str(err)
    if "content policy" in text.lower() or "HTTP 403" in text:
        return False
    return any(s in text for s in ("HTTP 500", "HTTP 502", "HTTP 503", "HTTP 504", "HTTP 429", "连接失败"))


def _chat_once(system, messages, cfg, provider):
    """打一轮指定 provider，不含跨模型回退。"""
    if provider not in PROVIDERS:
        raise CapabilityError("所选 provider 没有聊天适配器")
    proxy = cfg.get("proxy") or None
    max_tokens = cfg.get("max_tokens") or 600
    temperature = cfg.get("temperature", 0.9)
    base, key, model = creds(cfg, provider)
    if not key:
        raise RuntimeError(f"未配置 {provider} 的 api_key（在 AI 设置里填该套中转）")
    _request_route(provider, model, "chat", uuid.uuid4().hex)
    timeout = 20 if cfg.get("probe") else (90 if provider == "grok" else 60)
    retries = 0 if (cfg.get("single_attempt") or cfg.get("probe")) else (1 if provider == "grok" else 3)
    if provider == "claude":
        body = {"model": model, "max_tokens": max_tokens,
                "system": system, "messages": messages}
        if temperature is not None and cfg.get("send_temperature"):
            body["temperature"] = temperature
        headers = {"content-type": "application/json", "x-api-key": key,
                   "authorization": f"Bearer {key}",
                   "anthropic-version": "2023-06-01", "user-agent": UA}
        url = _endpoint(base or _default_base(provider), "messages")
        r = _post(url, headers, body, proxy, timeout=timeout, retries=retries)
        parts = r.get("content", [])
        text = "".join(p.get("text", "") for p in parts if p.get("type") == "text").strip()
        return text, _chat_truncated(provider, r)
    url = _endpoint(base or _default_base(provider), "chat/completions")
    msgs = ([{"role": "system", "content": system}] if system else []) + messages
    body = {"model": model, "max_tokens": max_tokens, "messages": msgs}
    body.update(_compat_extras(provider, cfg))
    if temperature is not None and cfg.get("send_temperature"):
        body["temperature"] = temperature
    headers = {"content-type": "application/json", "authorization": f"Bearer {key}",
               "user-agent": UA}
    r = _post(url, headers, body, proxy, timeout=timeout, retries=retries)
    return _openai_text(r), _chat_truncated(provider, r)


def chat(system, messages, cfg=None):
    """messages: [{"role":"user"/"assistant","content":str}]，返回回复文本。
    provider 决定用 claude / gpt / grok 哪套独立中转(见 creds)。
    主模型是 grok 时：本模型已含一次重试；仍 5xx/超时则再用 GPT 打一轮。"""
    cfg = _apply_reply_override(cfg or load_cfg())   # 按会话模型覆盖(若有)
    provider = cfg.get("provider", "claude")
    try:
        text, truncated = _chat_once(system, messages, cfg, provider)
    except Exception as err:
        if (provider != "grok" or cfg.get("probe") or cfg.get("single_attempt")
                or cfg.get("no_gpt_fallback") or not _transient_chat_error(err)):
            raise
        _, gpt_key, _ = creds(cfg, "gpt")
        if not gpt_key:
            raise
        text, truncated = _chat_once(system, messages, cfg, "gpt")
        provider = "gpt"
    if cfg.get("probe") or (cfg.get("max_tokens") or 600) <= 64:
        return text
    rounds = 0
    while truncated and text and rounds < 2:
        rounds += 1
        more, truncated = _chat_once(
            system,
            list(messages) + [
                {"role": "assistant", "content": text},
                {"role": "user", "content": "从被截断处接着写完，不要重复已写内容，只输出续写。"},
            ],
            cfg, provider)
        if not more:
            break
        text = (text.rstrip() + more).strip()
    return text


def chat_tools(system, messages, tools, dispatch, cfg=None, max_rounds=6):
    """One explicit route for all tool rounds and finalization; no credential-based fallback.

    tools_provider/tools_model override the main route only when explicitly set.
    GPT/Grok use Chat Completions function calls; Claude uses Messages tool blocks.
    Gateway rejection propagates as a limitation/error, never as another model's reply.
    """
    cfg = _apply_reply_override(load_cfg() if cfg is None else cfg)   # 按会话模型覆盖
    route = route_info(cfg, "tools")
    provider, model = route["provider"], route["model"]
    if provider not in TOOL_PROVIDERS:
        raise CapabilityError("所选 provider 的适配器不支持工具调用；请显式配置支持的工具路由")
    base, key, _ = creds(cfg, provider)
    if not key:
        raise CapabilityError("所选工具 provider 未配置凭据；未使用其他 provider")
    proxy = cfg.get("proxy") or None
    rid = uuid.uuid4().hex
    headers = {"content-type": "application/json", "authorization": f"Bearer {key}", "user-agent": UA}
    if provider == "claude":
        headers.update({"x-api-key": key, "anthropic-version": "2023-06-01"})
        url = _endpoint(base or _default_base(provider), "messages")
        convo = list(messages)
    else:
        url = _endpoint(base or _default_base(provider), "chat/completions")
        convo = ([{"role": "system", "content": system}] if system else []) + list(messages)
    allowed = {t["name"] for t in tools}

    def invoke(name, args):
        if name not in allowed or not isinstance(args, dict):
            return "[工具请求无效或未授权]"
        try:
            return str(dispatch(name, args))[:6000]
        except Exception:
            return "[工具执行失败]"       # do not relay exceptions containing private inputs

    turn = 0
    while turn <= max_rounds:
        final = turn == max_rounds
        body = {"model": model, "max_tokens": cfg.get("max_tokens") or 800, "messages": convo}
        body.update(_compat_extras(provider, cfg))
        if cfg.get("send_temperature") and cfg.get("temperature") is not None:
            body["temperature"] = cfg["temperature"]
        if provider == "claude":
            body["system"] = system
            if not final:
                body["tools"] = tools
        elif not final:
            body["tools"] = [{"type": "function", "function": {
                "name": t["name"], "description": t.get("description", ""),
                "parameters": t["input_schema"]}} for t in tools]
        _request_route(provider, model, "tools_final" if final else "tools_round", rid)
        r = _post(url, headers, body, proxy, timeout=90 if provider == "grok" else 60,
                  retries=1 if provider == "grok" else 3)
        if provider == "claude":
            content = r.get("content", [])
            calls = [c for c in content if c.get("type") == "tool_use"]
            text = "".join(c.get("text", "") for c in content if c.get("type") == "text").strip()
            if calls and not final:
                convo.append({"role": "assistant", "content": content})
                convo.append({"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": c["id"],
                     "content": invoke(c.get("name"), c.get("input"))} for c in calls]})
                turn += 1
                continue
        else:
            msg = r["choices"][0]["message"]
            calls = msg.get("tool_calls") or []
            text = _openai_text(r)
            if calls and not final:
                convo.append({"role": "assistant", "content": msg.get("content"), "tool_calls": calls})
                for c in calls:
                    fn = c.get("function") or {}
                    try:
                        args = json.loads(fn.get("arguments", ""))
                    except (ValueError, TypeError):
                        args = None
                    out = invoke(fn.get("name"), args) if c.get("type") == "function" else "[不支持的工具类型]"
                    convo.append({"role": "tool", "tool_call_id": c["id"], "content": out})
                turn += 1
                continue
        if calls:
            raise CapabilityError("工具轮数已用尽，模型仍请求工具；未切换模型或继续执行工具")
        if text:
            _request_route(provider, model, "tools_reply", rid)
            return text
        if final:
            break
        turn = max_rounds  # empty response: one explicit finalization, not repeated tool rounds
    raise CapabilityError("所选工具模型未返回有效最终回复；未切换模型")


def embed(texts, cfg=None):
    """可选：文本向量化。多数中转不支持(404)→返回 None，RAG 退回 FTS5/BM25。"""
    cfg = cfg or load_cfg()
    if not cfg.get("enable_embed"):
        return None
    base = (cfg.get("embed_base_url") or cfg.get("base_url") or "").rstrip("/")
    key = cfg.get("embed_api_key") or cfg.get("api_key") or ""
    model = cfg.get("embed_model", "text-embedding-3-small")
    proxy = cfg.get("proxy") or None
    if not base or not key:
        return None
    try:
        r = _post(_endpoint(base, "embeddings"),
                  {"content-type": "application/json",
                   "authorization": f"Bearer {key}", "user-agent": UA},
                  {"model": model, "input": texts}, proxy)
        return [d["embedding"] for d in r.get("data", [])] or None
    except Exception:  # noqa: BLE001
        return None


def describe_image(img_bytes, media_type="image/jpeg",
                   prompt="用一句中文简短、客观地描述这张图片的主要内容（是什么/在做什么），不要评论、不要猜测。",
                   cfg=None, strict=False):
    """让多模态模型看图并返回一句中文描述。支持 Claude / GPT / Grok 视觉。
    视觉用哪套中转：cfg['vision_provider'] 指定，缺省跟随主 provider。"""
    import base64
    cfg = cfg or load_cfg()
    provider = cfg.get("vision_provider") or cfg.get("provider", "claude")
    proxy = cfg.get("proxy") or None
    base, key, model0 = creds(cfg, provider)
    if not key:
        if strict:
            raise CapabilityError("媒体接口未配置")
        return None
    b64 = base64.b64encode(img_bytes).decode()
    try:
        if provider == "claude":
            model = cfg.get("vision_model") or model0
            body = {"model": model, "max_tokens": 300, "messages": [{"role": "user",
                    "content": [{"type": "text", "text": prompt},
                                {"type": "image", "source": {"type": "base64",
                                 "media_type": media_type, "data": b64}}]}]}
            headers = {"content-type": "application/json", "x-api-key": key,
                       "authorization": f"Bearer {key}",
                       "anthropic-version": "2023-06-01", "user-agent": UA}
            url = _endpoint(base or _default_base(provider), "messages")
            r = _post(url, headers, body, proxy)
            return "".join(p.get("text", "") for p in r.get("content", [])
                           if p.get("type") == "text").strip() or None
        # OpenAI / Grok 视觉
        model = cfg.get("vision_model") or model0
        url = _endpoint(base or _default_base(provider), "chat/completions")
        body = {"model": model, "max_tokens": 300, "messages": [{"role": "user",
                "content": [{"type": "text", "text": prompt},
                            {"type": "image_url", "image_url": {
                             "url": f"data:{media_type};base64,{b64}"}}]}]}
        headers = {"content-type": "application/json",
                   "authorization": f"Bearer {key}", "user-agent": UA}
        body.update(_compat_extras(provider, cfg))
        r = _post(url, headers, body, proxy, timeout=20 if cfg.get("probe") else (90 if provider == "grok" else 60),
                  retries=0 if cfg.get("probe") else 1)
        return _openai_text(r) or None
    except Exception:
        if strict:
            raise RuntimeError("媒体接口请求或响应失败") from None
        return None


def transcribe(audio_bytes, filename="voice.mp3", content_type="audio/mpeg", cfg=None, strict=False):
    """语音转文字(whisper 兼容端点)。需在 llm_config.json 里 enable_stt=true 并配置
    stt_base_url/stt_api_key/stt_model。未配置或失败返回 None。"""
    import uuid
    cfg = cfg or load_cfg()
    if not cfg.get("enable_stt"):
        if strict:
            raise CapabilityError("语音转写未启用")
        return None
    base = (cfg.get("stt_base_url") or cfg.get("base_url") or "").rstrip("/")
    key = cfg.get("stt_api_key") or cfg.get("api_key") or ""
    model = cfg.get("stt_model", "whisper-1")
    proxy = cfg.get("proxy") or None
    if not base or not key:
        if strict:
            raise CapabilityError("语音接口未配置")
        return None
    bnd = "----wxbot" + uuid.uuid4().hex
    body = (f"--{bnd}\r\nContent-Disposition: form-data; name=\"model\"\r\n\r\n"
            f"{model}\r\n").encode()
    body += (f"--{bnd}\r\nContent-Disposition: form-data; name=\"file\"; "
             f"filename=\"{filename}\"\r\nContent-Type: {content_type}\r\n\r\n"
             ).encode() + audio_bytes + b"\r\n"
    body += (f"--{bnd}--\r\n").encode()
    url = _endpoint(base, "audio/transcriptions")
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "authorization": f"Bearer {key}", "user-agent": UA,
        "content-type": f"multipart/form-data; boundary={bnd}"})
    try:
        with _opener(proxy).open(req, timeout=90) as resp:
            r = json.loads(resp.read().decode("utf-8"))
        return (r.get("text") or "").strip() or None
    except Exception:
        if strict:
            raise RuntimeError("媒体接口请求或响应失败") from None
        return None


IMAGE_FOLLOWS = ("", "gpt", "grok")
IMAGE_QUALITIES = ("low", "standard", "medium", "auto")


def image_block(cfg):
    return cfg.get("image") if isinstance(cfg.get("image"), dict) else {}


def image_follow(cfg):
    follow = (image_block(cfg).get("follow") or "").strip()
    return follow if follow in PROVIDERS else ""


def image_quality(cfg):
    sub = image_block(cfg)
    quality = sub.get("quality") or cfg.get("image_quality") or "low"
    return quality if isinstance(quality, str) and quality.strip() else "low"


def image_creds(cfg):
    """取【画图专用】凭据 (base_url, api_key, model)。

    优先用独立的画图中转 cfg['image'] = {base_url, api_key, model, follow}。
    follow=gpt/grok 时用该聊天中转的 URL/key，模型仍用 image.model。
    没配独立块时，退回 gpt 那套凭据 + cfg['image_model']（默认 gpt-image-1）。
    """
    sub = image_block(cfg)
    follow = image_follow(cfg)
    if follow:
        base, key, _ = creds(cfg, follow)
        default = "grok-imagine-image" if follow == "grok" else "gpt-image-1"
        model = sub.get("model") or cfg.get("image_model") or default
        return base, key, model
    if sub.get("api_key") or sub.get("base_url"):
        base = (sub.get("base_url") or "").rstrip("/")
        key = sub.get("api_key") or ""
        model = sub.get("model") or cfg.get("image_model") or "gpt-image-1"
        return base, key, model
    base, key, _ = creds(cfg, "gpt")
    model = cfg.get("image_model") or "gpt-image-1"
    return base, key, model


def image_info(cfg):
    base, key, model = image_creds(cfg)
    return {"follow": image_follow(cfg), "base_url": base, "model": model,
            "quality": image_quality(cfg), "has_key": bool(key)}


def _image_bytes_from_response(r, proxy):
    import base64
    d = (r.get("data") or [{}])[0]
    if d.get("b64_json"):
        return base64.b64decode(d["b64_json"])
    if d.get("url"):
        req = urllib.request.Request(d["url"], headers={"user-agent": UA})
        with _opener(proxy).open(req, timeout=120) as resp:
            return resp.read()
    raise RuntimeError("图像生成返回为空")


def _grok_image_unavailable(err):
    text = str(err or "")
    return "HTTP 503" in text or "No eligible Grok me" in text or "No eligible Grok media" in text


def _post_image(prompt, size, cfg, reference, base, key, model, grok_image, quality):
    import base64
    proxy = cfg.get("proxy") or None
    if not key:
        raise RuntimeError("未配置画图中转的 api_key（llm_config.json 的 image 块或 gpt 块）")
    headers = {"content-type": "application/json",
               "authorization": f"Bearer {key}", "user-agent": UA}
    if reference and not grok_image:
        url = _endpoint(base or "https://api.openai.com/v1", "images/edits")
        body = {"model": model, "prompt": prompt, "n": 1, "size": size, "quality": quality,
                "image": "data:image/jpeg;base64," + base64.b64encode(reference).decode()}
        try:
            r = _post(url, headers, body, proxy, timeout=25, retries=0)
            return _image_bytes_from_response(r, proxy)
        except Exception:
            pass
    url = _endpoint(base or "https://api.openai.com/v1", "images/generations")
    if grok_image:
        body = {"model": model, "prompt": prompt, "n": 1,
                "aspect_ratio": "1:1", "response_format": "b64_json"}
        if quality and quality != "standard":
            body["quality"] = quality
    else:
        body = {"model": model, "prompt": prompt, "n": 1, "size": size,
                "quality": quality}
    r = _post(url, headers, body, proxy, timeout=45, retries=0)
    return _image_bytes_from_response(r, proxy)


def gen_image(prompt, size="1024x1024", cfg=None, reference=None):
    """文生图：调 OpenAI 兼容的 images/generations，返回图片 bytes(PNG/JPEG)。

    凭据经 image_creds()：优先独立画图中转 cfg['image']，否则退回 gpt 那套 + image_model。
    Grok 中转 503 / 无可用 media 账号时，改用 GPT 的 gpt-image-1 再画一次。
    """
    cfg = cfg or load_cfg()
    base, key, model = image_creds(cfg)
    quality = image_quality(cfg)
    grok_image = "imagine" in (model or "") or image_follow(cfg) == "grok"
    try:
        return _post_image(prompt, size, cfg, reference, base, key, model, grok_image, quality)
    except Exception as e:
        if not grok_image or not _grok_image_unavailable(e):
            raise
        gpt_base, gpt_key, _ = creds(cfg, "gpt")
        gpt_model = (image_block(cfg).get("gpt_fallback_model")
                     or cfg.get("gpt_image_model") or "gpt-image-1")
        if not gpt_key:
            raise
        log = logging.getLogger("wxbot.llm")
        log.warning("Grok image unavailable (%s); falling back to %s", e, gpt_model)
        return _post_image(prompt, size, cfg, reference, gpt_base, gpt_key, gpt_model,
                           False, "low")


def available():
    cfg = load_cfg()
    provider = cfg.get("provider", "claude")
    return provider in PROVIDERS and bool(creds(cfg, provider)[1])


if __name__ == "__main__":
    print("provider:", load_cfg().get("provider"), "configured:", available())
    if available():
        print(chat("你是一个只会说'喵'的猫。", [{"role": "user", "content": "你好"}]))
