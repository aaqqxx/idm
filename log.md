# 变更记录（log）

记录规则：每次文件改动追加一条，倒序不必——按时间**从上往下**追加即可。
字段：日期时间 / 修改人 / 变更概要 / 受影响文件 / 关联需求。

---

## 2026-11-01 17:20 · AI助手

**变更概要（批次 12：把“死链”和“断网”区分开）**

起因：`http://cm.243ty.com/uzzf/office2021.zip` 下不了，实测发现该域名已停用——服务器对**任何路径**
（含 `/`）都返回 `301 -> https://oety.co`，且把路径整个丢掉，跳转目标证书还是自签的。原文件已不存在，
任何 HTTP 客户端都拿不到；迅雷能下是因为热门文件进了它自己的离线云缓存，与源站无关。

- 新增 `RedirectTrace`（替换 urllib 默认重定向处理器）：记录每一跳 `(状态码, URL)`，并设
  `MAX_REDIRECTS = 10` 上限，超限报「重定向次数过多」。
- 新增 `describe_failure()`：跨站点跳转 / 路径丢失 / 自签名证书 / 循环重定向各给一句人话，
  并附完整跳转链；正常 CDN 跳转（同站点、路径保留）不受影响，绝不误报。
- `LogBook.write` 把多行消息折叠成一行（`|` 分隔），日志仍可 grep。
- 实测同一地址现在的报错：
  「地址被重定向到另一个站点 oety.co，原文件名和路径在跳转中丢失：源文件可能已不存在，或站点已停用。」

受影响文件（相对路径）：

- `idm-gui/core/http_engine.py`（修改：`RedirectTrace`、`describe_failure`、`build_opener` 接线）
- `idm-gui/core/logbook.py`（修改：多行折叠）
- `idm-gui/test_core.py`（修改：新增 X15，9 项）
- `idm-gui/README.md`、`README.md`（修改：测试数量）

关联需求：比 IDM 更稳定（失败原因要指向真因，不能把人引去查防火墙）

---

## 2026-11-01 17:20 · AI助手

**变更概要（批次 13：备用地址 / 多源重试）**

- `Task` 新增 `mirrors`（备用地址列表，随任务持久化，旧任务文件缺字段按空列表处理）。
- `TaskManager.add(..., mirrors=[])` 接受备用地址；新增 `set_mirrors()` 可运行时修改。
- 失败分流顺序：**先自动重试同一地址**（瞬时故障），重试用尽或不可重试（404/403/证书…）
  → **换下一个备用地址**重新排队；磁盘类错误不换（换源也写不进去）。
- 换源时清掉 `.part` 与旧地址的断点：不同镜像的字节不能拼在一起，拼出来的“成功”是坏文件。
- 界面：新建任务对话框新增「备用地址」输入框（空格/分号/逗号分隔）；右键菜单「备用地址…」可随时改；
  换源后描述列显示「已换用备用地址（还剩 N 个）」。

受影响文件（相对路径）：

- `idm-gui/core/downloader.py`（修改：`Task.mirrors`）
- `idm-gui/core/manager.py`（修改：`add(mirrors=)`、`_try_next_mirror`、`set_mirrors`）
- `idm-gui/ui/dialogs.py`（修改：备用地址输入与解析）
- `idm-gui/idm_gui.py`（修改：传参、右键菜单项）
- `idm-gui/qt.py`（修改：导出 `QInputDialog`）
- `idm-gui/test_core.py`（修改：新增 X16，7 项）

关联需求：比 IDM 更好用（一个地址挂了不代表文件没了，多个镜像自动接力）

---

## 2026-11-01 14:35 · AI助手

**变更概要（批次 11：真实网络实测，并修掉实测暴露的并发覆盖问题）**

实测覆盖（真实站点，非本地桩）：

- `https://proof.ovh.net/files/10Mb.dat`（支持 Range/ETag）：8 连接下载 10 MB，与单连接参考文件
  **sha256 完全一致**；
- 同一 URL 在 ~44% 处暂停再继续：续传后 **sha256 仍与参考一致**（断点没写坏数据）；
- `https://api.github.com/repos/psf/requests/zipball`（无 Content-Length、不支持 Range）：
  按 Content-Disposition 落盘为 `psf-requests-v2.34.2-30-g3c7baaa.zip`，3,372,127 字节完整；
