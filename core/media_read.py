"""Media evidence for replies. No UI interaction, key refresh or feature activation."""
import io
import json
import os
import time
from dataclasses import dataclass

from core import imgdec, media, llm

# 图片/视频刚收到时,微信要几秒才把 .dat 下到磁盘(实测约 3~4 秒)。机器人收到就回复,
# 那一刻字节还没落地 → 读空 →「没读到图」。回复前最多等这么久让它下完再读(语音是本地的,不等)。
DOWNLOAD_WAIT = float(os.environ.get("WXBOT_MEDIA_WAIT", "7"))   # 秒,0=不等(老行为)
DOWNLOAD_POLL = 0.8


def _fetch_media(getter, chat, local_id, allow_wait):
    """取媒体字节;图片/视频没下完就隔一会儿重试,直到拿到或超时。返回 (data, mime)。"""
    deadline = time.monotonic() + (DOWNLOAD_WAIT if allow_wait else 0)
    while True:
        try:
            data, mime = getter(chat, local_id)
        except (OSError, TypeError, ValueError):
            data, mime = None, "file_unavailable"
        if data or time.monotonic() >= deadline:
            return data, mime
        time.sleep(DOWNLOAD_POLL)


HONESTY = (
    "\n【媒体真实性】只有标注「已解析」的媒体才有可引用的内容；视频封面不是完整视频。"
    "只写成 [图片]/[语音]/[视频]（没有「已解析」）的媒体内容未知，禁止声称看过/听懂，禁止描述、推测具体场景或声音。"
    "同批有文字就正常回应文字，必要时简短说明媒体没读到。"
    "绝不要把 [图片]/[语音]/[视频] 这类标签或任何方括号内部标注当成要发的话原样发出去；"
    "不要向用户暴露内部状态、密钥或接口细节。"
)
LABELS = {3: "图片", 34: "语音", 43: "视频封面"}
VISION_PROMPT = (
    '判断图片是否可读，只输出JSON。可读时返回'
    '{"status":"success","description":"简短、客观的可见内容描述"}；'
    '看不到或无法识别时返回{"status":"unreadable","description":""}。'
    '只陈述实际可见内容，不推测画外情节，不把无法识别写成成功。'
    '聊天截图、网页截图、表格都按画面里实际的文字和界面描述，不要改写成笔记或公式。'
)


@dataclass(frozen=True)
class Result:
    status: str
    kind: str
    text: str = ""

    def context(self):
        if self.status == "success":
            return f"[{self.kind}已解析：{self.text}]"
        return f"[{self.kind}未读取：内容未知，不得描述或猜测]"

    def label(self):
        """喂给模型的对话轮渲染。成功带内容;未读取只给中性标签(和微信界面一样),
        不含「禁止描述」这类内部指令——否则模型会把自己上一条语音看成这句指令再照抄发出去
        (2026-11-29 实见:回复变成「[语音未读取：内容未知，不得描述或猜测]」)。
        防伪造的约束放在系统提示 HONESTY 里,不靠轮次内容。"""
        if self.status == "success":
            return f"[{self.kind}已解析：{self.text}]"
        return {"视频封面": "[视频]"}.get(self.kind, f"[{self.kind}]")


def unavailable_context(msg):
    """For proactive paths: reuse evidence only; never initiate another paid request."""
    native = native_voice(msg)
    return (native or Result("not_read", LABELS[msg["type"]])).label()


def _failure_reason(reason):
    reason = str(reason or "")
    if reason.startswith("no-img-key"):
        return "missing_key"
    if reason.startswith(("decode", "not-silk", "empty-voice")):
        return "decode_failed"
    if reason.startswith("no-silk-decoder"):
        return "decoder_unavailable"
    return "file_unavailable"


def _unfence(text):
    """Strip an optional ```json fence. Grok often wraps the vision JSON."""
    body = text.strip()
    if body.startswith("```"):
        body = body.split("\n", 1)[1] if "\n" in body else body.strip("`")
        if body.rstrip().endswith("```"):
            body = body.rstrip()[:-3]
        if body.lstrip().lower().startswith("json"):
            body = body.lstrip()[4:]
    return body.strip()


def native_voice(msg):
    text = msg.get("voice_transcript")
    if (msg.get("type") == 34 and msg.get("voice_transcript_source") == "wechat_packed_v1"
            and isinstance(text, str) and text.strip()):
        return Result("success", "语音", text.strip())
    return None


def read(chat, msg, cfg):
    native = native_voice(msg)
    if native:
        return native
    kind = LABELS[msg["type"]]
    t = msg["type"]
    if t == 34 and not cfg.get("enable_stt"):
        return Result("disabled", kind)
    getter = {3: imgdec.get_msg_image, 34: media.get_msg_voice,
              43: media.get_msg_video_thumb}[t]
    try:
        data, mime = _fetch_media(getter, chat, msg.get("local_id"), allow_wait=(t != 34))
    except Exception:
        return Result("decode_failed", kind)
    if not data:
        return Result(_failure_reason(mime), kind)
    if t != 34:
        try:
            from PIL import Image
        except ImportError:
            return Result("decoder_unavailable", kind)
        try:
            with Image.open(io.BytesIO(data)) as im:
                im.load()  # reject truncated/corrupt bytes, not merely a valid header
                mime = Image.MIME.get(im.format)
            if mime not in ("image/jpeg", "image/png", "image/gif", "image/webp"):
                return Result("decode_failed", kind)
        except Exception:
            return Result("decode_failed", kind)
    try:
        if t == 34:
            filename = "voice.wav" if mime == "audio/wav" else "voice.mp3"
            text = llm.transcribe(data, filename=filename, content_type=mime,
                                  cfg=cfg, strict=True)
        else:
            text = llm.describe_image(data, media_type=mime, prompt=VISION_PROMPT, cfg=cfg, strict=True)
    except llm.CapabilityError:
        return Result("not_configured", kind)
    except Exception:
        return Result("api_failed", kind)
    if not isinstance(text, str) or not text.strip() or text.strip().lower() in ("none", "null"):
        return Result("invalid_result", kind)
    if t != 34:
        try:
            payload = json.loads(_unfence(text))
        except (ValueError, TypeError):
            return Result("invalid_result", kind)
        if not isinstance(payload, dict):
            return Result("invalid_result", kind)
        if payload.get("status") == "unreadable":
            return Result("unreadable", kind)
        text = payload.get("description")
        if payload.get("status") != "success" or not isinstance(text, str) or not text.strip():
            return Result("invalid_result", kind)
    return Result("success", kind, text.strip())


def failed_reply(results):
    kinds = list(dict.fromkeys(r.kind for r in results))
    if kinds == ["语音"]:
        return "这条语音我没能读取，麻烦用文字说一下。"
    return "这次的" + "、".join(kinds) + "我没能读取，麻烦重发一下，或者用文字描述一下。"
