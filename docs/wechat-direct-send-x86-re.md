# 微信底层直发 x86_64 移植：进度笔记（未完成）

目标机器：`ssh xinba@192.168.110.93`，容器 `wxbot`，WeChat Linux 4.1.13.29 **x86_64**，
`/opt/wechat/wechat` sha256 `a1ca2063839833af48b15f1f9042399c71425fa37a369a4b50d7010b70fe2018`。
对照 aarch64 的方法见 `docs/wechat-direct-send-re.md`；本文件只记这台 x86 机器特有的东西和到目前为止找到的偏移。

## 结论（现在就能用的）

- **不需要写汇编跳板。** ARM64 版 `wxdirect.c` 里的 `make_tramp`（手写 `mov x8, xN; ldr x16,[pc,#8]; br x16`）
  是因为 AArch64 调用约定把"大结构体返回值"单独放在 x8。x86_64 System V ABI 不这样：**大结构体返回值的
  隐藏指针就是第一个参数,直接进 RDI**，和真实参数共用一套顺序(RDI 被占用后,其余参数順移到 RSI/RDX/RCX/R8/R9)。
  也就是说,在 C 里把目标函数声明成 `void target(void *hidden_ret, 其余参数...)` 直接调用即可,比 ARM 版简单。
- REA(Ghidra/Hopper)在这个沙箱里的桥接坏了(Hopper 报 `sandbox_extension_issue_file_to_process`,之后
  Ghidra/Hopper 请求都会复用那次失败的清理状态,一直报 `cleanup_incomplete`)。改用项目自己的静态分析脚本:
  - `tools/wechat_re/elfmap.py` 的 `Elf` 类是通用的(段/重定位解析和架构无关),直接复用。
  - 新增 `tools/wechat_re/index_x86.py`:用 capstone 对 103MB `.text` 整体反汇编一次(~150s),建好
    `rip 相对引用`(lea/mov 读地址)和 `call/jmp 直接目标` 两个索引,存 pickle,之后查询 O(1)。
    这个二进制**没有 `endbr64`**(没开 CET),所以"函数入口"没有可靠的静态标记,只能用 `calls` 索引反过来看
    "谁调用了这个地址"当函数边界的替代品。
  - 新增 `tools/wechat_re/xref_x86.py`:单次查询版(不建索引,每次重新扫一遍 ~90s),懒得建索引时用。

## 动态探测方法(照抄 ARM 版"标记消息"思路)

1. 用项目现成的 `/api/send`(该机器 `WXBOT_UI_AUTH=1`,先 `POST /api/auth/login`)给 **文件传输助手**
   发一条独特字符串(比如 `REAX86PROBE...`),这条路径走的是界面模拟发送(`wx_send_legacy`),不是我们要逆向的
   直发,只是用来触发微信自己构造一条真实消息。
2. Frida(该容器 python3 自带 `frida==17.23.3`,wechat 用户可直接 attach,不用额外装)在微信里 hook
   `memcpy`/`memmove`(`Module.getGlobalExportByName`,注意这个 Frida 版本没有 `findExportByName`/
   `getExportByName`,只有 `getGlobalExportByName`),`onEnter` 比较源指针前 8 字节是不是 marker,命中一次就
   `Thread.backtrace(this.context, Backtracer.ACCURATE)` 并 `Interceptor.detachAll()`。
3. **踩过的坑,别再犯**:
   - `Backtracer.FUZZY` 那次把微信进程搞挂了(崩溃,`~/.xwechat/crashinfo` 有记录但 attachments 目录没建出来,
     说明是真崩不是误报)。**以后只用 `ACCURATE`**,拿到的帧少但安全。
   - ACCURATE 在这个函数里只给一帧,因为这段代码把 `rbp` 当普通寄存器用(`lea rbp,[rbx+0xa8]`),不是标准
     帧指针链,属于预期内,不代表方法错了。
   - 想接着往上找调用者,别再挂 Frida 钩子,查 `index_x86.py` 建好的 `calls` 索引(谁 call/jmp 了这个地址),
     零风险,不碰正在跑的进程。