- `https://devstreaming-cdn.apple.com/.../master.m3u8`（Apple 公开 HLS）：完整合并为 110 MB 的 mp4；
- 日志文件正常写入、记录了添加/开始/完成三个阶段。

实测暴露并修复的真实缺陷：

- **同名任务共享 `.part`**：两个任务下载同一个 URL 时，第一个还在写 `x.zip.part`，第二个因
  「最终文件尚不存在」拿到同一个名字，两个引擎写同一个临时文件，必然互相破坏。
  修复两处：`unique_destination()` 把 `xxx.part` 也算作「已占用」；
  `_prepare_http_destination()` 区分「本任务续传（自己有 .part，保留原名）」与
  「CD 改名后的新任务（必须另取名字）」，后者重新做唯一化，得到 `x (1).zip`。
- 实测再次确认：无长度下载是**单连接顺序流**，GitHub 侧限速时 3.3 MB 需要 ~2 分钟，
  属服务器限速而非客户端卡死（日志与进度都在走）。

受影响文件（相对路径）：

- `idm-gui/core/downloader.py`（修改：`unique_destination` 计入 `.part`）
- `idm-gui/core/manager.py`（修改：`_prepare_http_destination` 续传/新任务分流）
- `idm-gui/test_core.py`（修改：新增 .part 占用断言，208 项）
- `smoke_test.py`（新增：真实网络实测脚本）
- `idm-gui/README.md`、`README.md`（修改：测试数量与实测说明）

关联需求：比 IDM 更稳定（绝不丢数据、绝不互相覆盖）

---

## 2026-11-01 09:04 · AI助手

**变更概要（批次 1：并发安全与任务列表防丢）**

- `manager.py` 引入「运行令牌」：暂停后立即继续不再开出第二个引擎（此前会两个引擎写同一个
  `.part`、并互相删掉取消事件，导致文件损坏且「停止」失效）。
- 调度器把「引擎线程仍在收尾」的任务计入占用槽位，并跳过它们，避免重复启动。
- `tasks.json` 读取失败（断电写坏）时先备份为 `tasks.json.corrupt-<时间>`，再尽量恢复可解析条目，
  不再出现「下次启动全部任务消失」。
- 任务列表写入失败不再抛异常打断下载/界面操作；`remove()` 先等引擎退出再移除条目。
- 「全部停止」现在会同时暂停排队中的任务（此前队列会继续启动）。

受影响文件（相对路径）：

- `idm-gui/core/manager.py`（修改）

关联需求：比 IDM 更稳定（P0 并发 / 数据安全）

---

## 2026-11-01 09:04 · AI助手

**变更概要（批次 2：HTTP 引擎可靠性）**

- 服务器对 Range 请求返回 200 全量 body 时不再把整段写进错误偏移（此前会静默损坏文件），
  改为自动降级为单连接顺序下载并重新校验字节。
- 新增「无 Content-Length」下载：chunked/动态生成地址不再直接报「服务器未返回文件大小」。
- 错误分类：4xx 立即失败并给出可读原因（401/403/404…），429/503 尊重 `Retry-After`，
  磁盘写满/只读等本地错误立即失败，不再空转重试 5 次。
- 断点写入前先 `fsync` 已下载字节（最多每 2 秒一次），避免检查点声称的进度并未真正落盘。
- 进度回调节流到 0.2 秒一次，多连接时不再与界面抢锁。

受影响文件（相对路径）：

- `idm-gui/core/http_engine.py`（修改）
- `idm-gui/test_core.py`（修改：新增 X5 / X6 / X7 用例）

关联需求：比 IDM 更稳定（P0 文件完整性 / P1 兼容性）

---

## 2026-11-01 09:04 · AI助手

**变更概要（批次 3：流媒体引擎与全局设置对齐）**

- HLS/DASH 的清单、密钥、分段请求改为走统一的 `build_opener()`，代理、Cookie、Referer、
  Basic 认证终于对所有引擎生效（此前 README 的承诺对流媒体不成立，配了 Clash 的用户下不了流）。
