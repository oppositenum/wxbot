#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

STATE_DIR="$HOME/.local/state/wxbot"
RUNTIME_DIR="/tmp/runtime-$(id -u)"
mkdir -p "$STATE_DIR" "$RUNTIME_DIR" "$HOME/Desktop" /app/accounts /app/work
chmod 700 "$RUNTIME_DIR"
export XDG_RUNTIME_DIR="$RUNTIME_DIR"

# 一律直连,不走代理:Docker 会把宿主机的 HTTP_PROXY 注入容器,而微信流量被转去代理出口(异国 IP)会反复上传失败、触发风控。
unset http_proxy https_proxy all_proxy ftp_proxy HTTP_PROXY HTTPS_PROXY ALL_PROXY FTP_PROXY 2>/dev/null || true
export no_proxy="*" NO_PROXY="*"

# 关容器后 /tmp/.X0-lock 常会留下，Xvfb 再起会 Fatal 并让整个容器退出。
disp="${DISPLAY#:}"
rm -f "/tmp/.X${disp}-lock" "/tmp/.X11-unix/X${disp}"

# -dpi 96 让虚拟屏幕汇报常见桌面 DPI(96),避免默认 75 这种"服务器/无头"特征值。
Xvfb "$DISPLAY" -screen 0 "$SCREEN" -dpi 96 -ac +extension GLX +render -noreset \
  >"$STATE_DIR/xvfb.log" 2>&1 &
for _ in $(seq 1 40); do
  if xdpyinfo -display "$DISPLAY" >/dev/null 2>&1; then
    break
  fi
  sleep 0.25
done
xdpyinfo -display "$DISPLAY" >/dev/null

eval "$(dbus-launch --sh-syntax)"
xset s off
xset -dpms || true
xfce4-session >"$STATE_DIR/desktop.log" 2>&1 &
rm -f "$XDG_RUNTIME_DIR/pulse/pid"   # 镜像里残留的旧 pid 会让 pulseaudio 以为已在运行
pulseaudio --start --exit-idle-time=-1 || true
# 虚拟麦克风:往 vmic 播的声音会出现在默认输入 virtual_mic,用来发语音条(core/voice_bar.py)。
for _ in 1 2 3 4 5; do pactl info >/dev/null 2>&1 && break; sleep 1; done
if ! pactl list short sinks 2>/dev/null | grep -q "\bvmic\b"; then
  pactl load-module module-null-sink sink_name=vmic sink_properties=device.description=VirtualMicFeed rate=48000 channels=1 >/dev/null 2>&1 || true
  pactl load-module module-remap-source master=vmic.monitor source_name=virtual_mic source_properties=device.description=VirtualMic >/dev/null 2>&1 || true
fi
pactl set-default-source virtual_mic >/dev/null 2>&1 || true

# 中文输入:确保 fcitx5 默认启用拼音(新号没有 profile 时写一份;幂等,已有则不动)。
# 配合镜像里的 fcitx5-frontend-qt5 + IM 环境变量,微信输入框即可 Ctrl+Space 打中文。
if [ ! -f "$HOME/.config/fcitx5/profile" ]; then
  mkdir -p "$HOME/.config/fcitx5"
  cat > "$HOME/.config/fcitx5/profile" <<'FCITX_PROFILE'
[Groups/0]
Name=Default
Default Layout=us
DefaultIM=pinyin

[Groups/0/Items/0]
Name=keyboard-us
Layout=

[Groups/0/Items/1]
Name=pinyin
Layout=

[GroupOrder]
0=Default
FCITX_PROFILE
fi
if [ ! -f "$HOME/.config/fcitx5/config" ]; then
  mkdir -p "$HOME/.config/fcitx5"
  printf '[Behavior]\nShareInputState=All\nActiveByDefault=False\n' > "$HOME/.config/fcitx5/config"
fi
fcitx5 -d >"$STATE_DIR/input.log" 2>&1 || true

VNC_ARGS=(-display "$DISPLAY" -forever -shared -noxdamage -rfbport 5900)
if [[ -n "${VNC_PASSWORD:-}" ]]; then
  x11vnc -storepasswd "$VNC_PASSWORD" "$STATE_DIR/vnc.pass" >/dev/null
  VNC_ARGS+=(-rfbauth "$STATE_DIR/vnc.pass")
else
  VNC_ARGS+=(-nopw)
  echo "[wxbot] WARNING: VNC_PASSWORD is empty"
fi
x11vnc "${VNC_ARGS[@]}" >"$STATE_DIR/vnc.log" 2>&1 &
websockify --web=/usr/share/novnc 6080 localhost:5900 \
  >"$STATE_DIR/novnc.log" 2>&1 &

sleep 2
# 原生直发库(替代 Frida 注入):只给微信这条加 LD_PRELOAD,不外泄给后台/工具
if [ -f /opt/wxbot/libwxdirect.so ]; then
  LD_PRELOAD="/opt/wxbot/libwxdirect.so${LD_PRELOAD:+:$LD_PRELOAD}" wechat >"$STATE_DIR/wechat.log" 2>&1 &
else
  wechat >"$STATE_DIR/wechat.log" 2>&1 &
fi

# frida 注入是公认的外挂特征(曾导致主号被风控),默认不启动;确需要时显式 WXBOT_ALLOW_FRIDA=1
if [[ "${WXBOT_ALLOW_FRIDA:-0}" == "1" && "${WXBOT_MEDIA_CAPTURE:-1}" == "1" ]] \
    && [[ -f /app/docker/frida_capture_supervisor.py ]]; then
  (sleep 15; python3 /app/docker/frida_capture_supervisor.py \
    >"$STATE_DIR/frida-capture.log" 2>&1) &
fi

backend_supervisor() {
  while true; do
    echo "[$(date -Is)] starting backend" >>"$STATE_DIR/backend.log"
    (cd /app && python3 /app/server.py) >>"$STATE_DIR/backend.log" 2>&1 || true
    echo "[$(date -Is)] backend exited; restarting in 2s" >>"$STATE_DIR/backend.log"
    sleep 2
  done
}
backend_supervisor &

echo "[wxbot] Ubuntu desktop, WeChat and backend started"
echo "[wxbot] noVNC :6080, management backend :5100"
wait
