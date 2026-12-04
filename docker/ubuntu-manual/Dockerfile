# Refresh the legacy image without downloading its Ubuntu desktop base again.
# The resulting image is self-contained; no application source is bind-mounted.
ARG WXBOT_BASE_IMAGE=wxbot-ubuntu-manual:24.04
FROM ${WXBOT_BASE_IMAGE}

# export/import bases lose image ENV; restore the desktop/backend defaults the
# start script and compose expect. Values from env_file/.env still override.
ENV DISPLAY=:0 \
    SCREEN=1920x1080x24 \
    TZ=Asia/Shanghai \
    LANG=zh_CN.UTF-8 \
    LANGUAGE=zh_CN:zh \
    LC_ALL=zh_CN.UTF-8 \
    XMODIFIERS=@im=fcitx \
    GTK_IM_MODULE=fcitx \
    QT_IM_MODULE=fcitx \
    WXBOT_LOCAL=1 \
    WXBOT_BIND=0.0.0.0 \
    WXBOT_XWECHAT_ROOT=/home/wechat/xwechat_files \
    WXBOT_LLM_CONFIG=/home/wechat/llm_config.json \
    PYTHONUNBUFFERED=1

# 语音:ffmpeg 把音频转成声波视频;edge-tts 做免费的文字转语音
USER root
# pilk:把音频编码成微信 SILK,直发语音条用(C 扩展,构建时临时装编译器)
# EGL/GLES:微信 4.1.13 发视频要用它生成封面,缺了视频必失败,而且会把之后所有图片/文件上传拖坏
# 基础镜像里 python3.12 带 cap_sys_ptrace(让 wechat 用户的 Frida 能附加微信),
# buildkit 构建沙箱不允许执行带额外 capability 的程序(Operation not permitted),
# 所以装包期间先去掉,装完再恢复。
RUN setcap -r /usr/bin/python3.12 \
    && apt-get update && apt-get install -y --no-install-recommends ffmpeg python3-pip \
       libegl1 libgles2 libgl1 libegl-mesa0 \
    && rm -rf /var/lib/apt/lists/* \
    && python3 -m pip install --break-system-packages --no-cache-dir --ignore-installed typing_extensions edge-tts dashscope frida==17.23.3 \
    && apt-get update && apt-get install -y --no-install-recommends gcc python3-dev \
    && python3 -m pip install --break-system-packages --no-cache-dir pilk \
    && apt-get purge -y gcc python3-dev && apt-get autoremove -y && rm -rf /var/lib/apt/lists/* \
    && setcap cap_sys_ptrace=ep /usr/bin/python3.12

COPY --chown=wechat:wechat config.py server.py /app/
COPY --chown=wechat:wechat core/ /app/core/
COPY --chown=wechat:wechat tools/ /app/tools/
COPY --chown=wechat:wechat static/ /app/static/
COPY docker/linux_keys.py docker/wx_send.py docker/wx_send_legacy.py \
     docker/capture_imgkey.py /usr/local/bin/
COPY --chown=wechat:wechat docker/frida_capture.js docker/frida_capture_supervisor.py /app/docker/
COPY docker/start.sh /usr/local/bin/start-wxbot
COPY docker/ubuntu-manual/start-ubuntu-wechat /usr/local/bin/start-ubuntu-wechat

# 原生直发库(libwxdirect.so):LD_PRELOAD 进微信,替代 Frida 运行时注入——不 ptrace、不留
# frida/gum 指纹(两个号先后被微信判「外挂」的主因)。按微信二进制实际 sha256 对应的 profile
# 生成偏移头再编译;没有 profile 就跳过(回退 Frida/界面)。/usr/local/bin/wechat 包装脚本给
# 所有 `wechat` 启动(启动脚本、控制台重启)统一加 LD_PRELOAD。源码 docker/wxdirect/。
COPY docker/wxdirect/gen_offsets.py docker/wxdirect/wxdirect.c /tmp/wxd/
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev \
    && install -d /opt/wxbot \
    && sha=$(sha256sum /opt/wechat/wechat | cut -d' ' -f1) \
    && if PYTHONPATH=/app python3 /tmp/wxd/gen_offsets.py "$sha" > /tmp/wxd/wxdirect_offsets.h 2>/tmp/wxd/err; then \
         gcc -shared -fPIC -O2 -I/tmp/wxd -o /opt/wxbot/libwxdirect.so /tmp/wxd/wxdirect.c -lpthread \
         && printf '#!/bin/sh\nexport LD_PRELOAD=/opt/wxbot/libwxdirect.so${LD_PRELOAD:+:$LD_PRELOAD}\nunset http_proxy https_proxy all_proxy HTTP_PROXY HTTPS_PROXY ALL_PROXY\nexec /opt/wechat/wechat "$@"\n' > /usr/local/bin/wechat \
         && chmod 0755 /usr/local/bin/wechat \
         && echo "wxdirect: built for $sha"; \
       else echo "wxdirect: no profile for $sha, native direct disabled"; cat /tmp/wxd/err || true; fi \
    && apt-get purge -y gcc libc6-dev && apt-get autoremove -y \
    && rm -rf /var/lib/apt/lists/* /tmp/wxd

USER wechat