- 清单读取失败会退避重试；分段改为「流式写盘」，不再整段读进内存（旧上限 512 MiB）。
- 加密分段仍整块解密，但成功后原子改名；取消/失败会清理半成品，避免被续传误认为已完成。
- 合并阶段可暂停、有进度提示，并且结束时报真实字节数（此前「大小」列显示的是分段数量）。

受影响文件（相对路径）：

- `idm-gui/core/stream_engine.py`（修改）
- `idm-gui/test_core.py`（修改：新增 X8 用例，流媒体进度断言改为真实字节）

关联需求：比 IDM 更稳定（P1 代理/防盗链 / 内存）

---

## 2026-11-01 09:04 · AI助手

**变更概要（批次 4：界面刷新与启动提示）**

- 任务表改为增量刷新：行集合不变时复用单元格与进度条，内容未变不重绘；
  选中行不会被每 800 ms 的重建冲掉（任务多时不再闪烁）。
- 未知大小的下载显示「忙碌」进度条，而不是永远 0%。
- 任务列表损坏时，启动后弹一次窗告知备份文件名。

受影响文件（相对路径）：

- `idm-gui/idm_gui.py`（修改）
- `idm-gui/test_gui.py`（修改：新增 [6] 增量刷新用例）

关联需求：比 IDM 更稳定（P2 界面体验）

---

## 2026-11-01 09:04 · AI助手

**变更概要（文档同步）**

- 新建本 `log.md`；`idm-gui/README.md` 更新特性、代理说明与测试数量（162 / 28 / 17）；
- 根 `README.md` 补「桌面版 IDM-GUI」小节与目录结构（此前根文档完全没有提到 `idm-gui/`）。

受影响文件：

- `log.md`（新增）
- `README.md`（修改）
- `idm-gui/README.md`（修改）

---

## 2026-11-01 09:04 · AI助手

**变更概要（批次 5：失败任务自动重试）**

- 新增自动重试：网络中断 / 分段停滞 / 503 等可恢复错误，按 5s→60s 指数退避自动重连，
  默认最多 3 次，续传走已有断点，不再需要人工点「继续」。
- 明确「重试也没用」的错误不重试：HTTP 403/404/410/451 等（`PermanentDownloadError`）、
  磁盘写满/无权限、「暂不支持」的功能（如 FTPS）——立即失败并给出原因。
- 重试期间任务显示为「排队中」，描述列显示 `自动重试 2/3`；手动「继续」会重置重试预算。
- 可调参数（管理器属性）：`auto_retry_enabled` / `max_auto_retries` /
  `auto_retry_base_delay` / `auto_retry_max_delay`；界面开关留作后续批次。

受影响文件（相对路径）：

- `idm-gui/core/manager.py`（修改）
- `idm-gui/test_core.py`（修改：新增 X9 / X10 用例）
- `idm-gui/README.md`（修改）

关联需求：比 IDM 更稳定（自动重连，对标 IDM 的断线自动恢复）

---

## 2026-11-01 09:04 · AI助手

**变更概要（批次 6：完成设置项进「选项」对话框并持久化）**

- 「选项 → 连接」新增 `下载失败后自动重连` 开关与 `任务重试次数`（关闭时次数框自动置灰），
  并修正「同时下载任务数」每次打开都显示 4 的问题——此前它忽略已保存的并发数，等于悄悄重置设置。
- 设置持久化新增 `auto_retry` / `max_auto_retries` 两项；读取时做范围夹取，
  乱填的旧配置文件（`"max_auto_retries": "many"`、并发 99）不会让程序起不来。
- `OptionsDialog.apply_to()` 改为只接收选项对象并返回并发数，重试策略由 `retry_settings()` 读取；
  主窗口在启动与保存时都会把这两项同步到 `TaskManager`。

受影响文件（相对路径）：

- `idm-gui/core/settings.py`（修改：新增字段 + `_clamped_int`）
- `idm-gui/ui/dialogs.py`（修改：`OptionsDialog` 构造参数、控件与 `apply_to` 签名）
- `idm-gui/idm_gui.py`（修改：读写新设置）
- `idm-gui/test_core.py`（修改：[17] 增补自动重试与夹取用例）
- `idm-gui/test_gui.py`（修改：[4] 增补选项对话框用例）
- `idm-gui/README.md`（修改）

