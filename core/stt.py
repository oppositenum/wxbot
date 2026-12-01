"""消息语音转文字的大模型兜底。

优先级(在 media_read 里):先用微信自带转文字(core.voice_text,免费,但只覆盖前台实时/手动点的),
没有再走这里。默认 DashScope paraformer(复用语音通话用的阿里云 key),也兼容 whisper 端点。

语音字节来自 core.media.get_msg_voice(SILK→mp3/wav,24kHz);paraformer 要 16kHz 单声道,
这里用 ffmpeg 转一道再送。
"""
import os
import subprocess
import tempfile

_LANG = ["zh", "en"]


def _aliyun_key():
    from core import voice_keys
    ks = voice_keys.candidates("aliyun")
    return ks[0]["key"] if ks else None


def _to_wav16k(audio_bytes, mime):
    """任意音频 → 16kHz 单声道 wav 临时文件路径;失败返回 None。调用方负责删。"""
    src_ext = ".mp3" if mime == "audio/mpeg" else ".wav"
    src = wav = None
    try:
        with tempfile.NamedTemporaryFile(suffix=src_ext, delete=False) as s:
            s.write(audio_bytes)
            src = s.name
        wav = src + ".16k.wav"
        r = subprocess.run(
            ["ffmpeg", "-loglevel", "error", "-y", "-i", src, "-ar", "16000", "-ac", "1", wav],
            capture_output=True, timeout=60)
        if r.returncode != 0 or not os.path.exists(wav) or os.path.getsize(wav) == 0:
            return None
        return wav
    except (OSError, subprocess.SubprocessError):
        return None
    finally:
        if src:
            try:
                os.remove(src)
            except OSError:
                pass


def _parse(result):
    """从 dashscope RecognitionResult 里抠出文字。"""
    try:
        if hasattr(result, "get_sentence"):
            sents = result.get_sentence()
            if sents:
                return "".join(s.get("text", "") for s in sents).strip() or None
        out = getattr(result, "output", None)
        if isinstance(out, dict):
            sents = out.get("sentence") or out.get("sentences") or []
            if isinstance(sents, dict):
                sents = [sents]
            txt = "".join(s.get("text", "") for s in sents).strip()
            return txt or None
    except Exception:  # noqa: BLE001
        return None
    return None


def transcribe_dashscope(audio_bytes, mime, model="paraformer-realtime-v2", strict=False):
    key = _aliyun_key()
    if not key:
        if strict:
            raise RuntimeError("没有可用的阿里云 key(在语音通话里配)")
        return None
    wav = _to_wav16k(audio_bytes, mime)
    if not wav:
        if strict:
            raise RuntimeError("ffmpeg 转 16k wav 失败")
        return None
    try:
        import dashscope
        from dashscope.audio.asr import Recognition
        dashscope.api_key = key
        rec = Recognition(model=model, format="wav", sample_rate=16000,
                          language_hints=_LANG, callback=None)
        return _parse(rec.call(wav))
    except Exception:  # noqa: BLE001
        if strict:
            raise RuntimeError("DashScope 语音识别失败") from None
        return None
    finally:
        try:
            os.remove(wav)
        except OSError:
            pass


def transcribe(audio_bytes, mime="audio/mpeg", cfg=None, strict=False):
    """统一入口:按 cfg 选 provider。dashscope → paraformer;否则 whisper 端点(llm.transcribe)。"""
    from core import llm
    cfg = cfg or llm.load_cfg()
    if not cfg.get("enable_stt"):
        if strict:
            raise llm.CapabilityError("语音转写未启用")
        return None
    provider = (cfg.get("stt_provider") or "").strip().lower()
    model = cfg.get("stt_model") or ""
    if provider == "dashscope" or model.startswith("paraformer"):
        return transcribe_dashscope(audio_bytes, mime,
                                    model=model or "paraformer-realtime-v2", strict=strict)
    ext = "mp3" if mime == "audio/mpeg" else "wav"
    return llm.transcribe(audio_bytes, filename="voice." + ext, content_type=mime,
                          cfg=cfg, strict=strict)
