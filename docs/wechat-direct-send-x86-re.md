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

## 第二轮(同日下午)

- 想确认 `0x4780070` 到底是不是消息发送路径,改用更安全的方式重测:不挂 `Backtracer`,直接在 `0x4780070`
  **入口**挂钩子,`onEnter` 只做 `Memory.copy` 到预分配缓冲区 + 记 `this.returnAddress`(便宜,没有栈扫描),
  解析挪到 `setInterval` 里做,完全照抄 `hook_sendmessage.js` 注释里说的规矩("只做 Memory.copy + 存寄存器,
  不读字符串、不做 backtrace")。结果:**没有命中**(`timeout_no_hit`)。
  → 第一轮"找到 50 个静态调用点,挑离命中位置最近的 `0x477fbd4`"那个结论只是猜测,**没有被动态验证**,
  不能当定论用。`0x4780070` 是不是发送路径上的对象,现在存疑,下次不要默认它是对的。
- 定位到一个更可信的地标:`0x696f560` 开始的函数,里面按顺序注册了一串"消息类型 → 处理器"表项,
  内联着 `TextMessageHandler`/`ImageMessageHandler` 这两个字符串(SSO 短串,直接 `movups` 写进去),
  伴随的类型/子类型数字是 `(0x31,2)` `(0x31,6)` `(0x31,0x4a)` `(0x31,0x82)` ...(`0x31=49`,和 ARM 文档里
  appmsg 的 `type=49` 吻合)。这对应 ARM 文档 1.1 节提到的"按消息类型分发(内含 TextMessageHandler/
  ImageMessageHandler 字符串)"那个表,是**确认过的**,不是猜测。但这是网络层 CGI 分发表的注册代码,
  在 ARM 版里这是 SendMessage 调完之后、走 `CoCgiSendRequest`/`mm_cgi.h` 那条路由用的,**不是**我们要挂的
  更底层的 `SendMessage(svc, &shared_ptr<Req>)` 本体。有用(确认了 type/sub 编号没变),但还不是能直接拿来
  发消息的那个函数。
- **这一轮期间微信又崩了一次,原因不是 hook,是我手误**:之前有条探测误点开了文件传输助手里一条公众号文章
  链接,我用 `xdotool windowclose` 硬关掉那个 `WeChatAppEx`(小程序/文章用的嵌入进程)窗口,日志里对应
  `GdkWindow unexpectedly destroyed`,几分钟后主进程跟着挂了。教训:**以后不小心点开文章/小程序窗口,
  不要用 windowclose 硬关,按 Esc 或点原生的关闭按钮**。手动拉起 wechat 进程后这次自动登录成功,没再弹"需在
  手机上确认"。
- 鉴于一次会话里崩了两次(一次 FUZZY backtrace,一次我手误关小程序窗口),今天到这停,没再继续挂动态钩子。
  下次接着做之前,建议每轮探测前都先 `docker exec wxbot pgrep -a wechat` 确认进程在、且只开文件传输助手这一个
  会话窗口,避免再被其他弹窗打断。

## 第三轮(同日,接着第二轮):一次误发消息事故

- 继续验证"冷函数钩子安全、热 libc 函数危险"这个结论:只挂 `0x4780070`/`0x477fbc0` 两个候选函数的入口
  (不挂 memcpy/memmove),连续试了三次,**全部没有命中,也全部没有崩溃**。证实了结论:钩子本身不是崩溃
  根因,挂一个调用频率低的函数是安全的;前两轮的崩溃具体是不是 memcpy 钩子本身导致还不能 100% 排除其他
  并发因素,但这个方向肯定比挂热点 libc 函数安全。`0x4780070`/`0x477fbc0` 现在看起来更不像是发送路径
  (两轮、三次尝试都没命中),先排除,别再往这个方向查。
- **事故记录,别再犯**:文件传输助手的消息列表里混了好几条公众号推送的文章卡片,点染过程中会话列表顺序
  也会因为"最近联系人"而变动。中途有一次点聊天列表某一行想切回文件传输助手,结果切到了别的联系人
  (`Giut.nik`),后续的探测字符串 `REAX86Q6_coldhook3_final` 就发到了那边。**这是真发生的误发,不是演练**。
  用户事后决定不处理(不撤回),但定了死规矩:
  - **每次粘贴正文、按回车之前,必须先截图确认当前打开的是哪个会话**(标题栏文字),不能只凭点击坐标
    或者"应该是对的"去信。
  - 允许发送探测消息的对象**只有**文件传输助手和 🐮🐮🌱besos,别的联系人一律不能收到任何测试内容。
  - `wx_send_legacy.py` 里 `focus_input(px,py,w,h)` 的正确输入框坐标公式是
    `(px + w//2, py + h - 70)`,发送按钮是 `(px + w - 70, py + h - 36)`;前几次瞎猜坐标就是会点错地方的
    根源之一,以后直接用这个公式,别自己估算。

## 环境细节

- 本地分析用的二进制副本:`/tmp/x93/wechat`(本机,不在仓库里);静态索引:`/tmp/x93/idx.pkl`。
- 这台机器的 `/sys/class/dmi` 目录本身就不存在(不是权限问题),`stealth.c` 那套伪装在这台 Docker Desktop
  的 Linux VM(7.0.14-linuxkit)上还没验证是否需要/是否生效,属于另一件事,先放一边。