关联需求：比 IDM 更稳定（可配置的自动重连）

---

## 2026-11-01 09:04 · AI助手

**变更概要（批次 7：文件名智能化）**

- 新增 `sanitize_file_name()`：替换 Windows 非法字符 `<>:"/\|?*`、剔除控制字符、
  去掉结尾的点与空格、转义设备保留名（`CON`/`NUL`/`COM1`…）、限制长度（180 字符，保留扩展名）。
  以前这类名字会让 `open()` 直接抛「invalid argument」，表现为「下载失败」。
- 新增 `base_file_name()`：只按路径分隔符取名字。`os.path.basename` 在 Windows 上会把
  `a:file.zip` 当「盘符+文件名」而丢掉 `a:`，导致 Content-Disposition 名字被截断。
- HTTP 任务开跑前用一次轻量 HEAD 探针读 `Content-Disposition`：由 URL 猜出来的名字会被服务器的
  真实文件名替换（`download.php?id=7` → `report.pdf`）；已有 `.part` 的续传任务不改名，避免丢进度。
- 新增 `unique_destination()`：目标文件已存在时改用 `name (1).ext`，不再静默覆盖已完成的下载。
- 界面里的「另存为/自定义文件名」与任务导入/加载统一走 `TaskManager.rename()` 与清洗逻辑，
  下载中的任务拒绝改名（引擎已持有旧路径）。

受影响文件（相对路径）：

- `idm-gui/core/downloader.py`（修改：`sanitize_file_name` / `unique_destination`）
- `idm-gui/core/http_engine.py`（修改：`probe` 返回 `Content-Disposition`、`base_file_name`、名字清洗）
- `idm-gui/core/manager.py`（修改：`rename`、`_prepare_http_destination`、加载/导入清洗）
- `idm-gui/idm_gui.py`（修改：自定义文件名改走 `manager.rename`）
- `idm-gui/test_core.py`（修改：新增 X11 / X12 用例）
- `idm-gui/README.md`、`README.md`（修改：特性与测试数量）

关联需求：比 IDM 更稳定（命名正确、绝不覆盖已有文件）

---

## 2026-11-01 09:04 · AI助手

**变更概要（批次 8：下载日志，出事能查）**

- 新增 `core/logbook.py`：滚动日志（单文件 2 MB 上限，保留 2 份备份），线程安全，
  写失败静默放弃（日志本身绝不会导致下载中断）。
- 任务生命周期全部落日志：添加、改名、删除、开始下载（含实际落盘路径）、完成（含字节数）、
  失败（含 URL 与原始原因）、自动重试（第几次/上限）、任务列表损坏备份、任务列表保存失败。
- 帮助菜单新增「打开日志文件」，直接打开 `<数据目录>/idm-gui.log`。

受影响文件（相对路径）：

- `idm-gui/core/logbook.py`（新增）
- `idm-gui/core/manager.py`（修改：接入日志）
- `idm-gui/idm_gui.py`（修改：帮助菜单「打开日志文件」）
- `idm-gui/test_core.py`（修改：新增 X13）
- `idm-gui/test_gui.py`（修改：新增 [7]）

关联需求：比 IDM 更稳定（失败可诊断，不再只有一句「下载失败」）

---

## 2026-11-01 09:04 · AI助手

**变更概要（批次 9：剪贴板监听）**

- 新增 `looks_like_download_url()`：只认文件扩展名、流媒体清单、视频站与明显下载路径，
  复制普通网页链接不会打扰；带空格/多行的文本、非 http(s)/ftp 协议一律忽略。
- 查看菜单新增可勾选的「监听剪贴板」（默认关闭），每秒检查一次；**只在窗口处于前台时**才提示，
  后台复制到的链接会等窗口回到前台再问，绝不抢焦点。
- 确认后一键加入任务并立即开始，保存目录沿用上次使用的目录。
- 选项对话框「连接」页同步提供该开关，状态写入 `settings.json`（`watch_clipboard`）。

