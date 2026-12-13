#!/bin/sh
# 微信启动包装:只给微信一份干净、最小的环境变量(不带后台的密码/token/WXBOT_* 等),
# 并只注入一次原生直发库。其余变量一律不传。
unset http_proxy https_proxy all_proxy HTTP_PROXY HTTPS_PROXY ALL_PROXY
exec /usr/bin/env -i \
  HOME="$HOME" USER="${USER:-wechat}" LOGNAME="${LOGNAME:-wechat}" PATH="$PATH" \
  LANG="${LANG:-zh_CN.UTF-8}" LANGUAGE="${LANGUAGE:-zh_CN:zh}" LC_ALL="${LC_ALL:-zh_CN.UTF-8}" TZ="${TZ:-Asia/Shanghai}" \
  DISPLAY="${DISPLAY:-:0}" XDG_RUNTIME_DIR="$XDG_RUNTIME_DIR" DBUS_SESSION_BUS_ADDRESS="$DBUS_SESSION_BUS_ADDRESS" \
  GTK_IM_MODULE=fcitx QT_IM_MODULE=fcitx XMODIFIERS=@im=fcitx \
  LD_PRELOAD=/opt/wxbot/libwxdirect.so \
  /usr/bin/wechat "$@"