4. 微信进程被我搞崩过一次后没有自动拉起(`start-wxbot` 只给 `backend_supervisor` 加了重试循环,wechat 本体
   只启动一次)。手动拉起:
   ```
   docker exec -u wechat wxbot bash -c 'export DISPLAY=:0 HOME=/home/wechat; nohup wechat >>/home/wechat/.local/state/wxbot/wechat.log 2>&1 & disown'
   ```
   起来后大概率会弹"需在手机上完成登录"(不是扫码,是确认登录),需要本人在手机上点一下。

## 目前找到的地址(模块内偏移,都还没对上 ARM 文档里对应的角色)

- `0x450d6a0`:libc++ `std::string` 从 `(const char* src, size_t len)` 构造/赋值的通用小函数(SSO 阈值
  判断 `cmp rdx,0x16`,短串/长串两条路径)。**全局调用点 26167 处**,相当于 ARM 文档里的 `strAssign`,但这个
  太通用,不能单独当"发送消息"的标记用。
- `0x4780070`:**一个对象的拷贝构造函数**,对象里全是"vptr 风格头部(+0,+8=1,+0x10 似乎是 flags)+ 若干
  libc++ string 字段(用上面那个通用函数逐个拷)+ 一个 shared_ptr 风格的带引用计数字段(`+0xc0/+0xc8`,
  `lock inc qword [rax+8]`)+ 结尾又一个 string(`+0xf0`附近)",总大小 ~0x110。字段排布形状很像 ARM 文档里
  "Req 对象字段"的第一部分(`+0x6c=1 +0x70=7` 对应这里的整数字段;ARM 的 shared_ptr 控制块概念对应这里的
  `+0xc0/+0xc8`)。**但这只是基类/成员子对象,不是完整的发送请求**,因为:
- `0x477fbc0`:调用了 `0x4780070` 后,**接着又拷贝了更多字段**(`+0x108, +0x120, +0x138, +0x148...`),
  说明完整对象比 `0x4780070` 处理的那部分更大,是"基类 + 派生字段"的结构,和 ARM 版"文字/图片 Req 共用基类,
  各自在后面加字段"的思路一致。
- `0x4780070` 共有 **50 处静态调用点**,分布在好几个不相邻的代码区(`0x477f..`、`0x5de..`、`0x636~0x63c..`、
  `0x6b0~0x6b1..`、`0x712..`),其中 `0x636~0x63c` 这一簇有二十多处,大概率是会话列表/历史记录渲染在复制
  消息对象用于展示,不是发送路径;`0x477fbd4`(上面这条)和我们探针命中的位置在同一小块代码里,最可能是
  真正的"组装待发送消息"路径,其余几十处还没有逐一排查。

## 还没做的(照 ARM 文档第 1.2 节的偏移表,这边一个都还没定位到)

- 服务定位三连 A→B→C(对应 ARM `svcA/svcB/svcC`)
- `SendMessage` 本体(接收 `shared_ptr<Req>`,调完才算真发出去)
- `co_launch` + "必须在协程里调用"的那层校验
- `operator new`(微信自带分配器,构造 Req 必须拿它分配)
- 每种类型(文字/图片/视频/文件/语音)的 maker/构造函数地址
- 撤回链路(`GetMsgByLocalId` / `Revoke` / 批量撤回)

每一项大概率都要再来一轮"发探针 + hook + 对照汇编"的循环,和本次找 `0x4780070` 的工作量相当。
这是比较保守的估计:ARM 那次全套做完花了两天(有全量 Ghidra 反编译可用);这边 Ghidra/Hopper 桥不可用,
只能纯靠 capstone 静态索引 + 谨慎的 Frida 动态探测,预计单项目要更久一些。

## 环境细节

- 本地分析用的二进制副本:`/tmp/x93/wechat`(本机,不在仓库里);静态索引:`/tmp/x93/idx.pkl`。
- 这台机器的 `/sys/class/dmi` 目录本身就不存在(不是权限问题),`stealth.c` 那套伪装在这台 Docker Desktop
  的 Linux VM(7.0.14-linuxkit)上还没验证是否需要/是否生效,属于另一件事,先放一边。
