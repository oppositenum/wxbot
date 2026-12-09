# 原生直发(libwxdirect.so)——不被微信判「外挂」的直发

## 为什么

直发原来用 **Frida 运行时注入**:后台进程 ptrace 附加微信,把 agent 注入进去调内部发送函数。
微信能在自己进程里查到注入痕迹——内存映射里的 `frida`/`gum` 字样、名为 `gum-js-loop` 的线程、
被 ptrace 的状态。2026-11-29 两个号先后收到「因使用外挂、模拟器等非官方客户端程序」的安全提醒,
直发是最可能的原因(两个号共用同一套 Frida 直发,且是常驻注入)。

`libwxdirect.so` 换一种方式:把发送逻辑编译成一个普通的 `.so`,**微信启动时用 `LD_PRELOAD` 加载**。
- 不 ptrace,不运行时注入,进程里**没有 frida/gum 线程或字样**(实测 `grep -c frida /proc/<pid>/maps` = 0)。
- 看起来就是微信自己加载的一个库。
- 调用微信内部函数的逻辑(服务定位、`co_launch` 协程、`f_call`)和原 Frida agent 一字不差,
  只是把 Frida 的内存分配、`std::string` 构造、x8 返回跳板改成了 C。

## 组成

| 文件 | 作用 |
| --- | --- |
| `docker/wxdirect/wxdirect.c` | .so 本体。LD_PRELOAD 进微信,开本地 unix socket(默认 `/tmp/wxdirect.sock`),收发送命令 |
| `docker/wxdirect/gen_offsets.py` | 从 `core/direct_send_profiles.py` 按微信二进制 sha256 生成 `wxdirect_offsets.h`(唯一偏移来源) |
| `docker/wxdirect/wxclient.py` | 独立调试客户端(`ready`/`send`/`poll`) |
| `core/direct_send_native.py` | Python 侧传输:连 socket,给 `core/direct_send.py` 一个和 Frida `rpc.exports` 同形的对象 |

`core/direct_send.py` 优先用原生(socket 在且 .so 的目标 sha 和当前微信二进制一致),否则回退 Frida。
`status()` 里原生在进程内,查状态**不注入**,所以不受「界面发送模式不附加」的限制。

## 构建与装载(已进镜像)

`docker/Dockerfile` 和 `docker/ubuntu-manual/Dockerfile` 在构建时:
1. `sha=$(sha256sum /opt/wechat/wechat)` 取二进制实际 sha;
2. `gen_offsets.py $sha` 生成偏移头(没适配这个版本就跳过,回退 Frida/界面);
3. `gcc -shared -fPIC` 编译出 `/opt/wxbot/libwxdirect.so`(放数据卷外);
4. 写 `/usr/local/bin/wechat` 包装脚本,给所有 `wechat` 启动加 `LD_PRELOAD`。

启动脚本(`docker/start.sh`、`start-ubuntu-wechat`)也会在 `.so` 存在时只给微信这条命令加 `LD_PRELOAD`。

## 协议(socket)

长度前缀帧 `[u32 len][payload]`。请求 `payload[0]` 是 op:
READY(1) / SEND(2) / IMAGE(3) / VIDEO(4) / FILE(5) / VOICE(6) / REVOKE(7) / POLL(8) / PIN(9,置顶:chat + u8) / FORWARD(10,合并转发:to、chat、u32 n、n×(u64 本地id,u64 创建时间),最多 100 条,见 re 文档 3.18)/ DLVIDEO(11,视频下载:任务id、cdnvideourl、aeskey、保存路径、u64 总长,见 re 文档 3.19)。
字符串字段 `[u32 len][bytes]`。响应 `[u8 status]`,0=ok / 1=err(后跟错误码字符串)。
细节见 `core/direct_send_native.py` 与 `wxdirect.c`,线路测试见 `tests/test_direct_native.py`。

## 验证(2026-11-30,w2 主号)

LD_PRELOAD 加载后,微信进程 `frida/gum` 映射与线程均为 0、`TracerPid` 为 0。
文字、图片、语音条、撤回(批量)、@ 提醒、引用回复全部通过(数据库确认:撤回系统消息、
`@名字 `、引用消息带 `refermsg`)。

## 适配新微信版本

`core/direct_send_profiles.py` 里加该 sha 的偏移(`req.style=maker` + `revoke.style=batch`),
重建镜像即可。偏移错了 .so 会调崩微信,务必先按 `docs/wechat-direct-send-re.md` 重新定位。

## 局限

- 仍有一个额外的 `.so` 映射在微信进程里(名字 `libwxdirect.so`)。微信若对自己加载的模块做白名单校验,
  仍可能被发现——但没有 frida/ptrace 这类强信号。隐蔽性显著优于注入,但不是绝对不可检测。
- 刷新数据库密钥、抓图片密钥仍用 Frida(需手动点),风控期内别碰。
- 行为层面(群发节奏、语音条数量)另有「防风控」设置,和这里无关,要一起开。