受影响文件（相对路径）：

- `idm-gui/idm_gui.py`（修改：检测函数、定时器、菜单项、确认框）
- `idm-gui/core/settings.py`（修改：新增 `watch_clipboard`）
- `idm-gui/ui/dialogs.py`（修改：选项开关与 `clipboard_value()`）
- `idm-gui/test_gui.py`（修改：新增 [8]）
- `idm-gui/test_core.py`（修改：设置项持久化断言）

关联需求：比 IDM 更好用（浏览器之外的“复制即下载”体验；真正的浏览器扩展另立项目）

---

## 2026-11-01 09:04 · AI助手

**变更概要（批次 10：任务优先级调度）**

- `Task` 新增 `priority` 字段（-1 低 / 0 普通 / 1 高 / 2 最高，默认 0），随任务列表持久化，
  旧任务文件缺这个字段时按 0 处理。
- 调度器按「优先级高者先占用并发槽位，同级按添加顺序」排队，多个任务抢槽位时不再只看先后。
- `TaskManager.set_priority()` 带范围夹取（99 → 2，垃圾值 → 0）并写日志。
- 界面：右键菜单与「下载」菜单都有「优先级」子菜单（最高/高/普通/低，当前项打勾），
  名称列悬停提示显示非默认的优先级；不改动表格列数。

受影响文件（相对路径）：

- `idm-gui/core/downloader.py`（修改：`priority`、`PRIORITY_LABELS`、`clamp_priority`）
- `idm-gui/core/manager.py`（修改：`set_priority`、调度排序）
- `idm-gui/idm_gui.py`（修改：优先级子菜单、提示）
- `idm-gui/test_core.py`（修改：新增 X14）

关联需求：比 IDM 更稳定（并发槽位紧张时按用户意图分配带宽）

## 2026-12-14 23:15 · AI助手

**变更概要（批次 14：Go 后端接入 YouTube / 视频页下载）**

- GUI（`idm-gui`）早就通过 yt-dlp 支持 YouTube 等视频页；Go 服务端此前只会把
  watch URL 当普通 HTTP，下到的是 HTML。
- 新增 `URLLooksLikeVideoPage`（按主机名识别 YouTube / Vimeo / Bilibili 等），
  在 HLS/DASH 检测之前路由到 `RunYtDlp`。
- `RunYtDlp` 调用本机 `yt-dlp`（或 `python -m yt_dlp`），解析进度行，
  经现有 Sink 发布到本地目录或 S3；缺 yt-dlp 时给出可操作的报错。
- 配置项：`enable_video_page_detection`、`cookies_from_browser`、
  `yt_dlp_binary`、`proxy`（与 GUI 语义对齐）。

受影响文件（相对路径）：

- `internal/download/videopage.go`、`ytdlp.go`、`videopage_test.go`（新增）
- `internal/configs/download.go`、`internal/logic/downloader.go`（修改）
- `configs/local.yaml`、`README.md`（修改）

关联需求：服务端与桌面端能力对齐（粘贴 YouTube 链接即可下）

---

## 2026-12-23 01:00 · AI助手

**变更概要（备用地址自动换源）**

- 新建下载可以为单个链接填写最多 8 个备用地址。
- 主地址失败后，任务改用下一个备用地址重新排队。换源前丢掉上一处的半成品和断点，避免把两个源的字节拼在一起。
- 磁盘写满或没有写权限时不换源，失败原因仍指向本机磁盘。
- 队列显示剩余备用地址数量，以及「已换用备用地址」。

受影响文件（相对路径）：

- `internal/logic/mirrors.go`、`internal/logic/mirrors_test.go`（新增）
- `internal/logic/download_task.go`、`internal/logic/task_options.go`、`internal/logic/task_options_test.go`（修改）
- `internal/dataaccess/database/download_task.go`（修改）
- `internal/handler/http/control.go`、`internal/handler/http/control_test.go`（修改）
- `web/src/routes/homePage/homePage.jsx`、`web/src/routes/homePage/homePage.scss`（修改）

关联需求：一个地址挂了不代表文件没了，备用地址自动接力
