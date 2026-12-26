# Changelog

## 1.2.80 — PowerCom 历史绑定治理

- 按节点与端点对账迁移改名后的 PowerCom 绑定；当前 inventory 不存在的孤儿绑定自动禁用，不再占用设备三路容量与槽位。同步、删除 inventory/节点、恢复和动作校验都在统一锁内处理，活跃租约受保护。
- 由有效绑定重建 `DeviceSerialPort(role=power)` 与动作投影；虚拟设备手工串口候选排除 power 投影，修复改名后电源通道在资源池中消失的问题。
- 新增管理员只读诊断 `GET /api/powerres/diagnostics`，以及默认预览的 `POST /api/powerres/reconcile`、`POST /api/powerres/prune-stale`；Worker 每小时执行只读巡检，不自动物理删除。升级与验收见 [1.2.80 说明](docs/1.2.80.md)。

## 1.2.79 — 串口归属与离线电源租约

- 实体与虚拟设备共享节点串口归属检查。实体与虚拟设备各最多三路串口、三路 PowerCom。离线串口仍计数，已收回的端口恢复时复核容量。历史虚拟设备可继续使用原配置，保存新接线时执行新上限。
- 设备接线与 CtrlRes 换绑支持按节点和关键词筛选串口，离线节点仍可查看。association-options 保留 items 结构，新增可选 node_id、q 和候选字段 node_ip、node_status，兼容旧调用。
- 管理员可在设备接线与 CtrlRes 串口列表确认强制换绑，填写原因并在满额时选择替换端口。真实占用、历史多归属、端侧收回和虚拟设备最后一项资源均受保护。普通绑定不再允许直接覆盖其他设备。
- MCP 设备列表默认包含可强制申请的离线设备，可传 include_force_claimable=false 关闭。Web 与 MCP 可用显式实体 device_id 直接申请可上电的离线设备，兼容 force_offline=true。健康 PowerCom 保持 available，依据返回的有效槽位执行上电。未恢复就绪时回收租约后保持离线。
- PowerCom 能力卡或通道显示 degraded 时仍可申请可控的离线设备。中心检查注册、挂接、节点心跳、通道占用和 power_on 指令，重复申请时重新筛选可用槽位。
- 中心端迁移新增可空的人工归属、版本、派生配置来源与离线租约标识。旧数据不按地址推断来源。注册和心跳字段兼容旧端，无需同步升级 registrar。升级和验收见 [1.2.79 说明](docs/1.2.79.md)。

## 1.2.78 — 手机登录协助仅在安全页面显示实时扫码

- 手机「扫一扫」仅在 HTTPS 安全上下文且浏览器提供摄像头接口时显示「扫码 / 数字码」双页和实时扫码。
- HTTP、非安全页面或受限环境打开协助弹窗直接进入数字码，不再显示扫码页签或“当前连接不支持实时扫码”；仍可拍照、从相册识别二维码，以及查看已授权电脑。
- 摄像头权限被拒或打开失败时，HTTPS 扫码页仍保留拍照、相册和重试。扫码链接进入后仍先读取登录码再清理地址，页面路由不再提前改写 `#scan=`。

## 1.2.77 — 虚拟设备串口浏览器打开改走 TRES shell

- 虚拟调试设备详情「浏览器打开」与 COMRes 共用 TRES `shell.html?node_id=&slot=` 入口（含 tty/baud/nl_api），不再请求 `/api/comres/console-url` 拼接 ELSB `/shell#t=`。
- 子路径部署、HEAD 探活与节点 hub 备用入口与 COMRes 一致；缺少 node_id 或 slot 时提示且不打开错误地址。

## 1.2.76 — 虚拟调试设备共享权限对齐普通设备

- 虚拟调试设备（DBG-）默认 `share_scope=shared`，所有有效 token 可查看并申请空闲配置；支持 `private` 个人独享与 `restricted` 指定名单（账号邮箱、凭据 `agent_label`）。管理员与设备所有者始终放行。
- Web 创建/编辑虚拟设备可设置共享方式与允许名单；MCP `res_apply` / `res_debug_apply` / `res_debug_device_edit` 与 Web 申请按同一 ACL 判定。编辑、删除、续期与邀请仍仅所有者或管理员。
- 升级时为既有 `debug_device` 补齐共享列，旧设备默认放开为公共。

## 1.2.75 — 调试租约强制释放与页面路由历史

- 调试租约强制回收覆盖端侧预留（RESERVED / origin=node）：管理员可按 lease_id 精确释放，端侧未确认时保持「释放中」，终态重复回收幂等并写审计；确认框展示设备、节点、COM、电源通道和完整租约编号，并提供「释放预留 / 取消邀请」入口。
- Web 控制台顶部页面、设备中心机型明细、CtrlRes 卡片与设备详情写入地址栏和浏览器历史，刷新及深链接可恢复对应页面；后退逐级返回内部页面，不再跳回上个站点。
- 手机登录协助在浏览器不支持实时扫码或相机打开失败时，支持拍摄电脑登录二维码或从相册选择；六位数字码保留前导零并兼容全角数字与分组输入。
- 同步 DeskSerialHub 端侧仓库引用：端口表局部刷新、主列表隐藏适配器 SN 列、DebugGuard 过期预留清理与 lease-serial 日志；Windows 端点程序需按端侧发版流程单独打包。

## 1.2.74 — 能力卡片显示电源备注

- 设备详情顶部电源能力卡片的「详情」折叠区增加备注。优先显示本页绑定行的最新备注，保存后无需刷新整页即可看到新值；无匹配绑定时回退能力快照。较长备注可换行，悬停可看全文。

## 1.2.73 — PowerCom 绑定备注

- 每路电源绑定可填写自由文本备注。管理员在设备详情「已绑定到本机」中编辑，空内容保存即清空。
- 备注透出到 MCP 查询/申请结果、能力快照和租约快照，供申请到该资源的 Agent 参考。不引入用途分类。

## 1.2.72 — 设备详情电源配置恢复三路绑定

- 设备详情「电源配置」按已启用电源绑定数判断：0/1/2 路可继续绑定第 2、3 路，满 3 路才阻止新增。停用绑定不计入上限。
- 「已绑定到本机」显示当前启用路数（如 1/3）。满 3 路时提示先解绑，候选绑定按钮禁用。

## 1.2.71 — 同接线 Android 本地 MAC 自动回绑

- 已建档设备因身份未知或取消共享清空绑定后，同一节点、COM 和 USB 接线再次上报该 Android 本地管理 MAC 时，自动绑回原设备，不要求 ADB 在线。
- 其他端口或节点上报相同本地管理 MAC 时仍记为 network_conflict，避免随机地址串台。仅 IP 命中的既有 ADB 核验要求保持不变。

## 1.2.63 — 定向更新检查与只读诊断

- 管理员从 CtrlRes 或 MCP 通过心跳请求单台端侧检查更新，支持状态回执。
- 支持独立授权的端侧只读诊断，兼容旧端。

## 1.2.62 — 串口重注册与暂定身份

- 对已停用的历史串口声明调整探测授权，保留租约、任务和人工绑定保护。
- 支持弱指纹暂定登记、显式重新共享、临时离线保留及逐口状态回执。

## 1.2.61 — 串口终端回看与搜索

- 上滑暂停跟随、手动锁定、搜索和异常高亮，支持毫秒时间戳与接收日志导出。
- 按批次渲染，历史和积压缓冲达到上限时提示覆盖。兼容现有串口协议。

## 1.2.60 — 统一普通设备与虚拟设备的 MCP 查询

- res_list_devices 新增可选 device_type 过滤，res_device_info 支持本人可见的 DBG- 设备，res_my_leases 统一名称、状态、租期、剩余秒数、通道和能力摘要。保留原字段及 res_debug_resources。
- 查询跳过串口过期清理，隐藏其他账号的租约详情。资源调度页统一虚拟设备和租约编号的显示宽度，保留完整编号。
- 改进串口指纹与多网卡身份核对，在租、人工绑定和身份冲突场景保留保护。

## 1.2.59 — 区分虚拟设备的 PowerCom 通道

- 编辑虚拟设备、查看绑定和确认接线变更时，显示节点、COM 口、控制器 ID 和通道号。历史记录缺少 COM 口时仍显示控制器与通道。
- 本次发布一并纳入 1.2.57 的组合设备申请和 1.2.58 的失效资源清理改动。

## 1.2.58 — 清理失效插线板与已退役节点

- 管理员可确认删除全部通道缺失的插线板，保留关联设备，防止失效上报重复登记。清理退役节点的同步引用，保护在租资源。

## 1.2.57 — 组合调试设备串口申请

- 完整凭据可发现本人可申请的组合设备串口及同组 PowerCom 通道，使用 res_apply 按设备申请整组资源。
- 扫码凭据仍限单口。工位列表会提示需要完整凭据的组合设备。

## 1.2.56 — 串口人工接线与 ADB 身份关联

- 管理员可核实风险后绑定、改绑或解绑。保护租约、串口占用、设备 ID 与人工资料。
- 支持端侧预览并确认关联已有设备，过滤通用 SN，保留实测值和操作审计。

## 1.2.55 — 管理员清理空闲虚拟设备

- 管理员可确认删除其他账户的空闲配置。保留原租约、操作审计以及其他设备的通道绑定，等待接入、使用中和释放中均禁止删除。

## 1.2.54 — 虚拟设备唯一绑定与接线编辑

- 按节点和通道保留绑定，释放租约后可按原设备 ID 复用。跨账号通过一次性认领码借用。历史冲突保留设备和在租记录。
- Web 和 MCP 展示可用及已绑定资源，允许所有者或管理员确认后修改空闲设备接线。QMFlash 只复用符合单串口授权的配置。
- PowerCom 快速恢复保留先前掉线及状态冲突事件。201 部署自动补齐运行依赖并在激活验收失败时回滚。

## 1.2.53 — 虚拟设备回收与配置复用

- 「占用」只列出正在使用的租约。等待节点确认的虚拟设备移入「异常/待修复」，管理员可按原租约重试，确认或到期前继续保护资源。
- 节点明确拒绝首次申请时回滚本地占用。跨节点只对可能已加锁的节点执行补偿，响应不确定时仍保留保护。
- 同账号、同用途、相同资源与通道设置的直接申请复用空闲配置，保留名称与历史记录，重新分配租约 ID。强制回收不删除已保存的配置。

## 1.2.52 — ID9470 本账号调试串口状态

- 区分释放中、同账号其他凭据持有。仅提示当前账号，不向他人披露租约身份，不改变授权或分配规则。

## 1.2.51 — ID9470 QMFlash 工位与串口目录

- res_serial_targets 可选 include_catalog，返回已授权工位及不可用串口的名称与原因。默认调用和可申请清单保持兼容，扫码授权同样可查看目录。

## 1.2.50 — ID9470 QMFlash 手机授权

- 手机核对电脑、三位码并确认串口下载权限。默认 1 小时，可选 8 小时或明确记住 30 天，手机可撤销。网页临时登录仍限 1 或 8 小时。
- 新增 /api/auth/assist/qmflash/create 和 qmflash/exchange，扫码授权独立于网页 Cookie，仅允许枚举、串口临时租约和直连。旧 Token 和 AI MCP 配置保持兼容。
- 服务端按 requirements.lock 安装 qrcode 8.2，部署时可随版本目录提供该纯 Python 依赖。无需迁移数据库或更新 DeskSerialHub。

## 1.2.49 — 虚拟设备跨账号借用与姓名编辑

- 同一串口重新注册时，复用已保存的适配器、节点、槽位和端点身份，防止仅因数据库行号变化丢失虚拟设备关联。
- 凭据页可编辑本人姓名，管理员也可更正其他账号姓名。同一账号下的凭据和已有通讯录同步更新，保留原 Token、权限和租约。
- 空闲卡片支持「复制给 Agent」和「自己申请」。所有者可再次复制或撤销待认领邀请，接收方使用自己的凭据和配额认领。释放后保留原主、设备 ID 和保留期限。
- 本地会话短暂占用时自动复查一次。再次申请或邀请时，端侧确认的空闲 TCP 连接可经用户确认后断开，活跃连接、下载和其他租约仍受保护。

## 1.2.48 — ID9470 串口占用与确认断开

- 在虚拟设备申请、MCP 串口控制中显示忙因，配合 DeskSerialHub 1.2.62 支持确认后断开指定串口的空闲 TCP 连接。

## 1.2.47 — 资源调度展示虚拟设备占用

- 在资源调度的占用表中显示虚拟设备租约、使用者、串口和电源通道，按使用租约显示到期时间。点击设备 ID 可直达对应卡片。
- 管理员可查看全部占用，普通用户仅可查看本人虚拟租约。前台每 15 秒刷新，已释放的配置不计入占用。

## 1.2.46 — 虚拟设备卡片与独立保留期

- 端侧默认等待认领 30 分钟。成功认领或直接创建后配置默认保留 72 小时，使用租约仍受 24 小时上限约束。
- 设备中心支持按稳定 ID 搜索、复制、编辑、续期和重新申请。Web 和 MCP 单次最多延长配置 7 天。
- 复用时重新核验硬件、配额与占用。升级时保留正在使用的设备，正常释放后不再占用硬件。

## 1.2.45 — 串口设备身份核实与归类

- 复用已登记的 ADB 设备前，核对串口与近期 ADB 观测的 MAC，避免按 IP 重复建档。
- 新增待确认设备视图，支持推荐品类、确认归类、核实并合并。未确认的串口档案暂不参与调度。
- 合并时保留正式设备 ID，保护人工绑定、在租设备和活动任务，记录审计。已取消的端侧共享不会重新开启。

## 1.2.44 — 租约串口直连
- 新增 res_serial_targets，按当前凭据枚举已持有和可申请的下载串口。连接时可传入 resource_id 校验选中时的绑定。

- 新增 res_serial_stream，通过 TCP-COM 地址核对租约并签发端侧一次性 QMS2 通道。旧端保留原有串口和 Modem 功能。

## 1.2.43 — 端侧虚拟设备接入

- 设备中心 → 虚拟设备，管理员或指定接入人可在等待接入的端侧设备上点「复制给 Agent」。剪贴板不可用时可手动复制。
- 接入指令含一次性认领码，只发给目标 Agent。复制不占用设备、不延期，原端侧码继续可用。指定账号限制不变，任一码认领、端侧重置、取消或到期后旧码均失效。

## 1.2.42 — 临时登录权限

- 扫码和数字码登录沿用原账号权限，保留 1 或 8 小时有效期和手机远程退出。临时登录不能查看或签发长期 Token，也不能授权其他设备。

## 1.2.41 — 网页扫码授权

- 微信、手机相机和 TRES 内置扫一扫共用登录二维码。手机登录后自动进入授权确认，过期可输入新数字码。电脑仍默认使用 Token 登录。

## 1.2.40 — 手机授权电脑登录

- 电脑默认使用 Token 登录，点击「扫码登录」后显示两分钟有效的二维码和六位备用码。登录后不显示扫码入口。
- 手机支持扫码、相册识别、数字码确认及远程退出。电脑临时会话可选 1 或 8 小时，仅有普通用户权限。

## 1.2.39 — 统一问题反馈入口

- TRES 和 DeskSerialHub 共用网页反馈表单，可粘贴截图和日志，管理员可按权限查看附件。配套 DeskSerialHub 1.2.59。

## 1.2.38 — 虚拟设备 V2

- 设备中心统一展示虚拟设备，按节点选择资源，支持跨两个节点创建、权限隔离及租约交接。
- 支持零输入创建，保留失联通道的独占保护，显示串口冲突原因。配套 DeskSerialHub 1.2.58。

## 1.2.37 — 设备租赁记录

- 设备详情的健康摘要下展示近 72 小时的租赁记录，支持分页和查看详情。管理员查看全部，普通用户仅查看自己的租约。

## 1.2.36 — 节点资源自检状态

- 回传 PowerCom 与串口自检状态，配套 DeskSerialHub 1.2.56 的本地探测修复。

## 1.2.35 — 私有临时调试设备与三路 PowerCom

- DeskSerialHub 1.2.55 支持节点预占、一次性认领、指定账号和自动回收。Web 与 MCP 共用调试租约。
- 实体设备最多启用三路 PowerCom，多路操作必须选槽位。迁移保留用途标签与前三个不同槽位。
- 临时调试组合要求端侧注册 debug_guard 能力，受保护期间使用认证租约工具。

## 1.2.34 — 串口指纹矫正

- 新增节点探测互斥、人工登记和实测冲突复核，保留原始观测与审计记录。

## 1.2.33 — 巡检写锁

- 逐台提交巡检结果，避免离线设备探测延迟阻塞注册与心跳。探测期间状态或地址已变化时丢弃过期结果。

## 1.2.32 — 实测有线设备登记

- 无板卡 SN 且 eth0 使用本地管理的连续地址时，按节点、串口、串口桥和实测 MAC 独立登记，详情显示网卡观测值。保留同址历史和人工绑定。

## 1.2.31 — 多网卡设备身份

- COMRes 注册与心跳使用同一指纹内的板卡 SN、主 MAC 和网卡别名，保护在租、任务中和人工绑定的设备。
- 设备详情列出网卡、观测地址和疑似重复记录。管理员可确认别名、设置主网卡，或在空闲时将串口占位记录及其电源配置合入原设备。

## 1.2.30 — 端侧空闲更新窗口

- 201 激活并验收新服务后默认清理历史代码，保留运行数据。两库发布器校验新正式包后清理同发行版旧包，均支持 `--keep-old`。

- 支持 TRESEndPoint 和 MCPEndPoint 申请短期维护窗口。设备租约、刷机、串口占用和电源租约会阻止维护，新租约与维护请求按节点互斥。

## 1.2.29 — U-Boot 串口恢复

- 增加 FrameX 和 QM10XV 的恢复预检、按品类查询日构建及鉴权工具包下载。QM10XV 宝威版已验证 RAM 变频传输。

## 1.2.28 — 租约串口控制与 Modem

- 设备申请、重复申请、排队确认和设备详情的 serial_channels 增加 capabilities。仅匹配 DeskSerialHub 注册的共享端口，被动 TCP-COM 不提供端侧控制。
- 新增 14 个 MCP 工具。端口操作核对租约凭据、绑定和节点授权。切速、Modem 任务独立调用，租约回收时清理。
- 修正真实 ADB 可达时的串口离线误判，区分设备与串口原因。详见 [租约串口指南](docs/lease-serial.md)。

## 1.2.27 — 串口注销和电源清单一致性

- DeskSerialHub 标准版、RSB 版和集群对端最低版本为 1.2.43。旧端写入返回 HTTP 426，升级清单和下载保留原鉴权。部署前先准备两种发行包。
- 注销按当前连接条件删除。PowerRes 先校验整批清单，按节点、会话与序号防止重复和过期写入。启动迁移为 power_res_node_cap 增加两个可空 BIGINT 字段。

指纹卡显示注册 SN。注册和心跳按批处理板卡身份互换，区分自动绑定与占用期限。统一串口链路判活、设备详情和申请检查。

## 1.2.23 — 电源通道：设备未接在界面上说得清楚，时间不再差 8 小时

- **根因 1（时区）**：`_inventory_row_dict` 用裸 `isoformat()` 输出 `updated_at` / `stale_since`，SQLite 取回是 naive datetime，浏览器 `Date.parse` 按本地时区解析 → 「陈旧 5 分钟」显示成 481 分钟（8 小时偏移）。新增 `_utc_iso_z()` 统一输出带 `Z` 的 UTC ISO8601，覆盖 inventory / stale_since / bind 回执。
- **根因 2（前端不认新字段）**：`powerresDevices.js` 只按 `state` 判活且 `FAIL_STATES` 不含 `off`，`state=off` 被算作在线 → 顶表「在线 4/4」；`App.vue` 的 `prStateTag` / `prBlockedReason` 未映射 `device_absent` → 落到「已绑定」。
- **改法**：聚合层优先信任后端结论（`device_state=absent` → 缺失；`online` 布尔归口；其次 `channel_health`；最后回退 `state`，`off`/`absent` 不算在线）；新增 `absent_n`，顶表摘要改为「在线 N/M」「在线 N/M · 缺失 K」「缺失 K/M」（全缺失不再写「在线 0/4」）。
- **界面文案**：通道状态列主文案改为中文健康标签（在线 / **设备未接** / 设备离线 / 未注册 / 待确认），`state` 原文降为次要小字；`device_absent` 时显示后端 `error`（如「COM14 不存在」），不再拼「状态陈旧 N 分钟（设备侧读取失败）· name / COM」长句；`stale_unknown` 才提示「N 分钟未更新」。
- **动作按钮**：`device_absent` 时「绑定」置灰并带原因 tooltip（后端 `POWERRES_BIND_DEVICE_ABSENT` 前置拦截）。
- 测试：`tests/test_powerres_timezone_iso.py`（Z 后缀 / aware 转换 / stale_since 带 Z）。

## 1.2.22 — 电源通道：设备缺失第五态 hub_absent

- **上游契约（hub 1.2.18）**：`devices[]` 增 `device_state` / `error` / `error_code` / `probed` / `last_probe_at_ms` / `sn`，`online` 三态可空；`channels[]` 增 `present` / `last_query_error`。字段缺省完全退化为 1.2.21 行为。
- **数据层**：`PowerResInventory` 增 `device_state` / `error_code` / `error` / `probe_at`（毫秒）；迁移幂等 ALTER，历史行 NULL=未知。
- **channel_health 五态**：`unregistered` → `hub_absent`（`device_state=absent`，优先于 offline）→ `hub_offline`（失败类 state 或 busy/faulted）→ `stale_unknown` → `ok`。
- **bind**：`hub_absent` → `POWERRES_BIND_DEVICE_ABSENT`（文案含 error_code/error）；`stale_unknown` 仍放行（防回归）。
- **动作闸门**：`hub_absent` → `POWERRES_CHANNEL_DEVICE_ABSENT`（不 probe）；busy/faulted 走 `POWERRES_CHANNEL_OFFLINE` 且 message 带 error_code；stale 探测细分 `ENDPOINT_UNREACHABLE` / `NO_REPLY`（保留 `UNREACHABLE` 兜底）。
- **事件**：`absent↔ok` → `power_device_lost` / `power_device_recover`；`absent`∧`state=on` → `power_state_conflict`。
- 测试：`tests/test_powerres_device_absent.py`。

## 1.2.21 — 电源通道：停更 ≠ 离线（channel_health）

- **根因**：`_channel_offline_row` 把 hub 明确失败态与「sync 数据停更」混为一谈（默认 2×30s=60s 即判离线），网络抖动时 `bind` / 电源动作被拒，文案还写「离线」；与 hub 周期 full 对账 600s 矛盾。
- **语义拆分**：新增 `channel_health` → `ok` / `stale_unknown` / `hub_offline` / `unregistered`；软阈值 `max(3×hb, 90s)`、硬阈值 `max(full_reconcile_sec+2×hb, 软+60s)`，优先用节点上报的 `sync_mode` / `full_reconcile_sec` / 心跳。
- **bind**：仅 `hub_offline` / `unregistered` 拒绝；`stale_unknown` 放行并回执 `state_stale` + `state_age_s`；离线文案改为「hub 报离线」。
- **动作闸门**：`hub_offline` 仍 `POWERRES_CHANNEL_OFFLINE`；`stale_unknown` 先向通道端点发 status/query（3s）——有回包则刷新 inventory 并继续，无回包 → `POWERRES_CHANNEL_UNREACHABLE`。
- **API 字段只增**：inventory / changes / 设备能力卡透出 `channel_health`、`state_age_s`。
- 测试：`tests/test_powerres_channel_health.py`；全量 831 passed。

## 1.2.20 — 串口终端换行/回车可配置 + 撤除下行洪水保护

- **显示换行三档**：`shell.html` 关闭 `convertEol`，改流式归一化（可处理 CRLF 跨 chunk）：`auto`（默认，等价旧行为：裸 LF→CRLF、裸 CR 保持）、`normalize`（CR/LF/CRLF 一律 CRLF）、`raw`（透传）。只影响渲染，不改后端字节与落盘日志。
- **回车发送三档**：`enter_newline` = `cr`（默认）/`lf`/`crlf`，只影响 Enter 键产生的字节。
- **权威源在端侧**：值存 deskserialhub 端口配置（`display_newline` / `enter_newline`，跟 COM/SN 走，`PUT /api/ports/{sn}/params` 写入、`GET /api/ports` 输出）；TRES 新增 `GET/PUT /api/wirelog/nodes/{node}/ports/{slot}/shell-newline` 透传，不存第二份权威；浏览器本地立即生效 + localStorage 缓存 + 写回端侧，离线仅提示「仅本地生效」不回滚界面。
- **撤除下行洪水保护**：删除 1.2.19 的 `shell_flood.py`（重复行折叠/40 行每秒限速/8KB 帧上限）及相关配置与测试，WS 下行 `{"type":"out","data":...}` 恢复原始字节直出，不折叠、不限速、不截断帧。
- 文档：`docs/shell-newline.md`。

## 1.2.19 — 串口终端下行洪水保护

- 现象：现场打开 COM3（deskserialhub 共享串口节点，115200）后 shell 终端被 `_alloc:` 持续刷屏，实测约 1.6 万行/秒、166 KB/s，远超 115200 的物理上限，来源为设备固件 debug 输出（非 TRES/hub 产生）。浏览器端因此长时间卡顿、白耗带宽。
- 新增 `app/domain/shell_flood.py`：`ShellFloodConfig` / `ShellFloodFilter`，在 shell WebSocket **下行**做三级抑制——连续重复行折叠成 `×N`、下行限速（默认 40 行/秒）、单帧 8 KB 上限；折叠计数提示每 100 行刷新一次。
- `app/api/wirelog_router.py` 的 shell 下行统一走 `_send_out_filtered` / `flood.feed` / `flood.flush`；**只影响显示**，上行写入与对端 TCP 原始字节不受影响，日志落盘逻辑不变。
- `app/config.py` 新增 `shell_flood_enabled`、`shell_flood_fold_after=2`、`shell_flood_max_lines_per_sec=40.0`、`shell_flood_max_frame_bytes=8192`、`shell_flood_fold_refresh_every=100`。
- 离线重放同量级字节，下行字节削减约 99.85%。新增 `tests/test_shell_flood.py`。
- **1.2.20 已撤除**（策略性修复，改为保证真实数据原样可达）：删除 `shell_flood.py` / 相关配置与测试，WS 下行 `{"type":"out","data":...}` 恢复原始字节直出，不折叠、不限速、不截断帧。

## 1.2.18 — 数据维护：显示「上次清理」时间与条数

- 后台 `comres_prune` 每 60s 自动跑一次（`comres_prune_interval_s`），原来只有「清理无效资源」按钮且点了永远 0 条，容易被误认为没生效。
- `app/domain/comres_prune.py` 新增 `record_last_run` / `get_last_run`：真实清理后把 `{at, trigger(worker→auto/其他→manual), actor, applied_count, duplicates/stale/orphan_nodes/allocated_zombie}` 覆盖写 `settings.comres_prune_last_run` 单行（不写 wl_audit，避免刷屏）。
- 新增 `GET /api/comres/maintenance/last`：返回 `{enabled, interval_s, last}`。
- CtrlRes「设置 → 数据维护」在按钮下方展示「上次清理 时间（自动/手动：actor）· 处理 N 项 · 重复 a / 失效 b / 孤儿 c / 僵尸占用 d」；无记录时提示后台自动清理周期；手动点击清理后即时刷新该行。

## 1.2.17 — 机型 chip 计数改成「可用/总数」

- 顶部机型 chip 原显示「可用/在租」（如 `framex 9/0`），在租恒为 0 时尾巴没有信息量；改为「可用/总数」（`framex 9/13`），只有存在在租或占用时才追加 `·租N/占M`。
- chip 增加 tooltip：总数 / 可用 / 在租 / 占用；下拉「更多类型」使用同一文案。
- `web/tests/chips.test.mjs` 补 `toChipItem` 两例：无租约时不带尾巴、有租约/占用时带 `·租N/占M`。

## 1.2.16 — 基线判定版本线对齐 + family→project 归属修正

> 版本号统一为三段式：原 4 段写法 1.2.15.1 收敛为 1.2.16（1.2.14.1 同理，属历史标记，不再出现在运行时）。

- **问题**：旧 `extract_xos_seq()` 只取末尾数字当构建号，`V1.00.00` / `1.0.0` / `2.0.3` 被误判 `behind`；`2.0.3.x` 与 `2.0.5.10` 属两条版本线却被直接比构建号；family 侧 `collect_family_projects()` 拆 `[-_]` head，且 `_device_family_project()` 优先 `eng_config.project`（只是父项目），导致 `XOS·esl2_hk` 命中 esl2 基线、`XOS·framex_106D` 命中 framex 基线。
- **版本线** `extract_xos_seq()` → `(版本线, 构建号)`，强制 ≥4 段（≥3 段版本线 + 1 段构建号），去 `V` 前缀 / 每段前导零、保留段数；不足 4 段返回 `(None, None)` → `unparsable`。
- **基线 tag** `parse_baseline_tag()`：`J969_261126`→`(None,969)`、`V2.0.5.10_J369_260729`→`("2.0.5.10",369)`、`2.0.3.30_J137_261126`→`("2.0.3.30",137)`、`liteIPC_J98_260820`→`(None,98)`。
- **判定** 新增 `different_line`（双方版本线归一后不等，不比构建号、无 delta）；任一方无版本线时按 seq 比；结果附 `device_line / baseline_line / device_seq / baseline_seq` 供 tooltip。
- **归属** `_family_project_token()` 整段保留；`collect_family_projects()` 不再拆 head；`families_for_daily_project()` 严格等值；`_device_family_project()` 以 `fw_family_label` 为准；刷新日志打印 matched / unmatched_families。
- **展示** `different_line` 灰「非同一版本线」（tooltip 含设备/基线版本线原文）、`unparsable` 灰「无法对齐」、`ahead` 灰「高于 Daily」+「可能不是同一编号体系，需人工确认」、`behind` 橙「落后 N 个构建」；XOS 设备列表也显示基线徽标。

### 验证
10.25 现库临时拷贝 `/tmp/bl_check.db` 重跑 `refresh_baselines.py --base http://172.16.1.201/Daily/XOS`（97 台）：behind 37→9、unparsable 14→35、different_line 0→8；esl2_hk 全部归 esl2_hk，framex_106D / liteIPC-nor4m 转 no_baseline。全量单测通过；`npm run build` 通过。

## 1.2.15 — 固件基线模型（XOS Daily 自动 / Android·NUTTX 人工）

- **表** `firmware_baseline`：`(scope, scope_key)` 唯一；XOS=`xos_project`+Daily 项目名；人工=`product_type`+`type_code`。
- **领域** `app/domain/baseline.py`：解析 Daily 首页/序号目录/`CURRENT-build_<tag>.tar.gz`；最近 10 个序号内取最大且带 tar 的为基线；别名 `qm10xv_evb↔qm10xv_full` / `nxf7↔nxf7e` / `IPC↔北觅 IPC`；未命中不模糊匹配。
- **判定** `judge()`：XOS 比序号 → `latest/behind/ahead/unparsable`；Android 比 `os_version|build_id|incremental` → `match/drift`；NUTTX 比归一化 `firmware_version`；无基线/`unparsable` 展示「无基线」，禁止猜落后。
- **API**：`GET/POST/PUT/DELETE /api/firmware/baselines*`；`GET /api/devices` 的 `config.baseline`（列表批量加载基线表）。
- **UI**：配置列 tooltip 增基线行；Android/NUTTX 追加一致/漂移/无基线徽标；`ahead` 黄标「领先」；设置页「固件基线」小节（刷新 + 人工标注）。
- **定时**：worker 每日 04:10 刷新（`RES_BASELINE_AUTO_REFRESH=0` 可关）；备选 `scripts/refresh_baselines.py`。

### 测试
`tests/test_baseline.py`：序号/tag/别名/未匹配、judge 五态、Android match/drift、空最新目录回退。

## 1.2.14.1 — 占位 build_config 不再误判为已采集指纹

- **问题**：backfill 把 Android fallback 身份（仅 `brand`/`device`，`platform`/`build_type`/`build_id` 全空）写入 `device.build_config`；`check_device` 仅凭 brand+device 非空就判 `fingerprinted`，未 probe 的机也显示「已采集」。
- **判定收紧** `consistency.check_device()` android：`fingerprinted` 需 `build_type` 非空且 `platform` 或 `build_id` 至少一个非空；否则 `state=unknown`、`config_source=none`、`defconfig_short=None`（前端「未采集」）。
- **实测标记** `os_probe.apply_probe_to_device()`：写入 `build_config` 时补 `"source": "getprop"`。
- **回填** `scripts/backfill_firmware_identity.py`：占位 `build_config` 不落库；新增 `--clean-placeholder-build-config`（默认 dry-run，`--apply` 才写）清理现库占位。

### 测试
`tests/test_config_state.py`：占位→unknown、实测 user→vendor_release、userdebug+test-keys→eng_build；backfill 占位不落库。

## 1.2.14 — 探测合并 + 配置列按 os_kind 分派

- **探测合并**：设备页「探测」在健康达 L3 时同请求内继续识别固件身份；返回体增 `firmware: {os_kind, fw_family_label, os_version, config_state}`；L0/L1/L2 不跑固件探测。固件超时/失败只记 `last_probe_error` 固件分项，不影响健康流转。`/probe-os` 保留作单独重探。
- **配置列分派** `consistency.check_device()`：按 `os_kind` 选数据源；新增 `config_applicable` / `config_source`；`state` 增 `not_applicable`。
  - `linux_xos` → `eng_config`（legacy「老固件」仅此档）；`android` → `build_config`（有 brand+device 即 fingerprinted）；`linux` 无 eng_config → `not_applicable`；`nuttx` → `not_applicable`。
  - Android 包性质 `verdict`：`user`(+release-keys)→`vendor_release`（量产包）；`userdebug`/test-keys→`eng_build`（调试包）。
- **返回补全** `device_probe_os`：顶层补 `fw_family_label` / `fw_build_key` / `config_state`。
- **UI**：配置列按品类渲染；探测成功提示追加固件行；「固件」按钮 tooltip「单独重新识别固件」。`os_probe` 补读 `ro.build.tags`。

### 测试
`tests/test_config_state.py`：5 种 os_kind 分派断言 + L3 合并固件 / L1 跳过 / probe-os 返回体。

## 1.2.13 — 回填时把已有版本证据播种到 os_version

- **问题**：legacy 库 `firmware_version` / `build_fingerprint` 有值，但 `os_version` 只在真实 probe 时写入 → UI 固件列变成 `[family] —`，看不出版本。
- **回填播种** `scripts/backfill_firmware_identity.py`（`os_version` 为空时）：
  1. `firmware_version` 非空 → 直接作 `os_version`；能匹配该机型 `version_pattern`（缺省默认模式）则同时写归一化 `firmware_version`，匹配不上保留原串。
  2. 仍空且 `build_fingerprint` 为 Android（`:user`/`:userdebug`）→ 解析 `release`→`os_version`、`incremental`→`fw_build_id`。
  3. 非 Android 指纹 → 只写 `fw_build_id`，不猜 `os_version`。
  4. 两者皆空 → 保持空；dry-run 统计「无版本证据 = total − os_version 非空」。
  - 追加 `probe_evidence` `{rule:"seed", source, snippet}`，`probe_confidence=60`，**不改** `os_kind_source`。
- **展示**：`format_firmware_display` / 固件列版本为空时显示 `[family] 未采集`（灰色），有值时 `[family] V1.00.01.125`；同 family 直方图按版本字符串原样分组（含「未采集」桶），不做跨命名合并。
- 201 现网副本（97 台）dry-run：`os_version` 播种后非空 **53**（≥51），无版本证据 **44**。

### 测试
`tests/test_backfill_os_kind.py` 新增 4 例（firmware_version 播种 / Android fingerprint / 无证据计数 / 非 Android 指纹只写 fw_build_id）；`format_firmware_display` 未采集断言。

## 1.2.12 — 201 实库跑通后的 family 标签归一化

- **归一化层** `firmware_family.normalize_family_token` / `normalize_family_label` + 带注释的 `FAMILY_ALIAS`：大小写折叠、`_`→`-`、去空格，只收敛已知同族异写，未知 token 不猜。
  - `liteipc` / `liteIPC` → `liteIPC`；nor4m 仍作独立 family（只收敛大小写）。
  - `esl2-hk` / `esl2_hk` → `esl2_hk`；`esl2-skw` / `esl2_skw` → `esl2_skw`；`esl2` 保持。
  - `study_lv` 的 `-debug` / `-study_baowei_debug` 是子标签（保留在 defconfig/build_config），统一收敛为 `XOS·study_lv`，不另立 family。
  - `framex-106d` / `framex_106D` → `framex_106D`。
- **SDK 包名维度**：`SDK_PACKAGE_PROJECTS={"qmipcsdk"}`，回填时忽略该 `project_name`，回退 `model_class`（qmipcsdk 原 3 台归入 qm10xh_full / study_lv / 北觅 IPC）。
- **Android 标签**：`Android·<product_device 或 model_class>`，不再拼 `android-` 前缀；来自 model_class 回退（未经 probe）的加 `(待探测)` 后缀，`probe_confidence` 封顶 50。已 probe 的仍为 `Android·<brand>-<device>`。
- **回填可观测性**：dry-run 末尾逐台打印被跳过的设备 `device_id / display_name / 原因`（实测 201 库 11 台）。
- 201 现网库副本（97 台）dry-run：family 由 22 类收敛为 18 类，`esl2*` 3 类、`study_lv*` 1 类，无 `liteipc` 小写项、无 `Android·android-`。
- 仅改标签与回填口径，不改 os_kind 探测逻辑、不改 family key（identity key 原样）。

### 测试
`tests/test_fw_identity.py` 新增 5 例（liteipc/liteIPC 同族、esl2_hk 别名、qmipcsdk 回退、Android legacy 标签、confidence 封顶）。

## 1.2.11 — 固件品类分区（按 build-info 身份）

- **数据模型**：`product_type` 增 `fw_family_key` / `fw_family_label` / `build_config`；`device` 增 `os_sdk` / `product_*` / `board_*` / `build_config` / `fw_family_*` / `fw_build_key`；老库 `migrate()` 自动补列。
- **身份键（实机校准 5.3）**：linux `sha1(linux|project|platform|defconfig_short|sha16)`；android `sha1(android|brand|device|platform|build.type)`。展示铁律 `[family_label] 版本`。
- **探测** `os_probe`：`/proc/version`（不用 uname）；XOS marker=`DB_` 前缀或 build-info `project=`；版本顺序 system→etc→build-info→TRES DB；新增 `read_build_info` / `resolve_identity` / `verify_binding`。
- **聚合** `firmware_family.group_families` + `flag_shared_version`（同版本跨 family 黄标）。
- **API** `GET /api/firmware/families`；`POST .../probe-os` 返回 identity + binding。
- **回填** `scripts/backfill_firmware_identity.py`（优先 fingerprinted config；默认 dry-run；不覆盖 probe/manual 的 os_kind）。
- **UI**：固件列 `[family] 版本` + 两级筛选 + 详情「固件身份」；未动 1.2.8/1.2.9 侧栏与 chips。

### 测试
`tests/test_fw_identity.py`；扩展 `tests/test_backfill_os_kind.py` / `tests/test_os_probe.py`。

## 1.2.10 — 固件类型（os_kind）识别体系 P0

- **数据模型**：`product_type` 增 `os_kind` / `version_pattern` / `probe_profile`；`device` 增 `os_kind` / `os_kind_source` / `os_version` / `fw_build_id` / `fw_built_at` / `probe_confidence` / `probe_evidence`；老库启动 `migrate()` 自动补列。`firmware_version` 语义改为「归一化版本」。
- **识别链** `app/domain/os_probe.py`：可注入 shell；按 Android → linux_xos → linux → NuttX → RT-Thread 判定并写 evidence；linux_xos 版本抽取复用 `device_db_version()`（行为不变）。
- **回填** `scripts/backfill_os_kind.py`：按机型写 `product_type`/`device`（`os_kind_source=product_type`，confidence=50）；不覆盖 `manual`/`probe`；默认 dry-run。
- **API** `POST /api/devices/{id}/probe-os`：探测并回写，返回 evidence。
- **UI**：设备列表「固件」列 + `os_kind` 筛选；详情「识别依据」折叠区（confidence + evidence）。

### 测试
`tests/test_os_probe.py`；`tests/test_backfill_os_kind.py`。

## 1.2.9 — 机型 chips 首行可见 7 个

- `CHIP_VISIBLE_MAX` 5 -> 7（含「全部」共 7 个，其余进「更多类型」下拉）。

## 1.2.8 — 控制台侧栏账号/版本显示 + 顶部设备类型 chips 折叠排序

- **侧栏账号去重**：`me.name` 为空或与 `me.email` 相同（忽略大小写/前后空格）时只显示一行邮箱；有独立 name 时两行（name 加粗 + 邮箱小字）。邮箱单行 ellipsis + `title` 全量；`.user-box` 加 `min-width: 0`，避免撑出横向滚动。
- **版本号不再卡在 `v…`**：登录成功（`me` 非空）后主动重拉 `/api/version` 并允许 1 次重试；loading 超过 3s 自动降级为 `v?`（title「版本号获取失败」）；点击 `.title-version` 可重试。版本号 `flex-shrink: 0; white-space: nowrap`，不被挤压截断。
- **整页横向滚动收口**：`el-aside` / `el-main` 及内部容器 `min-width: 0`；`body/#app` `overflow-x: hidden`；长文本 `overflow-wrap: anywhere`。
- **顶部机型 chips 频度折叠**：按 `score = (leased+occupied)*3 + total + 2*本机点击次数` 排序（同分 total 降序、再 type_code 字典序）；首行最多 5 个（含固定「全部」），其余进「更多类型 ▾」下拉；选中项若在折叠区则临时上提保证可见。本机点击权重存 `localStorage["tres.chipUse"]`。`.product-chips` 改为 `flex-wrap: wrap`，不再横向滑动。

### 测试
新增 `web/tests/chips.test.mjs`（`node --test`）：排序分数、折叠数量=5、选中上提、点击计数累加。

## 1.2.7 — 配置与凭据去代码化：会话密钥 / SMTP / 守卫范围 / 窄屏收口

- **P0 会话密钥不再有默认值**：`session_secret` 旧默认串等于公开签名密钥（可离线伪造 admin cookie）。改为三级解析（`app/session_key.py`）：`RES_SESSION_SECRET`（或 `WEB_SESSION_SECRET`/`SESSION_SECRET`）> `RES_SESSION_SECRET_FILE` > `<RES_DATA_DIR>/session_secret.key`（首次启动生成，0600，重启复用）。升级后旧 cookie 失效需重新登录一次。
- **P0 SMTP 不再内置地址/账号/密码**：`SMTP_DEFAULTS` 全部清空（此前代码里带个人邮箱明文密码）。取值链改为 settings 表 `smtp.*` > 环境变量；缺失时发信抛 `SmtpNotConfigured` 并给出「去哪配」的提示，接口调用仍返回 token（`mail_error` 字段说明原因），不发信不阻塞发凭据。
- **P1 硬编码守卫扩围**：扫描范围从 `app/` 扩到 `app/ scripts/ web/src/ deploy/ systemd/`，新增「凭据字面量」规则（password/secret/api_key/token 等被赋非占位值即报错）；豁免改为 `scripts/guard_allowlist.txt`（glob + 理由），避免理由散落成行内注释。
- **P2 前端去版本耦合**：PowerRes「版本不支持」提示不再写死 `需 0.54+`，兼容性由接口探测决定。
- **P2 窄屏收口**：≤520px 下表单转单列、label 置顶，品类 chips 换行，统计数字卡不溢出；此前 380/420 宽在设备中心与接入申请页主区仍溢出 14–84px。
- **P2 信息一致性**：设备中心状态栏两处时间统一到分钟精度；「系统设置」新增版本行（版本 + stage + 来源）；修正过期注释。

### 测试
新增 `tests/test_session_key_127.py`、`tests/test_mailer_smtp_127.py`、`tests/test_guard_credentials_127.py`（含"旧 mailer 写法必被守卫拦下"的回归）。

## 1.2.6 — 控制台布局清理：单一版本号 + 消除整页横向滚动

- **侧栏版本号去重**：顶部标题旁保留 `Quamm TRES vX.Y.Z`，删除侧栏底部的第二处重复显示（同一个 `versionLabel` 计算属性，失败态也一致）。
- **整页横向滚动条**：`index.html` 增加全局样式 `html, body { margin: 0; height: 100%; overflow: hidden }` 去掉 body 默认 8px 边距；主区 `.el-main` 加 `min-width: 0` 允许在 `el-aside` 旁收缩；设备明细表原来的内联 `min-width: 1600px` 改为由 `.device-table-wrap` 内部横向滚动承担，页面本身不再出现横向滚动条。
- **窄窗口收口**：设备明细页的工具行、搜索框（改为 `min(280px,100%)`）、分页条在窄窗口下换行，`el-pagination` 允许折行；531/900/1440 三档宽度下逐页（设备中心 / 资源调度 / 接入申请 / 凭据 / CtrlRes / 设置）实测主区横向溢出均为 0。

## 1.2.5 — 压测护栏：校验 / 批量写 / 线程池隔离 / apply 收紧

- **P0 端口校验统一**：`heartbeat`/`register` 共用 `validate_comres_ports` —— `slot >= 1`、`com` 非空且 ≤64、单请求 ports ≤256、请求内 com/com_key/endpoint 去重 → 400 `COMRES_DUP_PORT`。
- **P0 写库兜底**：捕获 `IntegrityError` → rollback → 409 `COMRES_PORT_CONFLICT`（附 com/com_key）。
- **P0 写路径批量化**：每节点 SQLite `ON CONFLICT(node_id, com_key) DO UPDATE` 批量 upsert + `_mark_absent_ports_offline` 单语句；目标每节点心跳对 `wl_port_binding` 写 ≤2。
- **P0 线程池隔离**：comres 写端点 `async` + `anyio.to_thread.run_sync(..., limiter=COMRES_WRITE_CONCURRENCY)`（默认 8）；读端点不受影响。
- **P0 限流可信化**：仅当 peer ∈ `TRES_TRUSTED_PROXIES`（CIDR）时采信 XFF；限流键 `(peer_ip, client_id)`；`_rate_buckets` TTL + 上限 10000 LRU。
- **P0 apply 准入**：`COMRES_ENROLL_TOKEN`（空=不校验）；`COMRES_APPLY_AUTO_APPROVE` 默认 **false**（pending → **202** + `request_id`，须管理面审批）；每 IP 每日签发上限默认 20。
- **P1 心跳频率**：同节点 `max(interval_s/3, 1s)` 内重复 heartbeat → 429 `COMRES_HEARTBEAT_TOO_FREQUENT`。
- **P1 全局 5xx**：未捕获异常返回 `{"detail":{"code":"TRES_INTERNAL","message":"内部错误"}}`，日志记 endpoint + 计数。
- **P1 压测脚本**：`scripts/loadtest_comres.py`；README 增「发版前压测」一节。

### 测试
`tests/test_comres_guardrails.py`；`tests/test_comres_concurrency.py`；既有 apply 用例适配默认 `auto_approve=false` / 202。

### 配置（env）
`COMRES_WRITE_CONCURRENCY`、`COMRES_ENROLL_TOKEN`、`COMRES_APPLY_AUTO_APPROVE`、`COMRES_APPLY_DAILY_ISSUE_LIMIT`、`TRES_TRUSTED_PROXIES`（亦接受 `RES_` 前缀形式）。

### 修复：DB 工程解析不一致（res_db_upgrade vs res_db_versions，201 上 nxf7e 反馈）

- **统一解析**：新增 `app/db_source.py::resolve_db_project` / `select_db_project`，两个 MCP 工具共用；同一 `(source, project_path)` 解析出的 `resolved_project_url` 完全一致。优先级：绝对 `project_path` > `normalize_source(source, project_path)`（调用方显式意图优先，不再被机型 `db_project_name` 覆盖）> 机型 `db_project_name` > `normalize_source` 兜底。
- **候选回退**：先 HEAD 探测主候选，不可达时自动切到机型/source 派生的另一可达 URL；响应新增 `resolved_project_url`、`candidates[{url, reachable, origin, status}]`、`fallback_from` / `fallback_to`（无回退为 `null`）。两候选都不可达才报 `SOURCE_UNREACHABLE`，message 列出全部 URL 与 HTTP 状态，hint 指向机型配置修正或「该 source 升级未实现」；显式 source 找不到版本不再伪装成 versions 404。
- **数据修正脚本**：`scripts/fix_db_project_names.py` 默认 dry-run，`--apply` 才写库；列表页同名目录启发式给建议，支持 `--map TYPE_CODE=URL`，不硬编码业务数据。
- **一致性回归**：`tests/test_db_project_resolve.py` 覆盖 4 个优先级分支、versions/upgrade 解析一致性、机型 404→source 200 自动回退、双 404 错误 hint。

## 1.2.4 — 消除 heartbeat 写锁 500 + 版本列 + 电源陈旧告警

- **P0 写事务与探测分离**：`comres.register` 先 `commit` 落库，再在事务外做 TCP 探测；`reach_*` 用独立短会话单条 `UPDATE` 写回；探测/写回失败不阻断 register。`probe_reach` 改为「读快照 → 事务外探测 → `bulk_update_mappings` 短事务回写」。`_mark_absent_ports_offline` 改为单条 `UPDATE ... WHERE node_id=? AND slot NOT IN (...)`（allocated 判断落 SQL）。
- **可观测**：SQLAlchemy 写事务超过 `db_write_warn_s`（默认 5s）打 WARNING（含 endpoint 路径与调用栈）。
- **P1 客户端版本列**：节点列表/详情优先 `client_app_version`，缺失回退 `sw_version`；表头「客户端版本」；API 增 `display_client_version`。`version_too_old` 本就读 `client_app_version`，未改口径。
- **P1 node token 401**：`require_node` / `require_login_or_node` 非法 token 返回 `{"code":"NODE_TOKEN_INVALID","hint":"..."}`；按节点去重 WARNING 一次（不泄露库内 token）。
- **P2 电源陈旧**：inventory / 设备聚合返回 `stale` / `stale_since`（阈值 `3 × powerres_sync_heartbeat_s`）；Web 卡片显示「状态陈旧 N 分钟（设备侧读取失败）」并带设备名/COM。

### 测试
`tests/test_comres_tx_isolation.py`；`tests/test_node_display_client_version.py`；`tests/test_require_node_token_hint.py`；`tests/test_powerres_stale.py`。

## 1.2.3 — register 即时可达性探测 + reach 加速 + 状态暴露

- **register 即时探测**：`comres.register` 对新建或 `endpoint`/`tcp_port` 变化的端口，在 commit 前并发做 TRES→endpoint TCP 探测（超时 0.8s、最多 8 口、4 线程）；写 `reach_ok`/`reach_error`/`reach_checked_at`；探测异常不阻断 register。响应新增 `reach: {checked,ok,failed}`；`ports[]` 在有值时附带 `reach_ok`。
- **reach 周期**：`settings.comres_reach_interval_s` 代码默认 `300 → 60`；worker 日志改为有变化才 info，否则 debug。
- **node-res**：`_tcp_com_item` 暴露 `reach_ok` / `reach_error` / `reach_checked_at`。
- **Web**：COMRes 端口行在 `reach_ok === false` 时显示「不可达」警示徽标（tooltip=`reach_error`）。

### 测试
`tests/test_comres_register_reach.py`；`tests/test_node_res.py` / comres reach 相关全绿。

## 1.2.2 — node-res 暴露绑定设备与 owner

### 变更：`GET /api/node-res/resource-status` 资源条目字段
- **tcp-com**：无论 `occupied` 与否，均返回绑定设备视图（与旧 `device_id`/`display_name` 并存；
  旧字段仍仅占用时非空，兼容 deskserialhub 1.2.0+）：

  | 字段 | 说明 |
  |---|---|
  | `bound_device_id` | `WireLogPortBinding.bound_device_id`；未绑定为 `null` |
  | `bound_display_name` | `Device.display_name` |
  | `device_owner` | `Device.owner` |
  | `device_register_agent` | `Device.register_agent` |
  | `device_share_scope` | `Device.share_scope`（`shared` / `private` / `restricted`） |
  | `device_allowed_agent_labels` | `Device.allowed_agent_labels` JSON → `list`；无则 `[]` |

- **powercom**：若存在 `PowerResBinding`，补 `bound_device_id` / `bound_display_name` /
  `device_owner`；无绑定则为 `null`。`holder` / `expires_at` 语义不变。
- 批量 `_devices_by_id` + 一次查本节点 `PowerResBinding`，避免 N+1。
- 鉴权 / 租约逻辑未改。

### 测试
`tests/test_node_res.py`：未占用仍有 bound、power 绑定、占用载荷不破。

## 1.2.1 — 心跳/续约一致性修复

- `res_renew` 续约同时刷新 `last_heartbeat_at`（视同一次心跳），避免只续期仍被 `heartbeat_scan` 回收。
- 授权/`res_health` 心跳块补充 `ttl_minutes`、`effective_deadline_rule` 与有效期说明；`res_heartbeat` 返回 `ttl_minutes`/`next_heartbeat_by`。
- 设置页在 TTL > interval+grace 时只读提示提前回收风险。

## 1.2.0 — 节点资源占用/detach；knock 名单按设备类型匹配

### 新增：`/api/node-res/*`（节点 token）
- `GET /api/node-res/resource-status`：按 node_id 聚合本节点 tcp-com / powercom 占用；
  tcp-com 主源为 `WireLogPortBinding.allocated_*`，powercom 主源为
  `powerres_lease.list_leases`；powercom 稳定 key=`{power_dev}:CHn`；
  响应含 `counts` 与 `truncated`（>200 截断）。
- `POST /api/node-res/detach`：资源级收回；tcp-com 只清该 COM allocation 并持久化
  `detached_by_node`（默认不 force_release 整设备 Lease；`force_device=true` 才整机收回并写审计）；
  powercom 只 release 该通道 powerres lease（`origin=node_local`）；幂等。

### 新增：`resource_detached` 409
- 串口访问（comres allocated-heartbeat / serial open）与电源动作（powerres action / lease acquire）
  对已 detach 资源返回 HTTP 409，body
  `{error,kind,key,message,detached_at}`，不与无租约/他租 403/409 混码。
- MCP `_err` 透传稳定 `code=resource_detached`，不吞不重试。
- 节点重新 `comres.register` 上报该 COM / powerres sync `register=true` 时清除 detached。

### 新增：knock 名单按设备类型匹配
- `knock_projects` 兼容扩展：`match=type|project|any`；缺 `match` 视为 `project`，
  旧写法 `project_name="*"` 视为 `any`。
- 匹配优先级：`type` > `project` > `any`（`any` 仅注册前 `allow_wildcard`）；
  `runtime_config` 校验字段互斥与唯一性。
- probe / patrol 透传 `device_type`；触发门槛不变（非 mock real + 总开关 + 名单 +
  adb 端口关 + ping 通 → 敲 → 重探 adb，禁递归）。
- 前端设置页名单 UI 支持选择匹配方式（设备类型 / 工程名 / 任意）。

### 测试
`tests/test_node_res.py`（评审清单 15–21）；`tests/test_knock_match.py`；
`tests/test_knock_probe_v2.py` 扩展；旧 `/api/leases`、`/api/powerres/leases` 行为不变。

## 1.1.1 — DB 版本兜底读 /system/version；claimable_only 排除重复登记

### 修复：`res_db_device_version` 无 `/.DB_*` 时不再只回 `version=null`
- 来源 feedback `fb_8cf1a95564d2`：qm10xd 等机型升级成功后板端无 marker，
  MM `verify_db_version` 误报无数字 build。
- `db_source.device_db_version`：一次 adb shell 合并 `ls /.DB_*` +
  `cat /system/version` + `cat /etc/version`；有 marker 时仍返回整数
  `version`/`detail`/`all`，并标 `source=db_marker`（旧键集兼容）。
- 无 marker：`version=null`，附 `system_version`/`raw` 及可选解析的
  `build_id`/`built_at`（如 `5f21098`、`20261207_094359`），
  `source=system_version`；解析失败只给 raw，**不猜 J 号、不伪造 version**。
- 全失败 `source=none`，返回最小结构，不 500。
- MCP `res_db_device_version` docstring 同步；`res_db_upgrade` 的
  before/after 自动带新字段。

### 硬化：`list_devices(claimable_only=True)` 与可申请闸同口径
- 预过滤一次查询排除 ADB/MAC 重复登记设备（`consistency.devices_with_adb_duplicates`），
  与 `_public_device` / leasing 的 0.54.35 闸一致，避免列表仍露出
  `claimable=false` 的 duplicate 项。

### 文档：重复闸版本注释与 consistency 模块说明
- `leasing` / `consistency` / `_public_device` 注释中误写的 v0.54.32 改为 0.54.35；
  consistency 模块头不再写「只打标不改变可用性」或按 sha256 全局判重。

## 1.1.0 — 占用表设备列紧凑三行；web 续租/释放；lease.origin 与 label 不覆写

### B · 占用表 / `/api/leases` 扩字段
- `GET /api/leases` 每行新增 `device_ip`、`device_model`、`coms`、`powercom`、`caps_summary`、`origin`（及健康色点用 `health_level`）。
- 批量：`DeviceSerialPort` / `PowerResBinding` 按 device_id 一次查询分组；caps 调一次 `build_summaries`（禁止逐行 `build_snapshot`）；Device `joinedload` 防 N+1；子查询异常降级为空字段不 500。
- 前端占用表「设备」列 min-width 320 三行：device_id 链接 · 名称/IP · COM/PWR/能力摘要 tag；操作列对本租约开放「续租 +30 / 释放」，admin 另保留强制回收。

### C · 租约来源与 web 续租
- `Lease.origin`（`agent`/`web`/`web_admin`）+ 幂等迁移；`web_apply` 仅在 `agent_label` 为空时写 `WebUI/<email>`；`ensure_web_admin_lease` 写 `web_admin`；agent `apply` 写 `agent`。判权（renew/heartbeat/release）不变。
- 设备页：手动申请 TTL 5/30/60（默认 5）；`ensureDeviceLease` 自动短租仍固定 5 分钟并注释说明；租约条增加续租与「来源：Web/Agent」。

### 测试
`tests/test_lease_payload_fields.py`、`tests/test_lease_cross_renew.py`；更新 `test_web_manual_lease`。

## 1.0.7 — Knock 项目名单改为从设备工程名下拉选择（不再手填）

### 现象
设置页「Knock 项目名单」的 project_name 是自由输入框，容易手误（大小写/拼写）导致 knock 精确匹配失效，
而实际可选值本来只有设备台账里那十几个工程名。

### 修复
- 候选项取自 `GET /api/dashboard` 的 `projects`（按 `Device.project_name` 分组），过滤空值与 `-`；
  进入设置页时加载一次，失败静默。
- project_name 列改为 `el-select`（`filterable`、`allow-create=false`），行内自动排除其它行已选项；
  `*`（通配，仅注册前按 IP 探测）作为固定选项，至多一条。
- 「添加一项」在无可用工程时禁用并提示；保存前校验空值/重复并中止。
- 后端校验与 knock 逻辑未改。

## 1.0.6 — COMRes 页 5s 静默轮询；探测可敲门拉起 adbd（按项目配置）

### 现象
- hub 已注册新串口后，TRES「串口资源」页长时间不出现该口，甚至需要手动点「刷新资源」；
  hub 日志告警 `免端口但未 listen` 属噪声，真正延迟来自前端页面不刷新。
- 现场设备 adbd 未起时，探测只能停在 L2（ping 通、5555 不通），必须人工敲端口才能继续。

### 修复
- 前端（`web/src/App.vue`）：COMRes 卡片新增 5s 静默轮询。仅可见 + 页激活时发；成功才写数据数组，
  失败只计数并退避（连续 3 次 → 15s）；按 `node_id + com_key/endpoint + slot/com` 原地 diff，
  内容未变不赋值，避免整表重排；nodes 页同时静默拉一次 `/api/comres/resources`；
  进页/切卡片/切页/卸载均启停，`visibilitychange` 走静默入口防双打。
  不设 loading、不弹 toast、不清空列表、不碰详情/表单。
- 探测（`app/domain/device_recovery.py`）：新增按项目配置的 knock 拉起 adbd——条件为
  「未达 L3 + adb 端口不通 + ping 通 + 非 mock」，最多 3 轮、轮间 4s、总预算 45s；
  事件码→敲击序列内化（默认 2223），只在注册前按 IP 探测时才允许通配项目；
  `probe_device` 新增 keyword-only 参数，`knock=False` 防递归；patrol 快路径与 leasing 恢复统一走该入口。

### 测试
`tests/test_knock_probe_v2.py`（8 例）+ 既有 COMRes/探测用例；全量 `pytest tests -q` 625 passed。

## 1.0.5 — 探测失败原因自诊断（adb 客户端过旧）

### 现象
`172.16.60.26:37171`（红米 Redmi 14R 5G）201 能 adb connect，但 TRES 探测恒为 L0/offline，
报「adb 已连接但 shell 无响应（adbd exec 异常）」，看不出根因。

### 根因
201 宿主只有 Ubuntu 包的 adb 1.0.39，与该机 adbd 协议不匹配 → `adb devices` 恒 offline。
换成 platform-tools 1.0.41 后同一地址立刻 `device` 且 shell 正常（本机 Windows 侧 1.0.41 复现同理）。

### 修复
- 运维：201 安装 `/opt/platform-tools/adb`（1.0.41）+ `/usr/local/bin/adb` 软链；WSL 安装 `~/opt/platform-tools/adb`。
- 代码：`prober_real._shell_dead_message()` 把 adb 客户端版本/路径写进失败原因，
  offline 时直接提示「多半是 adb 客户端过旧，需 1.0.41+」。

## 1.0.4 — exec-out 被 adbd 拒绝时回退 shell

### 现象
1.0.3 后 `dev_371e44d9cf`（adb 172.16.60.175:5555）执行 `ls /` 仍 `rc=255 stderr="error: closed"`。

### 根因
该机 adbd 接受连接与 `shell`，但拒绝 `exec-out` 通道（`error: closed`）。1.0.2 的
`_exec_out_unavailable()` 只识别 rc=127 / unknown command，漏了这种传输层关闭。

### 修复
`_exec_out_unavailable()` 增加 `error: closed` 判定 → 自动回退 `adb shell <cmd>`，
并新增单测覆盖。

## 1.0.3 — adb 二进制统一解析（修 ADB 调试 rc=255 error: closed）

### 现象
1.0.2 后 Web「ADB 调试」执行任意命令仍失败：`rc=255, stderr="error: closed"`。

### 根因
201 上同时存在两份 adb：`/usr/bin/adb`（Ubuntu 包 1.0.39）与
`/usr/lib/android-sdk/platform-tools/adb`（server 1.0.41）。`prober_real._resolve_adb()`
的候选路径里没有后者，于是回退到 1.0.39；而 5037 端口上的 server 是 1.0.41 起的，
两者版本不匹配互杀 server → `error: closed`。`adb_exec.py` 更直接硬编码 `"adb"`。

### 修复
- `_ADB_CANDIDATES` 增补 `/usr/lib/android-sdk/platform-tools/adb`、`/opt/android-sdk/platform-tools/adb`；
- `adb_exec.py` 改为复用 `prober_real.ADB_BIN`，两个入口同一口径（仍支持 `TRES_ADB_PATH` 覆盖）。

所有值得注意的改动都会记录在此文件。
版本号唯一真源是根目录 `VERSION` 文件；本文件与 git tag 仅作镜像。

## [1.0.2] - 2026-12-07

### 反代子路径 Shell 可达 + ADB ANSI 乱码

- **为什么会出现**：开发环境走根路径，线上 cpolar 以 `/tres201` 子路径反代；
  vite `base: './'` 只覆盖打包产物，`window.open('/shell.html')` 与
  `web/public/shell.html` 手写根路径资源/WS 逃逸，导致 404 / xterm 失败 / WS 连不上。
- **统一 base**：`web/src/appBase.js` 的 `appBase()` / `appUrl()`；App.vue 跨页跳转与
  `apiUrl` 全部走运行时 pathname；打开 Shell 前 HEAD 探活 + hub/内网兜底提示。
- **shell.html**：相对路径加载 `vendor/*`；WS 拼 `appBase() + api/wirelog/...`；页脚显示
  解析出的 base 与 WS URL。
- **ADB 调试**：`exec-out` 优先（回退 `shell`）；默认 strip CSI/SGR/OSC 再 truncate；
  API `keep_ansi` + `stdout_raw` / `stripped`；前端等宽 pre、历史、清/复制/显示颜色。
- **门禁**：`tests/test_web_base_path.py`、`test_subpath_proxy_smoke.py`、
  `test_adb_exec_ansi.py`；deploy README 写明 cpolar 前缀与本地子路径预览。

## [1.0.1] - 2026-12-07

### comres 忽略语义收敛 + 陈旧自动占位 TTL

- **忽略 = 设备身份优先**：`device_unregister` 对 comres 占位必写 mac/sn
  设备级 tombstone（端口级仍由 `ignore_port` 控制）；换 USB 口不再重生。
- **彻底移除也写设备级**：`device_purge` 默认同时写 kind=device + kind=port；
  `keep_device_rule=false` 回退旧语义（仅端口、清设备级行）。
- **心跳防御下沉**：`_create_device_from_port` 建档前同时校验设备级与端口级。
- **陈旧占位 TTL**：`COMRES_PLACEHOLDER_TTL_DAYS`（默认 7，env/settings 可覆盖）；
  无心跳的自动占位 → `retired`（不写 tombstone，可复用复活）；挂入 comres prune；
  admin `POST /api/comres/placeholders/purge-stale?days=N`。
- **设备中心 UI**：「自动占位」徽标（hover 来源端口/last_seen）；操作拆成
  「忽略此设备（按 MAC/SN）」与「忽略此端口」。

## [0.54.49] - 2026-12-04

### 串口就绪（shell_reachable）自愈 + 显示上次核验时间

- **连上即自愈**：`node_port_shell` 在 `sock_connect` 成功后用独立短事务写回
  `shell_reachable=True` / `health_state=online` / `last_checked_at=utcnow()`，
  不动 `probe_json`；失败静默，不影响 ws。
- **前端口径**：「串口接入」弹窗「串口就绪」列展示「可达 / 未核验」，
  hover title 带「上次核验」本地时间；`device_bindings` / 节点详情 ports
  补齐 `last_checked_at`。
- **手动探测**：L0 且有回显时写 `health_state=probe_partial`，保留上次
  `shell_reachable`，不再一刀切清零。

## [0.54.48] - 2026-12-04

### 电源绑定唯一化 + 能力卡片显示 channel

- **绑定唯一（B1）**：`bind` 写库前校验同一 `device_id` 仅允许一条
  `enabled` binding（排除本次 `(node,power_dev,channel)`）；冲突抛
  `POWERRES_BIND_OCCUPIED` → HTTP 409。幂等同通道再绑不误报；换绑到
  已被占用的目标设备同样 409。
- **部分唯一索引**：`enabled=true` 时 `(device_id)` 唯一；迁移先收敛存量
  再建索引，建失败 WARN 降级为仅应用层校验。
- **存量收敛（B2）**：同 device 多条 enabled binding 保留 `slot` 最小一条，
  其余 `enabled=False` + 禁用对应 power 口；单事务写 `binding/dedupe`
  事件；不删行、不清理 loser `SerialAction`。
- **label 刷新**：迁移把 enabled power 口 label 统一为 `{power_dev} CH{n}`。
- **能力项透出（B3）**：`_build_power_or_mode_item` 顶层新增 `channel` /
  `power_dev`，`label` 改为 `{power_dev} CH{n}`；`cap_id` 仍按 slot。
- **前端**：能力卡片标题两行（`power_dev` + `CH` badge）；已绑设备时
  「可绑定通道」整块置灰并提示先解绑；409 message 直接展示。

## [0.54.47] - 2026-12-04

### 「COMRes 设置」改名上提为「CtrlRes 设置」顶级页签

- CtrlRes 卡片 tabs 新增第三张 `CtrlRes 设置`（`?card=settings`）；原 COMRes
  子页签 `settings` 整块上提，COMRes 收缩为「节点视图 / 资源池视图」两页签。
- 页面内容按语义重组为三组（行为不变）：组织与授权（自动批准 + 待审批入口）、
  数据维护（清理无效资源）、客户端（版本策略 + 客户端下载）。
- 深链兼容：`#/ctrlres?card=settings` 直达；旧链接
  `#/ctrlres?card=comres&tab=settings`、`#/ctrlres?tab=settings`
  自动归一到 `?card=settings`。
- PowerRes 自身「设置」子页签不受影响；后端接口无改动。

## [0.54.46] - 2026-12-04

### PowerRes 租约/绑定事件入 change_log + 增量消费前端（按评审修订稿）

- **事件载荷最小化（P1-1）**：`power_res_change_log.payload` 只存
  `{op, node_id, power_dev, channel[, event]}`，不再存快照字段；`/changes`
  保持读时用 `_inventory_row_dict` 渲染完整行（前端整行替换，无需二次拉取）。
- **租约 TTL 到期有事件（P0-2）**：`expire_lazy` 到期时写 `op=lease`
  事件并显式 commit（读路径失败仅 WARN）；`/inventory`、`/changes` 轮询
  即可让增量前端租约列在一个轮询周期内更新。
- **写入点补全（P1-6）**：acquire/renew/release/force_steal/强制释放/
  expire_lazy、绑定 bind/unbind、注册翻转 disable/restore、设备删除级联
  解绑、手工登记/删除 inventory 均写 change_log 事件。
- **1s 合并**：同通道 1s 窗口内多次事件覆盖为一行（不移动 id，rev 语义不变）。
- **`/changes` 读路径不裁剪（P1-5）**：改为写路径门控裁剪（超 keep+100 才删）。
- **truncated 边界（P2-1）**：`max_rev < since`（节点 log 被清空）也返回
  `truncated: true`。
- **前端增量消费（默认关闭）**：`localStorage.powresIncremental==='1'` 或
  `?powres_incr=1` 开启；开启后 PowerRes 可见时每 10s 拉 `/changes`
  （每节点游标 Map），`removed` 删行、truncated 回退全量、patch 保留
  筛选/选中/滚动；动作/绑定/租约成功后立即拉一次；连续 3 次失败自动回退
  5s 全量轮询并提示。关闭时行为与 0.54.44 完全一致。

## [0.54.45] - 2026-12-04

### 设备编辑权限放开给被授权使用者

- **权限矩阵（PUT /api/devices/{id}，后端 device_update 为准）**：admin 全改；
  注册者可改基础字段 + 连接字段（ip/adb_port）+ 共享策略 + 锁定（机型/MAC/SN/
  asset_tag 仍仅 admin）；restricted 名单命中者可改 display_name/owner/
  position_code/ip/adb_port，显式传入共享/锁定/身份字段返回 403；其余情况
  403「只有注册人或被授权的使用者可以编辑该设备」。
- **字段分级**：ip/adb_port 的 ADB 防重复校验（DEVICE_ADB_CONFLICT）从 admin
  专属改为对所有可编辑者生效；locked 之前对任何可编辑者放开，现收紧为仅
  注册者/admin。
- **活跃租约跟随**：改 ip/port 后同步更新活跃租约（GRANTED/EXPIRING/RESERVED）
  的 lease.adb_address 为新 "ip:port"，并记录审计 device_adb_repoint；ip 清空
  时租约 adb_address 跟随置空。
- **前端**：编辑对话框 IP/ADB 端口对可编辑者开放，机型/MAC 仍仅 admin，共享与
  锁定区块仅注册者/admin；submitDeviceEdit 按权限组装 changes；设备表移除按钮
  收紧为 admin 专属。

## [0.54.44] - 2026-12-04

### PowerRes 状态同步增量协议与通道状态刷新（按评审修订稿）

- **增量同步协议（P0-2/P0-3/P1）**：`POST /api/powerres/sync` 支持
  `mode=full|delta` 与显式 `removed[]`（`{node_id,power_dev,channel}`）。
  `mode=delta` 仅 upsert 变更行、绝不自动清理未出现通道，删除只走显式
  `removed[]` 且幂等；`mode=full`（或缺省）保留旧清理语义。响应新增
  `incremental:true`、`incremental_declared`、`rev`。服务端经
  `power_res_node_cap` 记录对端是否已声明增量能力，供 hub 判断能否切 delta。
- **变更日志 / `/changes`（P0-4/P1）**：新增 `power_res_change_log` 表，每次
  full/delta sync 在同一事务内为每个实际变更通道/删除插入一行（按字段判变，
  全量对账不刷爆日志）；`GET /api/powerres/changes?since=<rev>&node_id=` 返回与
  `/inventory` 完全同构的完整行（含 `bound/bound_slot/bound_device_id/enabled/
  lease/disabled_reason/online/state_src/state_at` 快照），`since` 小于最小保留
  id 时返回 `{truncated:true, max_rev}`。rev 取该表 `id`，禁止应用层 max+1；
  每节点保留最近 1000 行并定期裁剪。
- **inventory 扩展**：`power_res_inventory` 增 `state_src`（confirmed/observed/
  cached/stale/unknown）与 `state_at`（hub epoch 秒）；`/inventory` 返回
  `{rev, channels}`。迁移幂等。
- **前端通道状态**：通道行显示「状态 + 来源标签 + 相对时间」，unknown 或
  cached 超 30min 显示「待确认」灰标；新增「刷新状态」按钮（单通道 + 整台），
  仅 `driver=relay4` 且通道 `registered && online` 时可用，其余置灰并提示原因；
  刷新实现为向 hub 发 `query` 动作（经既有 TCP `/action`），成功后立即刷该行。
- **刷新策略**：默认仍 5s 全量拉取（`POWERRES_INCREMENTAL` 默认 0），但只 patch
  变化行，避免整表重建，保留筛选与选中状态。
- **审计**：新增 `powerres_state_refresh` 事件（操作者、node/dev/ch、结果）。

## [0.54.43] - 2026-12-04

### PowerRes 实时刷新（5s 静默轮询 + 切页刷新 + 动作后立即刷新）

- PowerRes 卡片激活且浏览器窗口可见时，每 5s 静默刷新 overview + 当前节点
  inventory + 跨节点通道缓存；静默更新不设 loading 遮罩、不弹 toast、不触碰
  `prPoolNodeFilter` / `prSelectedKey` / `prDevSearch` 等筛选与选中状态。
- `prTab` 在节点视图 ↔ 资源视图切换时立即触发一次静默刷新（不再依赖手动刷新）。
- `document.visibilityState !== 'visible'` 或离开 PowerRes 页时暂停轮询；回来立刻刷一次。
- 动作成功后立即刷新：绑定/解绑（原有全量刷新）、开/关/重启、租约 acquire、
  workflow/reboot-test 启动与停止。
- 失败处理：轮询失败不弹 toast 风暴，仅页面顶部显示「最近刷新失败，重试中」；
  连续 3 次失败退避到 15s，恢复后回 5s。仅复用既有 overview/inventory/leases
  接口，未新增重接口。

## [0.54.42] - 2026-12-04

### 通道注册状态（registered）

- `power_res_inventory` 新增 `registered` 列（老行视为已注册；幂等迁移）。sync payload
  每通道可带 `register`（缺省 true 兼容老 hub）；未注册通道**不再删行**，只翻状态。
- `register true→false`：binding 保留但置 `enabled=False` + 禁用对应 DeviceSerialPort +
  释放该通道全部 active 租约（reason=forced_by_node，审计 `powerres_forced_release_by_node`），
  返回体带 `disabled_bindings`；此后 `/action` 报 `POWER_DISABLED`。
- `register false→true`：binding 命中 → 恢复 enabled + 刷新 endpoint + 幂等刷新
  DeviceSerialPort（slot 不漂移、SerialAction 不重复）；binding 缺失 → 等人工 bind；
  目标 Device 已删 → 保持禁用 + 审计 `powerres_restore_target_missing`。
- `POWERRES_NO_SLOT` 文案说明：被测设备最多 16 个电源口，32 通道插线板不能全绑一台设备。

### 通道租约（power_res_lease）

- 新表 `power_res_lease` + `app/domain/powerres_lease.py`：acquire / renew / release /
  list / expire_lazy，TTL 默认 300s（`RES_POWERRES_LEASE_TTL_SEC` 可配）；同 holder
  重复 acquire 视为幂等续约；到期惰性失效（读时置 expired + 审计）。
- 触发条件：仅当通道存在 PowerResBinding 时 `/action` 与 `/reboot-test` 要求租约；
  无 binding → admin 直操作（保留审计）。已绑定无租约/他人持有 → 409
  `POWERRES_LEASE_HELD`（detail 带 holder/expire_at）；`force=true` + `reason`（必填）
  可抢租并审计 `powerres_force_action`，缺 reason → 400。
- 路由：`POST /api/powerres/lease/acquire|renew|release`、`GET /api/powerres/leases`；
  `_domain_http` 409 映射扩展至含 `HELD` 的错误码。
- 审计事件：`powerres_lease_acquired/renewed/released/expired/denied`、
  `powerres_force_action`、`powerres_forced_release_by_node`。
- reboot-test：启动即取租约，运行期每轮 renew，stop/结束即释放；状态快照带 lease 信息。
- 前端：通道行三态（未绑定 / 已绑定 / 租借中 holder+剩余秒数）；已绑定通道点击
  开/关/重启前自动 acquire 300s，他人持有可填原因强制接管；重启测试状态行显示租约
  holder 与续约说明。

### 绑定禁用/恢复

- 解注册走「禁用」而非「解绑」：slot、DeviceSerialPort、SerialAction 全部原样保留，
  重新注册时按恢复键 `(node_id, power_dev, channel)` 原位恢复；解/重注册循环不增减
  binding 行、slot 不漂移。

### 通道可用性四态与绑定前置校验（0.54.42 追加）

- `GET /api/powerres/inventory` 每通道新增 `online` 与 `disabled_reason`
  （优先级 `unregistered` > `offline` > `device_missing` > null）。离线判定 =
  hub 上报 state 为失败类，或 sync 停更超过 2×心跳周期（`RES_POWERRES_SYNC_HEARTBEAT_S`，
  默认 30s → 阈值 60s）。
- `/action` 拒绝原因细分：`POWERRES_UNREGISTERED` / `POWERRES_CHANNEL_OFFLINE` /
  `POWERRES_BINDING_DEVICE_MISSING`（均 409，detail 带 node_id/power_dev/channel/
  disabled_reason），不再用含糊的 `POWER_DISABLED` 掩盖三种原因；人工禁用且无上述
  原因时仍回 `POWER_DISABLED` 兜底。
- 绑定前置校验（domain 层 `powerres.bind`）：仅允许「inventory 行存在且
  registered=true 且通道在线」的新建/换绑；未注册 → `POWERRES_BIND_UNREGISTERED`、
  离线 → `POWERRES_BIND_CHANNEL_OFFLINE`（409，detail 带最后上报时间）。
  已有 binding 在通道离线/未注册时保留（只禁用，不删行）。
- 前端通道行四态标签：未注册（本机使用中）/ 离线 / 绑定设备已删除 / 正常（按租约
  规则）；不可用原因下开/关/重启/重启测试/绑定全部置灰并 hover 显示原因。
- 新增测试 T10~T13（未注册/离线/设备已删可重绑/离线不等于解注册）。

### 测试

- 新增 `tests/test_powerres_lease.py`（T1~T8：禁用/恢复/10 次循环不漂移/未绑定免租约/
  租约生命周期/force 抢租/解注册强制释放/reboot-test 全程持租）。

## [0.54.41] - 2026-12-03

### 占位设备支持彻底移除（硬删 + 端口级规则）

- 新增 `DELETE /api/devices/{id}/purge`（admin）：comres 自动占位设备「彻底移除」——
  物理删除 `device` 行与仅属于它的运行数据（`device_serial_port` / `serial_action` /
  `serial_state` / `serial_log_cursor` / `power_res_binding` / `flash_job` / 历史租约），
  释放 `wl_port_binding`，取消排队；审计留档 `comres_device_purged`
  （detail 记 device_id / display_name / mac / sn / node / operator / port_keys）。
- 必须同时写端口级 tombstone（`port:<node_id>:<usb_serial|com_name>`，reason=purge）；
  有 `eng_config.comres_origin` 时只按 origin 写一条端口规则。忽略名单只显示端口行
  （节点 + COM + 适配器序列号 + 操作人 + 时间），端口行不挂已删设备的 MAC/ID，
  设备级（mac/sn）tombstone 一并清除。
- 恢复 = 删该端口 tombstone，该端口下一轮心跳正常自动建档（不强行恢复旧记录）。
- 保护：仅占位（`register_channel=comres_tcp` 且 `display_name` 以 `comres-` 开头）
  允许彻底移除；真实设备 → 409 `PURGE_NOT_PLACEHOLDER`，占位有活跃租约 → 409
  `HAS_ACTIVE_LEASE`；非 admin → 403。
- 前端：设备中心占位操作菜单三选项（忽略（保留记录，可恢复）/ 彻底移除（清干净）/ 取消），
  彻底移除二次确认文案明确「删设备+串口/会话记录、端口加入不再自动登记、审计留档、
  可在忽略名单恢复端口」；设备详情页新增「彻底移除该设备并忽略端口」。

## [0.54.40] - 2026-12-03

### 忽略扩展为端口级，换板不再产生新占位

- 忽略名单（tombstone）支持 `kind` 区分：`device`（`mac:`/`sn:` key，语义不变）
  与 `port`（`port:<node_id>:<usb_serial 或 com_name>`）；存量行默认 `device`
  （幂等 ADD COLUMN `kind`/`com_name`/`usb_serial`）。
- 心跳自动建档/复活前先查设备级 key，再查端口级 key（`node_id` 取 binding，
  `usb_serial` 取 port 上报、缺省用 `com_name` 兜底）；命中端口级 →
  `basis=port_tombstoned`，审计 `comres_auto_skip_port_tombstoned`（24h 时间窗去重）。
  同端口换板/换 MAC 不再冒出新 `comres-<mac>` 占位。
- 移除 comres 占位时同时写端口级 key：来源端口优先 `device.eng_config.comres_origin`
  （建档时记录 node_id/com_name/usb_serial，JSON 合并不覆盖其它键），
  其次 `wl_port_binding` 反查（usb_serial 从 probe/fingerprint JSON 提取）；
  推不出端口不写（不硬猜）。前端忽略确认框可取消勾选跳过（`DELETE ?ignore_port=false`）。
- 恢复按 match_key 精确删除；端口级恢复后下一轮心跳即可正常自动建档。
  人工登记命中设备级或端口级 tombstone 时按 0.54.37 规则清除（审计 detail 带 kind）。
- API：`GET /api/comres/tombstones` 返回带 `kind`/`node_id`/`com_name`/`usb_serial`；
  新增 `POST /api/comres/tombstones/port`（admin）手动忽略端口。
- 前端：忽略名单弹窗分「设备忽略 / 端口忽略」两组，各带恢复；设备详情页
  （comres 占位）新增「忽略该端口」；端口级行展示 节点+COM+适配器序列号。

## [0.54.39] - 2026-12-03

### 修正 0.54.38 存量回填判定（节点标识 registered_by）

- 现网实测 0.54.38 回填 0 条：自动占位 `registered_by` 实际写的是节点标识
  （node_id `wl...` 或节点 IP），而非 `system`，被旧判定误过滤。
- `_backfill_comres_tombstones` 判定放宽：`register_channel=comres_tcp` 且
  `display_name` 以 `comres-` 开头时，`registered_by` 允许为空 / `system` /
  纯 IP / `wl` 前缀 node_id 形态；含 `@` 的人工邮箱仍排除（真机人工注册）。
- Lease 判定保留：有租约历史的视为真退役，不宽填。
- `comres_tombstone_keys` 返回空列表时按 mac 归一化兜底拼 `mac:<key>`，
  sn 为空的自动占位也能落。
- 0.54.38 已发布的忽略/ignored 语义不变；不动现网 offline 设备行。

## [0.54.38] - 2026-12-03

### 0.54.36/0.54.37 review 收口：存量回填迁移 + 审计时间窗 + 防御下沉

- **升级含存量回填迁移（关键）**：`migrate()` 新增 `_backfill_comres_tombstones`——
  0.54.36 之前手工移除的 comres 占位设备（旧语义 retired + retired_at、无 tombstone）
  升级后会被心跳复活；迁移按保守判定回填（status=retired 且 retired_at 非空、
  register_channel=comres_tcp、display_name 以 comres- 开头、无任何 Lease、
  registered_by 为空/system），reason=migration_backfill、created_by=migration；
  幂等，只写 tombstone 行不改设备行（retired_at 保持不动），并记审计
  `tombstone_backfilled_by_migration`。
- 心跳审计去重改时间窗：`comres_auto_skip_tombstoned` 从"每轮 clear 的 set"改为按
  match_key 记 last_audit_at + 24h 时间窗，多节点/多轮心跳不再每轮刷审计。
- tombstone 防御下沉：`_reuse_retired_by_identity` / `_create_device_from_port`
  内部各自自查 tombstone/ignored，不再依赖 `_apply_auto_match` 的调用顺序。
- 统一拼 key：`_tombstoned_identity` 与 `_comres_tombstone_keys` 抽成共享函数
  `identity.comres_tombstone_keys(mac, sn)`，sn 统一大写归一（写表与查询同源）。
- tombstone upsert 捕获 IntegrityError 走更新分支（并发写者撞唯一索引防御）。
- 前端：忽略名单入口提升到设备中心工具栏常驻；占位判定补 register_channel；
  ignored 标签灰色 info + plain 空心，与 offline（红）/retired（灰实心）区分。
- `tombstone.node_id` 保留并写入（0.54.37 起写来源节点，忽略名单列表已展示）；
  不删列，理由：来源节点列已在 UI 使用且对排障有价值。

## [0.54.37] - 2026-12-03

### 移除语义纠偏：占位设备改「忽略（ignored）」，不再借用 retired；人工登记可清忽略名单
- `DeviceStatus` 新增 `ignored`：`retired` 只表示真退役/报废；手动移除 COMRes 自动占位设备
  → `status=ignored`（不写 retired_at，保留 owner/registered_by 追溯）+ 写 tombstone。
- 触发 retired 的路径保持不变：真实设备注销、pending_removal 租约到期、
  `_retire_superseded_placeholder`、duplicate_merge 源行。
- 心跳匹配/复用/建档全面跳过 `ignored` 记录（tombstone + status 双保险），端口保持未绑定。
- 人工入口不受忽略名单拦截：`device_register` / 串口手工登记命中同 MAC/SN 的 tombstone 时
  自动清除并复活（ignored→pending），审计 `tombstone_cleared_by_manual_register` + 服务日志；
  恢复按钮（删 tombstone）同样把原记录改回 pending。
- 列表/统计口径：`ignored` 不进设备总量/离线/待检，只在忽略名单展示。
- 前端：占位设备按钮改「忽略（不再自动登记）」+ 说明文案；状态列灰色「已忽略」；
  忽略名单页增加来源节点 / 操作人 / 忽略时间列。

## [0.54.36] - 2026-12-03

### 手动移除的 COMRes 自动占位设备不再被心跳复活（忽略名单/tombstone）
- 新增表 `comres_device_tombstone`（match_key 唯一：`mac:<归一化>` / `sn:<sn>`，幂等补建）。
- 移除语义分流：`device_unregister` 对 `comres_tcp` 通道且 `comres-` 前缀的自动占位设备，
  在 retire 之外按 mac/sn 写入 tombstone（reason=user_removed）；普通设备行为不变。
- 心跳自动建档/复活前先查 tombstone：命中直接跳过（不建、不绑、不复活），端口保持未绑定，
  审计 `comres_auto_skip_tombstoned`（每轮心跳同一 match_key 只记一次）。
- 重复移除按 match_key upsert（只更新 updated_at），不膨胀。
- 管理入口：`GET /api/comres/tombstones?q=`（搜索）、`DELETE /api/comres/tombstones/{match_key}`
  （恢复自动登记，下一轮心跳才重建设备）；设备中心新增「忽略名单」弹窗（admin）。

## [0.54.35] - 2026-12-03

### 同 ADB 地址防重复登记（Agent 反馈 bug 修复）
- 注册唯一校验：`device_register` 新建前按 `(ip, adb_port)` 查非 retired 设备——
  强身份冲突（可用 MAC/SN 归一化不等）抛 `DEVICE_ADB_CONFLICT`（HTTP 409）；
  对方有活跃租约且探测无可用身份佐证同一台时同样拒绝（防 DHCP 复用 IP 误改）；
  其余视为同一台走更新分支（`matched_as=adb_existing`），不再生成第二条 device 记录。
- `device_update` 改 ip/port 前做同样校验，冲突拒绝。
- 可申请口径：同 ADB 地址/MAC 存在其它非 retired 设备的，`claimable=false`，
  返回体新增 `duplicate_of`（冲突方 device_id）与 `claimable_reason="duplicate_adb"`；
  `leasing._find_available` 候选池跳过重复设备，指定 device_id 申请直接拒绝——
  展示与分配两道闸，口径统一走 `consistency.find_adb_duplicate_ids`。
- 存量合并：管理员接口 `POST /api/devices/{device_id}/merge`（body `{"target_id":...}`），
  源设备置 retired、强身份字段（MAC/SN）搬至 target 后从源清除（防撞唯一索引）、
  补齐空字段、审计 `device_duplicate_merge`；源有活跃租约报
  `DEVICE_HAS_ACTIVE_LEASE`，地址/可用 MAC 不匹配报 `DEVICE_ADB_MISMATCH`。
- 巡检：`consistency.audit_pool` 发现重复登记组时打 warning 日志（不阻塞启动）。
- 不加 (ip, adb_port) DB 唯一索引（存量已有重复行，迁移会失败），改应用层校验。
- 测试：新增 `tests/test_device_adb_uniqueness.py`（9 例）；`test_flash` 夹具
  改为每台设备唯一 IP（原夹具两台共用同一 ADB 地址，正是本次拦截的场景）。

## [0.54.34] - 2026-12-03

### COMRes 显示客户端登记位置 + PowerRes 资源视图总览
- COMRes：register/heartbeat 接收 deskserialhub 0.4.61+ `location` 字符串（≤64），
  写入 `config_json`；`list_nodes` 顶层 `location`；详情 `location.location`；
  资源池行带节点登记位置。旧客户端未上报显示 `—`。
- 前端节点视图：「位置」= 登记位置；原 `host:port` 改名「接入地址」；
  详情「位置与接入」登记位置置顶。
- PowerRes：顶部 tab「节点视图 / 资源视图 / 设置」（默认资源视图）；
  资源视图插线板总览 + 选中详情；通道表保留位置列；聚合逻辑
  `powerres.aggregate_devices`（多设备/部分离线/未绑定）。

## [0.54.33] - 2026-12-02

### COMRes 节点展示客户端上报的位置与接入信息
- register / heartbeat 合并 deskserialhub 0.4.55+ 位置字段到
  `wl_node.config_json`：`advertise_host` / `console_url` / `tcp_base_port` /
  `tcp_port_count` / `machine_name` / `platform`；缺失跳过，不清空已有值。
- `wirelog.get_node` 新增顶层 `location`（含 `console_url_effective`）；
  `list_nodes` 行增 `advertise_host` / `console_url` / `http_port`。
- 前端节点列表新增「位置」列；节点详情新增「位置与接入」卡片。
- 不改表结构、不改 `/api/comres/console-url` 行为。

## [0.54.32] - 2026-12-02

### 客户端自更新：node_token 鉴权 + 包名兼容 elsb（P2）
- `web_auth` 新增 `NodeIdentity` / `require_login_or_node` / `resolve_node_token`：
  复用 `wirelog._auth_node` 校验 Bearer node_token，与登录 cookie 并行。
- `GET /api/update/manifest`：cookie 或 node_token 其一即可；包名按
  `elsb` → `deskserialhub` → `tres-serialhub` 优先匹配（`platform=Windows`）；
  响应增 `name`；404 文案「该渠道暂无 elsb 安装包」。
- `GET /api/packages/{id}/download`：同样接受 node_token；节点下载审计 actor
  记为 `node:<node_id>`。
- 测试夹具：`tests/conftest.py` 补回 5 类机型字典（生产 `PRODUCT_TYPES=[]` 不变）；
  `test_mcp_http_full_flow` 补 `agent_info`，全量 pytest 绿。

## [0.54.31] - 2026-12-02

### 客户端版本上报 + 版本策略（P1，只提示不阻断）
- `wl_node` 迁移幂等新增四列：`client_app_version` / `client_app_channel` /
  `client_app_build` / `version_too_old`（默认 0，列表可筛选）。
- register / heartbeat / apply 从 payload 读 `app_version` / `app_channel` / `app_build`
  写入节点列（字段缺失不清空已有值）；`client_version` 语义保持不变。
- 版本策略存 `Setting.comres_version_policy`（JSON），结构
  `default / platforms / nodes`，优先级 节点 > platform > default；
  `GET/PUT /api/comres/version-policy`（PUT 仅 admin，字段级校验，非法 400 + 字段名，
  成功写 `comres_version_policy_update` 审计）；PUT `{}` / `{"default": null}` 清空恢复不限制。
- 判定 `resolve_version_policy`：命中低于阈值时 register/heartbeat 响应体回
  `version_policy`（含 package 摘要），节点 `version_too_old=1` + 审计
  `comres_node_version_too_old`；合规清 0（`comres_node_version_recovered`）。
  缺失 / 非法 app_version → 放行不弹窗，仅 WARNING。
- 新增 `GET /api/update/manifest?channel=prod|beta`（对齐 deskserialhub UpdateClient），
  P1 使用 `require_login`；P2 计划改 node_token 匿名鉴权。
- 节点列表/详情返回 `client_app_version` / `app_channel` / `app_build` / `version_too_old`；
  前端节点视图新增「客户端版本」列 + 待升级标签，COMRes 设置新增「客户端版本策略」卡片。

## [0.54.30] - 2026-12-02

### COMRes 交互收口
- 一键「退役并删除」：后端 `wirelog.purge_node`（未 retired 先补 retire 审计再级联硬删）
  + `POST /api/wirelog/nodes/{id}/purge`（仅 admin）；前端 admin 行操作由「退役」改为
  「退役并删除」，非 admin 仍为「退役」；retired 行保持「删除」。
- 隐藏「设备资源包」子页签：`SHOW_COMRES_BUNDLES = false` 开关控制，接口与页面代码保留，
  改开关即可恢复。
- 节点视图：去掉整行点击开详情，改为名称列链接 + 独立「详情」列；详情模式下点空白
  垫层或按 Esc 返回列表（el-dialog/el-message-box 打开时跳过）。

## [0.54.28] - 2026-12-01

### 功能：放开 usr 手动探测 + 探测失败原因可读
- 任意已登录用户可对非 retired 设备执行手动探测（去掉注册人归属校验）；
  批量探测仍需 admin。前端「探测」用 `canProbeDevice`，与编辑/删除解耦。
- `RealXosProber` 把 TCP 不通 / unauthorized / shell 无响应写成可读 `ProbeResult.error`。
- `device.last_probe_error`（迁移幂等）：失败写入、成功清空；列表/详情/API 与
  capabilities ADB `health.error` / `reach_ok` 可见；Web 探测失败 ElMessage 与详情卡展示原因。

## [0.54.27] - 2026-11-30

### 修复：设备身份识别 — 占位 MAC 不再合并单板 / 复活旧记录
- 根因：eth0 工厂占位 `04:a1:a2:a3:a4:a5` 被当作唯一指纹；不同单板合并进同一
  `device_id`；retire 后再 probe 会 `matched_by=mac` 复活旧行。
- 新建 `app/domain/identity.py`：`mac_match_key` / `is_placeholder_mac` /
  `is_usable_mac` / `match_device_by_identity`；comres 改用公共模块。
- L1 `prober_real`：读 eth0/wlan0 `operstate`；UP 可用优先，DOWN 可用降级；
  占位 MAC 不作 `fixed_mac`。
- L3 catalog / wirelog bind / `register_real_fleet`：归一化命中、跳过占位、排除
  retired；register existing 单向升级 MAC、空 SN 填充、唯一 retired 清 `retired_at`。
- L4 `scripts/cleanup_placeholder_mac_devices.py`：默认 dry-run；
  `--apply --clear-mac` 置 `mac=NULL`。
- 本版仍不在 ADB 路径采集 SN；MCP 对外键集不变。

## [0.54.26] - 2026-11-29

### 功能：Web admin 自动短租（串口 shell / 串口动作 / ADB / 抓屏）
- 新增 `settings.web_admin_auto_lease_ttl_minutes`（默认 30）与
  `leasing.ensure_web_admin_lease`：仅 admin 自动 `web_apply`（purpose=`web-admin-auto`）；
  幂等；他人持有不抢占（DEVICE_BUSY）；非 admin 返回 None。
- 串口 shell WS：`_ws_identity` 补 `principal_id`；admin 无租约时自动短租后可写，
  BUSY/LOCKED/ACL 降级只读并透传原因；非 admin 提示不变。
- Web `_require_device_lease` / `post_adb_exec` / 抓屏：admin 先 ensure 再走原门禁
  （`allow_admin_bypass=False` 语义不变）；MCP 路径不改。

## [0.54.25] - 2026-11-29

### 修复：COMRes 探测失败连续解绑 + 历史指纹回退绑定
- 来源 COMRes 串口绑定缺陷（COM21 未自动绑定 + COM4 探测失败仍显示绑定）。
- `wl_port_binding` 新增 `probe_fail_streak`（INTEGER NOT NULL DEFAULT 0，迁移幂等）；
  `open_failed`/`no_response` 连续累计，`probed` 归零，其余状态不动计数；
  真实租用不累计、永不自动解绑。
- 连续失败达 `comres_probe_fail_unbind_streak`（默认 3）且非真实租用 → 自动解绑
  （清 bound_device_id / allocated_*，审计 `comres_probe_fail_unbind`，本轮不再重绑）；
  设备无 ip、无 adb_port 且唯一串口绑定时保留（审计 `comres_probe_fail_keep`）。
- 历史指纹回退：本次无 sn/mac 且匹配 miss 时，用 `fingerprint_json` 历史
  identity.mac/sn 重跑匹配（不用历史 ip），basis 为 `fp_history_mac`/`fp_history_sn`；
  命中仍走既有冲突检查，本次有 sn/mac 或当轮已解绑则不回退。

## [0.54.24] - 2026-11-29

### 修复：res_db_upgrade 回退机型 db_project_name，并分离 URL 定位与设备短名
- 来源 feedback `fb_57c19ed83d40`（review t1202）：有 `device_id` 时不再只用
  `source`+相对 `project_path` 拼 Daily URL（如 qm10xd_full → 404），改为回退机型
  `db_project_name`（如 `…/SDKbuild-xos-sdk-DB/10xd_ld/`）。
- 解析优先级：绝对 http(s)/UNC `project_path` 显式覆盖 → 机型 `db_project_name`
  （path 空或相对）→ `normalize_source`；无 `project_url` → `MISSING_PROJECT`。
- URL 定位（find_versions / list_packages / download）用 `project_url`；
  label 与 `device_db_version` 的 `project` 只用叶名（basename）；
  使用 `_resolve_addr` 解析出的 `adb_port`。

## [0.54.23] - 2026-11-28

### 功能：Web 能力卡短租 UX + 布局三列铺满 + shell WS 验租约
- 能力卡三态：他人持有禁点并提示；我持有绿条+释放；无租约点击自动申请 5 分钟。
- `ensureDeviceLease` 统一门禁；倒计时每秒刷新，到期主动 release；admin 不再无条件放行。
- 能力卡断点 `:sm=8` 三列铺满；`min-width:0` / ellipsis；去掉 `.cap-ep` 死 `max-width`。
- 串口 shell WS：binding→device 反查活跃租约，无租约拒绝写。

## [0.54.22] - 2026-11-28

### 修复：设备 list/detail 注入真实租约扁平字段
- `holder_email` / `lease_id` / `lease_expires_at` / `lease_state` / `lease_is_mine`
  在 list 与 detail 同源注入；detail 不再缺租约字段。
- 前缀 `lease_*` 避免与调度行 `email`/`expires_at` 混用；不再用 `owner` 当租约代理。

## [0.54.21] - 2026-11-28

### 功能：Web 人工短租 + 执行路径强制租约门禁
- 新增 `leasing.web_apply`：他人持有返回 `DEVICE_BUSY`（409）且不建 QueueEntry；
  TTL 严格 `min(ttl, lease_max)`（不做 1.5×）；己租幂等；`agent_label` 固定 `WebUI/` 前缀。
- 抽 `_grant_if_free`，agent `apply` 与 web 短租共用发租内核。
- API：`POST /api/leases/apply`、`/{id}/release`、`/{id}/renew`。
- Web 执行路径（ADB exec / 串口 action·read·probe·release）`allow_admin_bypass=False`，
  admin 也必须持租约；force-release / 配置类仍走 admin 豁免。

## [0.54.20] - 2026-11-28

### 修复：0.54.19 引入的 retired 唯一索引冲突导致 comres 心跳 500
- 现象：库中已有 status=retired 设备独占某 mac（或 sn），心跳 `_match_device` 排除
  retired 后走新建，INSERT 撞 `uq_device_mac` / `uq_device_sn` → IntegrityError →
  心跳每 60s 500 → 节点 offline。
- 修复：新增 `_reuse_retired_by_identity`（MAC 归一化 / SN 精确 / IP 仅无 mac+sn
  且全表唯一时才复活）；`_apply_auto_match` 在新建前复用 resurrect→pending；
  `_create_device_from_port` 与 `wirelog.create_device_from_binding` INSERT 前防撞。
  无 mac/sn 仅 IP 不复活（IP 回退已收紧）。

## [0.54.19] - 2026-11-28

### 修复：COMRes 指纹 MAC 归一化匹配 + 串口添加设备三项问题
- COMRes 指纹匹配：MAC 归一化（冒号/无冒号视为同一身份，12 位 hex 键），排除 retired 设备；
  已绑 retired 的心跳强制重绑，不再抛 MultipleResultsFound（157a4e2 主体，随本版一并发布）。
- 串口添加（添加设备 → UART）三项修复：
  1. 已绑定端口不再被前端静默过滤，保留行并灰显，备注列显示「已绑定 名称/状态」，
     retired 标注「绑定已失效（retired），可解绑后重加」，提供「查看设备」与「解绑」入口。
  2. L3 判据放宽：自动探测的 ok 指纹（identity 含 mac/sn/ip 任一）也可建机，
     前后端同步（`serialLevel()` 与 `create_device_from_binding` 门禁），
     不再要求 `verdict == 'manual_probe' && probe.level == 'L3'`。
  3. 残留假指纹防误加：verdict=partial 或 net 段所有网卡 DOWN / MAC 全
     00:00:00:00:00:00 时按 L2 拒绝；自动探测来源的指纹在选择时提示
     「该指纹来自自动探测（非手动探测），请确认当前接的就是这台设备」。

## [0.54.17] - 2026-11-28

### 修复：/opt 只读 release 下 DB 升级报 Permission denied
- 现象：`/opt/quamm-tres/releases/<ver>/var` 写入失败，DB 升级未开始。
- 原因：`db_source` / `cache_prune` 的 `WORK_ROOT` 按 `__file__` 定位到 release 内 `var/`，
  旧部署在仓库根可写，迁到 `/opt/quamm-tres/releases/<ver>`（root 0555）后不可写。
- 修复：`WORK_ROOT` 改为跟随 `RES_DATA_DIR`（生产 `/var/lib/quamm-tres/var`），
  不再往 release 目录写缓存；`flash` 工作/日志目录由 systemd env 指到 `/var/lib`、`/var/log`。

## [0.54.16] - 2026-11-28

### 统一固件升级链路（机型升级方式 + DB 源智能适配 + 特征过滤）
- 机型新增 flash_method（db/image/unsupported）与 feature_filter（AND 特征过滤），删除 jenkins_url。
- DB 路径支持 工程名/相对路径/完整 URL/局域网地址 归一化，填 DB 时自动探测版本目录特征词供勾选。
- DB 升级改走 db_source（下载/解压/xosadb2update），吸收 dbxostest 的 debug 包/最大包选择，不再调外部脚本。
- 镜像升级（image）默认经编译机 xosadb2update + -e data；unsupported 返回 FLASH_UNSUPPORTED。
- MCP res_product_types / res_flash / res_firmware_versions 暴露 flash_method / feature_filter / features。

## [0.54.15] - 2026-11-28

### 新增：节点侧问题反馈入口（供 deskserialhub 等 COMRes 节点使用）
- `POST /api/comres/feedback`，Bearer node_token 鉴权，body `{category, content, agent_label?}`；
  写入 Agent 反馈列表（管理员在「设置 → Agent 意见」评审），`agent_label` 缺省为 `comres-node:{node_id}`。
- `feedback.submit_feedback()` 增加 `agent_label` 覆盖参数，MCP `res_feedback` 行为不变。

## [0.54.14] - 2026-11-28

### 优化：资源调度「设备」列显示 device_id 并可点击进入设备卡片
- 占用表格的「设备」列改为两行：第一行设备名称/类型，第二行 device_id（等宽字体链样式）。
- 点击 device_id 直接进入设备中心详情页（`enterDevicePage`，带 `#/device/{id}` 深链）。
- 后端 `/api/leases` 本就返回 `device_id`，无需改接口。

### 调整：重启测试默认值改为 间隔 30 秒 / 次数 20
- 前端 PowerRes 重启弹窗与后端 `powerreboot.start()` 未显式传参时统一取 `interval_s=30`、`repeat=20`，与 deskserialhub 0.4.25 对齐。
## [0.54.13] - 2026-11-28

### 修复：admin 无法申请设备
- 租约入口的并发配额门禁改为对 admin 豁免：admin principal 在种子数据里 `quota=0`，此前申请直接 `QUOTA_EXCEEDED 0/0`，导致管理员无法借设备做验证。
- 普通用户配额行为不变（仍按 principal.quota 限制），新增回归用例 `test_admin_can_lease_with_zero_quota`。
## [0.54.12] - 2026-11-28

### 新增：PowerRes 通道级重启测试
- 新增 `POST /api/powerres/reboot-test`（admin）与 `/reboot-test/stop`、`/reboot-test/status`，按「重启 / 间隔秒 / 循环次数」对指定 PowerRes 节点通道做循环断电上电。
- 参数边界：间隔 1–3600 秒，次数 1–1000，预计总时长 >3600 秒直接拒绝，次数 >100 需 `confirm=true`，全局单实例互斥（冲突返回 FLOW_BUSY）。
- Web 端 PowerRes 每行增加「重启测试」入口，弹窗内显示预计耗时、实时进度与最近一次结果，2 秒轮询，可随时停止。
- 重启测试运行中 `elapsed_s` 每轮实时刷新。

## [0.54.9] - 2026-11-27

### 变更：普通用户可添加设备
- 放开 `POST /api/devices/probe`、`/api/devices/register`、`/api/devices/discover` 至已登录用户（`require_login`），普通用户可自助登记设备。
- 设备类型（机型）增删改仍仅限管理员；截图、批量探测、删除设备等其它 admin 接口保持不变。
- Web 端设备中心／空态／品类详情页去掉「需管理员」占位按钮，所有已登录用户可见可点。

## [0.54.8] - 2026-11-27

### 修复：新建设备默认名改用设备类型可读展示名（#8436）
- 现象：esl2_skw 类型下新建设备，名称默认为 `esl2_skw-技术部` 这类技术代号，
  而不是同类型设备在用的可读名（如 彩屏价签_V2）。
- 根因：注册链路 `display_name = note or f"{model}-{position}"`，从未使用机型字典
  的展示名；Web 表单也把「备注」当名称提交。
- 修复：新增 `app/domain/device_naming.py` 集中解析，优先级
  显式名称 > 旧 note > 机型展示名（非空且不等于 type_code）> 兜底 `type-position`；
  `device_register`、MCP `res_device_register`、串口建机 `create_device_from_binding`
  统一走该解析；已有设备仅显式传名时才覆盖，空值/旧 note 不动自定义名。
- 返回值增加 `display_name` 与 `display_name_source`（explicit/legacy_note/
  product_display/fallback/kept）便于追溯。
- 前端：新增设备表单「备注」改为「名称（可选）」，留空提示将使用的默认名；
  设备类型新增/编辑对话框加名称防呆提示；POST/PUT /product-types 响应新增
  `name_warning`（display_name 为空或等于 type_code 时提示，不拒绝请求）。
- 新增 `scripts/fix_device_display_names.py` 存量数据修正（默认 dry-run，
  `--apply` 前自动导出 JSON 备份）。
- 测试：新增 tests/test_device_naming.py（15 例）；数据修正需在 201 库另行执行。

## [0.54.7] - 2026-11-27

### 修复：res_db_upgrade 因 deleted_count 缺失在升级前置阶段失败
- 现象：`var/db_source` 不存在时调用 `res_db_upgrade`，服务端抛 `KeyError('deleted_count')`，
  板端未收到升级。
- 根因：`cache_prune.prune_db_source()` 在根目录不存在时早退，返回体缺少 `deleted_count`；
  `db_source.prune_work_root()` 直接按下标读取该字段。
- 修复：早退返回补 `deleted_count=0`，统一 `prune_db_source()` 所有返回路径的契约；
  `prune_work_root()` 改用防御性 `.get()` 读取。
- `res_db_upgrade` 的升级前缓存清理改为 best-effort：清理异常只告警降级，继续执行
  版本发现/下载/升级，不再阻塞真正的 DB 升级。
- 测试：新增缓存清理返回契约与升级降级用例，覆盖目录不存在、空目录与清理异常场景。

## [0.54.5] - 2026-11-26

### 合并：0.54.4 功能合入 0.54.3 热修基线
- 以 `fix/comres-heartbeat` @ `5defef0`（0.54.3）为基线，仅合入 quamm-res
  `feat/capabilities` 工作树相对 `62cce60` 的功能增量；保留 0.54.1–0.54.3
  已上线热修（COMRes 心跳、刷机 isolation/sources/watchdog、retired unbind），
  不回退 `flash.py` / `comres.py`。

### 新增：凭据 role 升降级
- `POST /api/credentials/{id}/role`（仅 admin）：user ↔ admin 即时生效；
  禁止自降级当前登录凭据（`SELF_DEMOTE_FORBIDDEN`）；写审计 `set_credential_role`。

### 新增：浏览器内 ADB 命令执行
- `POST /api/devices/{id}/adb/exec`：admin 或租约持有者可执行 adb shell；
  危险命令需 confirm；输出截断；写审计。

### 新增：PowerRes 资源域与通道动作
- PowerRes inventory / binding / overview；`POST /api/powerres/action` 通道开/关/重启/查询；
  `restart_hold_ms` 跟随端侧；`enabled=false` 拒绝电源动作；幂等建表/补列。

### 变更：设备页信息架构整合
- 能力区 ADB / 串口 / 电源三卡一排；电源配置默认折叠（admin）；
  串口卡内控制台入口；能力模型修正（power/mode 不再伪装串口）。

## [0.54.3] - 2026-11-25

### 修复：无配置节点默认 60s 心跳
- 全局 `comres_heartbeat_interval_s` 默认由 3600 改为 60；新建/未带
  `heartbeat_interval_s` 的节点 register/heartbeat 返回并持久化 60。
- `comres_apply` 审批响应中的 `heartbeat_interval_s` 同步为 60。
- 仍保留 0.54.2 优先级与范围校验；显式上报 3600 合法且照常生效。

## [0.54.2] - 2026-11-25

### 修复：COMRes 心跳间隔以节点上报为准
- `register` / `heartbeat` 按节点上报的 `heartbeat_interval_s`（或
  `config.heartbeat_interval_s`）生效并持久化到 `config_json`，响应返回生效值；
  不再固定回写 3600；非法值返回 `COMRES_BAD_HEARTBEAT_INTERVAL`。
- stale 判定改为逐节点 `max(3*interval, comres_stale_floor_s)`（floor 默认 180）；
  `expire_allocations` 释放 auto 占用同步按节点超时；prune 默认周期 60s。
- `list_nodes` / `get_node` 按心跳年龄只读返回 `stale`，并附带
  `heartbeat_age_s` / `heartbeat_interval_s` / `heartbeat_timeout_s`；
  `probe_reach` 跳过心跳已超时节点。页面「最近心跳」展示年龄与超时标记。

## [0.54.1] - 2026-11-25

### 修复：Agent watchdog 覆盖 RUNNING 失联
- `_agent_watchdog` 改为周期性检查（约 45s 一轮）：仅 `executor=agent`；
  终态立即退出；对 `WAITING_AGENT`/`RUNNING` 取 `reported_at`/`started_at`/
  `created_at` 最新为 last_activity，超时标 FAILED（`Agent 超过 N 秒未上报`）。
- 避免 Agent 上报 RUNNING 后失联导致 job 永久占用租约；查询异常只记日志。
- 测试：stale RUNNING → FAILED；SUCCEEDED 后 watchdog 不改状态。

## [0.54.0] - 2026-11-25

### 新增：刷机镜像来源 local / build_server
- `res_flash` 新增可选参数：`source`（`db`|`local`|`build_server`）、`build_server_id`、
  `image_mode`（`script`|`partition`）、`script_ini` / `partition` / `file_path`、
  `image_name` / `image_sha256`；默认 `source=db` 保持原行为。
- `source=local`：创建 `WAITING_AGENT` 任务（`executor=agent`），返回 `command_argv` /
  `command` / `report_hint`，由 Agent 本机执行 `xosadb2update`；TRES 不校验本地路径。
- 新增 `res_flash_report`：Agent 上报 `RUNNING`/`SUCCEEDED`/`FAILED`；终态重复幂等，
  冲突返回 `JOB_ALREADY_FINISHED`；非租约持有人 `FORBIDDEN`。
- `source=build_server`：经已登记 `BuildServer` SSH 在编译机执行，镜像不经 201；
  预检 `xosadb2update`（缺则 `RUNNER_TOOL_MISSING`）、绝对路径且 realpath 落在
  `~/work_root`（否则 `IMAGE_PATH_OUTSIDE_WORK_ROOT` / `IMAGE_NOT_FOUND`）。
- `FlashJob` 增列：`executor` / `image_meta` / `runner_id` / `progress` / `reported_at`
  （幂等 ALTER）；`_ACTIVE_JOB_STATES` 含 `WAITING_AGENT`。
- 配置 `flash_agent_timeout_seconds`（默认 1800）：local 超时未上报则标 FAILED。
- `res_flash_status` 补充 `mode` / `executor` / `runner_id` / `image` / `progress` /
  `reported_at`。返回值与日志不包含 SSH secret。

## [0.53.2] - 2026-11-25

### 修复：刷机 per-job 工作目录隔离
- 每个 flash job 使用 `var/flash/jobs/<job_id>/` 作为 dbxostest cwd，隔离
  `downloads/`、`tmp/`、`test_report/`，避免同机型不同 lease 并发时互删包。
- job 结束（成功/失败/异常）在 finally 删除该工作目录；`var/flash/logs/<job_id>.log`
  保留。清理失败只记 warning，不改任务终态。
- 移除刷机流程中的全局 downloads 快照 + `prune_flash_job_delta`；
  `flash_cache_prune_after_job` 不再参与刷机清理。
- 定时清理增加：过期 `jobs/` 目录（默认 6h）、`/tmp/dbxos_*` 残留目录（默认 6h）。

## [0.53.1] - 2026-11-25


### 修复：退设备自动释放串口绑定
- `_retire_device` / `device_unregister` 在设备进入 retired 时立即释放其持有的全部
  `WireLogPortBinding`（清空 `bound_device_id` 与 `allocated_*`），串口回到资源池，
  避免长期显示「已绑定未分配」。
- 释放明细写入 `unregister` 审计 `released_bindings`（保留原 binding_id / node_id /
  slot / com_name / endpoint / previous_device_id）；若同时释放位置则与
  `released_position` 合并到同一 detail。
- 新增一次性清理函数 `release_bindings_of_retired_devices`（运维脚本显式调用，
  不自动启动）：扫描已 retired 仍占绑定的设备，写审计
  `retired_bindings_released`；幂等。
- 前端串口资源页 / 节点端口表：`bound_device.status === 'retired'` 时不再跳转设备页，
  显示「已退役」标签（防历史/竞态残留）。
- 测试：新增 `tests/test_retired_unbind.py`。

## [0.53.0] - 2026-11-25

### 新增：设备统一能力描述符 Phase 1
- `res_device_info` 新增 `capabilities`：按设备动态生成 `revision`、能力条目
  `items` 和能力摘要 `summary`；能力从当前绑定、端口、动作模型、节点健康度实时派生。
- `res_list_devices` 新增轻量 `capabilities_summary`，只给 adb / serial / power / mode
  状态与计数，不返回 `steps`，避免列表逐设备展开。
- `res_serial_caps` 新增 `capability_revision`、`serial_capabilities`、
  `observed_channels`，并在 `ports[]` 上补充 `capability_id`、`source`、`binding`、
  `constraints`；旧字段保持不变。
- 支持同一 endpoint / com_key 绑定到多台设备时标记 `SHARED_ENDPOINT`，并给出
  `shared_peers`，避免 Agent 误判独占可用。
- 能力开关 `capabilities_v1` 默认开启；显式写 Setting 为 false 可关闭增强字段。
- 本阶段只做 discovery，不新增通用执行入口；执行仍走现有专用工具与权限/租约约束。
- 测试：新增 `tests/test_capabilities.py`，并在 MCP HTTP、serial、comres 绑定语义测试中
  覆盖新字段与 revision 变化。

## [0.52.1] - 2026-11-25

### 修复：real probe 二进制 stdout 解码崩溃
- `prober_real._run()` 改为以 bytes 接收子进程输出，再按 UTF-8 `errors="replace"`
  解码；`/proc/device-tree/compatible` 等二进制内容不再触发 `UnicodeDecodeError`。
- 根因：部分 Quamm 设备该文件为全 `0xff` 字节，旧实现 `text=True` 按 UTF-8 硬解
  导致整次 probe 异常退出；ADB 已连通且 shell 可用，却无法返回 L3、被误判为 L0。
- 修复放在 `_run()` 公共出口，避免其他二进制文件读取再次同类崩溃。
- 测试：新增 `tests/test_prober_real_binary.py`（`_run` 二进制不抛、device-tree
  二进制仍 L3、subprocess 端到端）。

## [0.52.0] - 2026-11-25

### 修复：禁止新增 mock 设备与静默回退
- `Device.source` 默认由 `mock` 改为 `real`；新增设备只允许 `real` / `serial`。
- `probe_backend` 默认改为 `real`；新增 `allow_mock_probe=False`，mock 仅开发/测试显式放行。
- `device_probe` / `device_register` 统一校验 source；生产传 `mock` 返回
  `MOCK_PROBE_DISABLED`，不再静默落库。
- `build_prober` 对未知后端抛 `ValueError`，不再回退 mock。
- 注册审计新增 `source` / `simulated`；设备公开视图新增 `source` / `simulated`。
- 既有 `source=mock` 设备保留并标记 `simulated=true`，仍可按原逻辑巡检。
- Web 设置页移除 mock 探测后端选项，明确生产只允许 real。
- 测试：新增 `tests/test_probe_source_guard.py` 9 项；目标组合 18 项通过。

## [0.50.0] - 2026-11-24

### 新增：管理员可删除无效 Agent 意见
- `DELETE /api/feedback/{feedback_id}`，仅 `require_admin` 可调用；删除成功返回
  `deleted=true` 与反馈基础信息，不存在返回 `NOT_FOUND`。
- 删除写入审计 `feedback_delete`，记录反馈 ID、类别、Agent、删除前状态；不保存正文。
- Agent 意见页新增「删除」按钮，二次确认后调用；适用于过期、重复、无效反馈。
- 测试：新增 `tests/test_feedback_delete.py` 2 项（删除成功、删除不存在返回 NOT_FOUND）。

## [0.28.2] - 2026-11-09

### 变更：入池口径改为「ADB 连得上、shell 能执行即 L3」
- 旧口径 `L3 = product_name 且 固定 MAC`，导致 esl2 一类设备永久 L0：这类设备只有
  wlan0、没有 eth0，地址是 `fe:` 开头的 local-admin 位，被 `_is_fixed` 一刀切排除，
  即使 `adb shell` 完全可用也进不了可用池。
- 新口径：connect 成功后先跑一条活性探针 `echo __TRES_SHELL_OK__`（首次失败放宽超时重试
  一次），探针回显即判 L3。`product_name` / MAC / 固件版本 / 芯片能力降级为「有则采集」
  的元数据，不再作为入池门槛。
- 仍判 L0 的三种情况：connect 失败、`adb: device offline`（握手不成）、shell 起不来
  （`adbd: exec '/bin/sh' failed`，如 rootfs 损坏）。
- `_is_fixed` 不再排除 `fe:` 前缀：实测 esl2 的 `fe:47:b5:cd:b5:0d`、`fe:0f:e2:1e:1c:5f`
  跨多次 connect/disconnect 读取完全一致，属烧录固定地址；仅排除全零地址。
  `extra` 新增 `shell_ok` / `mac_source`（eth0/wlan0）/ `mac_is_local_admin` 便于排错。
- 测试：新增 `tests/test_prober_l3.py` 7 项（shell 活无元数据仍 L3、shell 死 L0、connect
  失败 L0、`fe:` MAC 采信、全零 MAC 排除、eth0 优先），全部通过。

> 口径确认：临时 IP / MAC 不做处理，也不因同 IP 登记做去重或注销——设备只要能连上就入池。

## [0.28.1] - 2026-11-09

### 修正：手动探测结果立即生效（探不到即降级为不可用）
- 问题：对一台 `available` 设备手动点「探测」，返回 L0 后状态仍停在 `available`，
  人工确认的失败结论没有落地（旧逻辑把 available 的单次失败一律交给巡检阈值）。
- `catalog._apply_probe_result` 改为返回 `(promoted, demoted)`，新增 `manual` 语义：
  人工探测（单台/批量均算人工）探不到且原状态为 `available`、**无活跃租约**时，
  立即把设备置为 `offline`，不再等 `patrol_fail_threshold`。
- 有活跃租约（`GRANTED`/`EXPIRING`/`RESERVED`）的设备不动状态，只更新健康度与失败
  计数，接口返回 `note` 说明「探测失败只更新健康度，状态保持 X」，避免破坏租约状态机。
- 单台接口返回新增 `demoted` / `note`，批量返回新增 `demoted`（含降级台数），审计 detail
  同步记录 `demoted` / `held_by_lease`。前端提示改为「探测失败：L0，已置为不可用（offline）」。
- 后台巡检逻辑不变（仍按失败阈值判 offline），防止短暂抖动把整池翻掉。
- 附带修状态标签可见性：表格重建时 `el-tag` 可能卡在 transition 起始态（opacity 0 /
  scaleX 0）导致状态列显示空白，加兜底样式强制可见，避免状态不可判读。
- 测试：`tests/test_pending_probe.py` 新增 2 项（available + L0 → offline、available + L3
  不降级），全套 6 项通过。

## [0.28.0] - 2026-11-09

### 新增：pending 设备自动恢复探测与手动探测（单体 / 批量）
- pending 专项巡检：worker 新增 `_pending_patrol_job`，每分钟滴答一次、按运行时键
  `pending_patrol_interval_minutes`（默认 10 分钟）判断是否执行，只挑 `status=pending`
  的设备调 `run_patrol_round(device_ids=...)`；改间隔不需要重启 worker，也不再依赖
  重排已注册的 apscheduler job。
- 申请时补探：`leasing.apply` 在「无可用设备且无候选」时，先按目标机型（或指定
  `device_id`）对 pending 且未锁定的设备补探一次（最多 8 台），探到 L3 即转正并直接
  分配；仍失败则按原逻辑排队返回 `QUEUED`，不会让申请直接失败。
- 修复 `_try_recover_for_apply` 的探测调用参数：原实现把 `session` 当成 `host` 传给
  `probe_device`，导致 pending 设备「重探 + 端口敲门」路径一直失效；现按
  `probe_device(ip, port, timeout, source)` 正确调用，`knock_recover` 的端口也补默认 5555。
- 手动探测接口：新增 `POST /api/devices/{device_id}/probe`（单台）与
  `POST /api/devices/probe-batch`（批量，默认待检+离线，单次最多 20 台，3 路并发）。
  探测结果写回 `health_level` / `last_probe_at` / `firmware_version`；只有「原本
  pending/offline 且未锁定」的设备在探到 L3 时转 `available`，occupied/锁定设备只更新
  健康度，available 不因单次失败降级（降级仍交给巡检阈值）。
- 设备页：每行新增「探测」按钮，状态区新增「探测待检(N)」「探测离线(N)」批量按钮
  （只探当前品类/筛选范围内的设备，admin 可见），操作列 4→5 个按钮（宽 285），
  表格 `min-width` 1270，窄视口横向滚动后全部列与按钮完整可见。
- 探测后端可在线切换：运行时键新增 `probe_backend`（real/mock）与
  `pending_patrol_interval_minutes`（1–1440）；设置页「探测后端」由只读文本改为下拉
  （附「真实设备用 mock 会一直判 L0」提示），新增「待检设备探测间隔（分钟）」输入框。
  切换 `probe_backend` 立即重建全局 prober；服务启动与 worker 启动均从 settings KV
  读取，重启后不会退回 pydantic 默认 `mock`。
- 数据修正：`dev_6a2777187f` 的 `source` 由 `mock` 纠正为 `real`，运行时
  `probe_backend` 写为 `real`（默认 `mock` 会把真机探测结果永久压在 L0）。
- 测试：新增 `tests/test_pending_probe.py` 4 项（运行时键校验、申请补探成功即分配、
  补探失败回落排队、补探跳过锁定与其它机型），全量 `pytest` 维持既有基线
  17 failed / 103 passed（新增 4 项全通过）。

## [0.27.0] - 2026-11-09

### 新增：编译服务器 token 隔离与去重提示、设备锁定、占用者邮箱
- 编译服务器 token 隔离：`list_build_servers` 由"管理员不过滤"改为「默认严格按
  `principal_id` 隔离」，管理员也不再互看；排障需显式 `include_all=true`
  （REST `GET /build-servers?all=true`、MCP `res_build_servers(..., include_all=true)`）。
  修复 admin 或本人 token 注册的 SSH 编译服务器对其它管理员 token 可见的问题。
- 重复登记提示：`create_build_server` 插入后若同 `host+port+username` 已属其它账号，
  返回 `duplicate_host_owners` 与 `dedup_hint`（不硬拦，不同账号共用一台编译机是合法场景）；
  Web 端保存时弹二次确认，可选「保留」或「去删除」。
- 设备锁定：`Device` 新增 `locked` / `locked_by` / `locked_reason` 三列（幂等迁移）。
  `PUT /api/devices/{id}` 与 MCP `res_device_update` 支持 `locked`/`locked_reason`，
  管理员或该设备注册者可操作；锁定/解锁写审计 `device_lock`/`device_unlock`。
  锁定设备不进可用池（`list_devices` 的 `claimable=false`、MCP 可申请列表排除、
  `_find_available` 过滤），显式申请返回 `DEVICE_LOCKED` 并提示联系注册人或管理员；
  已在用租约不受影响。
- 占用者邮箱：Web 设备视图新增 `holder_email`（活跃租约占用人邮箱，`list_devices` 一次
  批量查询租约 join Principal，避免 N+1）；设备表移除「工程」列，新增「占用者」列，
  状态列对锁定设备加「锁定」标签（hover 显示原因与操作人）。
- 设备概况与品类明细：5 个统计卡（设备总数/可用/占用/离线/待检）改为可点击，分别进入
  「全部设备」明细或预选对应状态；品类卡整卡可点并加手型与 hover 高亮。明细新增分页
  （默认 25 条/页，可选 25/50/100，显示「共 N 台，第 x-y 台」）、状态 tab 计数、搜索命中数、
  表格固定高度与固定表头、切换品类/状态/搜索自动回第 1 页，适配单品类 100 台以上场景。

## [0.26.0] - 2026-11-09

### 新增：设备级访问控制、设备编辑与 pending 申请自动恢复
- 访问控制：`Device` 新增 `share_scope`（shared/private/restricted）、`allowed_emails`、
  `allowed_agent_labels` 三列（JSON 名单，幂等迁移）。新建 `app/domain/device_acl.py`
  统一裁决：管理员/注册者放行；公共任何人可申请；个人独享仅注册者；指定名单按邮箱或
  Agent 名精确匹配（邮箱小写归一、标签 trim）。
- 个人独享：个人注册设备可设为 private，不参与系统分配；个人 token 可把设备改为只分配
  给自己和指定用户/Agent。管理员可对任意设备配置 restricted 名单。
- 设备编辑：新增 `PUT /api/devices/{id}` 与 MCP `res_device_update`。管理员可编辑全部字段；
  注册者可编辑自己注册设备的名称/责任人/位置/共享，身份字段（机型/IP/端口/MAC）仅管理员。
  收紧共享时自动取消不再合规的排队并写审计。
- pending 申请恢复：申请指定设备若未就绪，先重新探测，未达 L3 再尝试端口敲门（显式申请
  不受 10 分钟冷却限制），adb 起来后重新探测，达 L3 即分配；仍失败返回 `DEVICE_NOT_READY`
  并带 retry/suggestion，而非直接拒绝。
- 前端：设备表新增「共享」列与按权限渲染的操作列（编辑/截图/记录/移除），新增设备编辑
  对话框，添加设备流程支持共享方式与名单选择（可从通讯录选邮箱或自由输入）。
- 验证：新增 9 项 ACL 单测，全量 17 failed/91 passed（17 为旧基线，无回归）；MCP 工具
  33→34；REST 端到端验证共享切换、名单去重与非法邮箱 400 均通过。

## [0.25.0] - 2026-11-09

### 新增：pending 设备端口敲门自动恢复（集成进巡检）
- 背景：部分设备能 ping 通但 5555 无 adb 监听，原流程只能转现场处理。
- 落地：新建 `app/domain/device_recovery.py`，用标准库复现 adbscan 的端口敲门算法，
  行为等价 `adbscan -k -e <eventcode> <ip>`（默认事件码 2223：序列 2223→2232→2322→3222），
  命中设备端守护进程即拉起 adbd，再等待 5555 开放。
- 巡检接入：`run_patrol_round` 对 real 且 ping 通的 pending 设备自动敲门，写审计
  `pending_knock_recover`；adb 起来后重新探测，达 L3 即自动转 available（auto_promote）。
- 防护：每台设备 10 分钟敲门冷却（内存态），避免每轮重复敲门；设备 30s 未起则记录失败。
- 配置：新增 3 个运行时键 `pending_auto_recover_enabled`（bool，默认开）、
  `pending_knock_eventcode`（3–6 位数字，默认 2223）、`pending_knock_timeout`（5–120s，默认 30），
  系统设置页可在线修改；runtime_config 新增字符串类型支持。
- 验证：新增 12 项单测（序列算法/已在监听/恢复成功/超时/冷却/非法事件码），全量
  17 failed/82 passed（17 为旧基线，无新增回归）；实跑巡检确认敲门、审计与自动转正均生效。

### 修复：设备概况刷新后首次加载空白，需切换页面才显示
- 根因：`boot()` 恢复登录态后只加载了看板/版本/健康/机型/编译服务器，**遗漏了
  `loadDevices()`**；带会话直接刷新页面时 `devices` 为空，概况统计与品类卡全显 0，
  直到切换到其他页面再切回设备（触发 `switchPage('devices')`）才加载。
- 修复：在 `boot()` 登录态分支补上 `loadDevices()`，刷新后首次渲染即拉取设备、正常显示。

### 新增：编译服务器第三种认证方式「免密（本机已配置）」
- 背景：若运行 TRES 服务的主机已对编译机配置好免密 SSH（~/.ssh 默认密钥/agent/config），
  无需再生成或粘贴密钥。
- 决策与落地：在 password/key 之外新增 `auth_mode=agent`：
  - 不存储任何凭据（secret_encrypted/public_key 均为空），前端选中后隐藏密钥输入框并给出说明；
  - `remote_ssh.run_remote` 对 agent 模式直接调用系统 `ssh`（不带 -i、不带 sshpass，
    BatchMode 不交互），复用本机已有免密；
  - 编辑切换到该模式时清空已存密钥；列表认证标签显示「免密」。
- 实测：以 172.16.1.202（yangxiongwei）创建 agent 模式服务器，无密钥、探测状态
  available（tcp/认证/工作目录/git/工具链全部通过），首次覆盖真实编译服务器成功路径。

### 优化：新增/编辑机型对话框加宽改两列，字段完整可见
- 背景：机型表单 16 个字段单列纵向堆叠，对话框超出屏幕、底部字段看不全。
- 改造：
  - 对话框加宽（新增 860px、编辑 820px），表单改两列 CSS Grid，长文本字段（SDK/编译/
    备注）跨两列整行，整体高度约减半；
  - label 宽度 120→96、表单项间距收紧，对话框整体高度落在窗口内、无内部纵向滚动；
  - 新增、编辑两个对话框统一布局口径。

### 优化：品类详情设备表紧凑化，去除横向滚动
- 背景：设备表 10 列固定宽度合计约 1370px，窗口稍窄即需手动左右滑动，信息看不全。
- 改造：
  - 文本列由固定 `width` 改为弹性 `min-width`（合计自然宽约 855px），表格按容器宽度
    自适应分配，常规宽屏不再出现横向滚动；
  - 所有文本列统一 `show-overflow-tooltip`，内容超长时单元格内省略号截断，鼠标悬停
    弹出原生 tooltip 显示完整内容；
  - 缩小字号（12px）、收紧单元格内边距，表头同步紧凑；缩短列名（工程配置→工程、
    ADB 地址→ADB），ADB 用等宽字体；
  - 操作列三个按钮改为 `link` 文字按钮（截图/记录/移除），列宽由 250 压到 140。

### 修复：截图预览大图超出弹窗
- 现象：截图弹窗内 `el-image` 只设了 `max-height:55vh` 而无确定高度，内部 img 按自然尺寸
  渲染（竖屏图被宽度放大后高度溢出），超出弹窗、遮挡关闭按钮。
- 修复：给预览容器定高 `height:52vh`、宽 100%，内部 `.el-image__inner` 以
  `object-fit:contain` 等比缩放，图片始终完整落在弹窗内、居中不裁切；点击仍可全屏查看，
  下载原图不受影响。

### 新增：Web 端设备移除（注销）入口
- 此前只有 MCP 提供 `res_device_unregister`，Web 无对应入口。新增管理员路由
  `DELETE /devices/{device_id}`，复用领域 `catalog.device_unregister`（软注销：状态置 retired、
  取消该设备排队、通知等待者并写审计；有活动租约时标 pending_removal，租约结束后自动摘除）。
- 设备表操作列新增「移除」按钮，二次确认后调用并刷新；`list_devices` 默认隐藏 retired 设备
  （显式传 status 仍可查询），看板统计本就不计 retired。
- 权限沿用领域规则：注册人或管理员；错误码映射 NOT_FOUND→404、FORBIDDEN→403、
  HAS_ACTIVE_LEASE→409。

### 优化：登录 token 输入框密码化并支持浏览器保存
- 登录页 token 输入框改为 `type="password"`（带 show-password 可切换明文），并包一层原生
  `<form>`、加 `autocomplete="current-password"`，便于密码管理器识别与回填。
- 因 SPA 异步 fetch 登录不会自动触发浏览器保存提示，登录成功后调用 Credential Management API
  `navigator.credentials.store(new PasswordCredential(...))` 显式请求保存（以登录返回的邮箱为
  账号、token 为密码）；非安全上下文或不支持的浏览器静默跳过，不影响登录。

### 新增：编译服务器（SSH 凭据加密保管 + 自动探测 + SDK 编译升级）
- 新增独立「编译服务器」注册表 `build_server` 表（`BuildServer` 模型）：名称/主机/端口/用户名/
  认证方式(password|key)/加密密钥/公钥/工作根目录/探测状态/探测详情/最近探测时间；机型
  `ProductType` 新增可空 `build_server_id` 引用（inspect 判列后幂等 ALTER，老库不丢数据）。
- 凭据静态加密：新模块 `app/secret_crypto.py` 用 Fernet 加密密码或私钥；主密钥取环境变量
  `QUAMM_MASTER_KEY`，否则首启在 `app/var/master.key` 自动生成（权限 600），主密钥不进数据库；
  接口只回显掩码（末 4 位），绝不返回明文/密文。
- 密钥认证优先：key 模式留空私钥时自动生成 ed25519 密钥对（公钥可在界面查看，放编译机
  authorized_keys）；密码模式用 sshpass，服务端经系统 ssh 集中执行，密钥不下发 agent。
- 新模块 `app/remote_ssh.py`：TCP 可达性 + ssh/sshpass/密钥远程执行（临时私钥 600、用完即删、
  StrictHostKeyChecking=accept-new、超时返回 rc=124）。
- 添加时自动探测（`probe_build_server`）：逐步 tcp→auth→workdir(mkdir -p)→git→工具链，
  落 probe_detail 与 status，全通过才具备 SDK 编译升级能力。
- SDK 编译编排 `app/sdk_build.py`：工作目录 `~/<work_root>/<机型>-<IP尾号>`，依次执行机型的
  sdk_repo_cmd（拉代码）与 build_cmd（编译），返回各步 rc 与日志。
- 接口：REST 新增 /api/build-servers CRUD + /probe、/api/product-types/{code}/build-server、
  /api/sdk-build（均管理员 cookie）；MCP 新增 `res_build_servers`（管理员，list/create/update/
  delete/probe/bind）与 `res_sdk_build_upgrade`（有效凭据可触发，服务端集中执行）。MCP 工具 31→33。
- 前端：设置新增「编译服务器」tab（系统介绍仍为最后一个 tab），机型编辑/新增对话框可选择绑定
  编译服务器并查看状态，编译服务器对话框支持密码/密钥两种方式与探测结果展示。

### 调整：编译服务器改为账号级私有（取消统一编译服务器）
- 归属口径变更：编译服务器不再全局共享、也不再由机型绑定，改为跟随 token 背后的账号（principal，
  以邮箱唯一标识）。`BuildServer` 新增 `principal_id`（外键→principal，唯一），`name` 去掉全局唯一；
  每个账号配置自己的一台、账号自助配置，登录后只显示自己的配置；token 换发或同账号多 token 共享配置。
- 迁移：试用环境 `build_server` 为空表时按新模型 DROP 重建（含 principal_id 唯一、name 非唯一）；
  有数据时幂等 ALTER 加列并建唯一索引。`ProductType.build_server_id` 字段保留但不再使用。
- 领域层 `app/domain/build_servers.py` 重写：按 principal_id 查重（一账号一台，重复抛
  BUILD_SERVER_ALREADY_EXISTS），新增归属裁决（非属主且非管理员返回 FORBIDDEN），list/update/delete/
  probe 均按账号隔离；`app/sdk_build.py` 改为按当前账号的 principal_id 解析自己的编译服务器，
  未配置返回 NO_BUILD_SERVER。
- 接口：REST 编译服务器路由由管理员改为登录态（require_login），移除机型绑定路由
  /product-types/{code}/build-server，FORBIDDEN→403、BUILD_SERVER_ALREADY_EXISTS→409；
  /auth/login 与 /auth/me 返回体增加 principal_id。MCP `res_build_servers` 去掉管理员门禁与 bind
  （任何有效凭据自助操作自己的），`res_sdk_build_upgrade` 按自身 principal_id 解析。
- 前端：「编译服务器」tab 对所有登录用户开放，标题改为「我的编译服务器（账号私有）」，无配置时才显示
  「添加我的编译服务器」按钮，机型编辑/新增对话框移除编译服务器选择器。

### 修复：MCP 注册的真实设备因 source=mock 被误判 offline
- 现象：adb 能连上（如 172.16.60.198），设备页却显示 offline/L0。根因：`Device.source` 列默认
  `mock`，而 MCP 注册路径（`catalog.device_register`）新建设备时未写 source，导致巡检按 mock 后端
  走 HTTP /probe（真机不提供该端点），连续失败达阈值后判 offline；此前的健康修复只改状态不改 source，
  下一轮巡检又被打回。
- 修复：`catalog.device_probe` 在探测结果中记录实际后端 source；`device_register` 新建/更新设备时
  持久化该 source（已有设备重新注册也会校正）。MCP `res_device_probe` 新增可选 source/timeout 参数
  （默认沿用全局后端，保持 mock 测试契约；真实设备可显式 source="real"，Web 手工添加与设备发现路径
  已强制 real）。
- 数据修复：对两台 source 误标为 mock 的真机（dev_997b70adae/172.16.60.198、
  dev_080989bb98/172.16.60.249）重新真实探测确证 L3 后，更正 source=real、状态 available、
  清零连续失败并写审计；全量巡检后稳定保持 available（L3 总数 4→6）。

## [0.24.0] - 2026-11-09

### 新增
- 设置页体验优化：系统设置改为两列紧凑并排布局；「关于 Quamm TRES」并入系统介绍作为第 11 节
（含版本/启动时间/运行时长，经 /api/health 动态填充，离线打开保留占位）；系统介绍新增「在全页面打开」
入口且始终作为设置最后一个 tab
- 添加设备时若自动探测不到机型，给出提示并允许从「已注册（启用）的设备类型」下拉手动选择填充（IP 直连与设备发现两条路径均生效）
- 设备截图的 Web 预览增强与图片生命周期管理（截图可管理、可列历史、有保留策略）：
  - 新增 `ScreenshotRecord` 模型（`screenshot_record` 表）：shot_id(shot_+hex 主键) /
    device_id(可空+索引) / file_name(唯一) / bytes / quality / rotate / float_abi /
    bin / created_by(可空) / captured_at(UTC+索引)。`create_all` 自动建表，
    `migrations._ensure_screenshot_table` 用 inspect 判表做幂等兜底（新表无需 ALTER，
    缺表补建，老库升级不丢数据）
  - `app/screenshot.py` 每次成功截图后写一条记录（显式 commit），并新增领域函数
    `list_screenshots()` / `delete_screenshot()`（删 DB 行同时删文件，文件缺失不报错）
  - 新模块 `app/screenshot_lifecycle.py`：提供 serialize / stats / delete_device_screenshots /
    prune_device / prune_global；所有删除都「删 DB 行 + 删文件 + 写 audit
    （action=screenshot_prune，detail 含删除数量/原因）」
  - 在线可改配置（`config.py` 默认 + `runtime_config.py` 白名单）：
    `screenshot_max_per_device=10`、`screenshot_retention_days=14`、
    `screenshot_total_max=500`（按总条数）、`screenshot_cleanup_on_release=true`
  - 保留策略：每次截图后对该设备只保留最新 N 条（prune_device）；全局 prune 按
    captured_at 删超期、总数超上限时最旧先删（prune_global）；worker 每小时周期
    调用全局 prune（best-effort，独立任务不阻塞）
  - 换用户/释放时清理：`leasing._reclaim()` 物理闸门清理附近 best-effort 删除该
    device_id 全部截图（记录+文件+audit），try/except 包裹只记警告，绝不影响释放
    主流程（用 commit=False 挂外层事务，失败不污染释放事务）
  - REST（admin cookie）：`GET /api/screenshot-records`（按 device_id 列历史）、
    `GET /api/screenshot-records/stats`（总数/占用空间/设备数）、
    `DELETE /api/screenshot-records/{shot_id}`（单删）、
    `POST /api/screenshot-records/prune`（立即执行全局 prune）；
    `POST /api/devices/{device_id}/screenshot` 与 MCP `res_screenshot` 传 created_by
  - 前端 `web/src/App.vue`：截图对话框展示 captured_at(本地时区)/quality/rotate/
    float_abi/bin/bytes，加「下载」(`<a download>` 指向 GET 图片)、「重新截图」(loading)、
    旋转选择(0/90/180/270)；截图 URL 用 `apiUrl()` + `new URL(..., window.location.href)`
    生成绝对地址，兼容公网隧道 / Caddy 子路径；设备表加「截图记录」入口（历史缩略图 +
    点开预览 + 单张删除）；设置加「截图存储」块（总数/占用空间、保留策略表单、立即清理）

### 修复
- `app/runtime_config.py` `set_runtime_value()`：bool 值原来无论 True/False 都存成
  `"true"`，导致 `allow_apply_when_suspect` / `heartbeat_required` /
  `screenshot_cleanup_on_release` 等开关「关不掉」。改为按真实值存 true/false

### 确认（不改变默认行为）
- `app/db_source.py` 只读核对：`XOSADB2UPDATE_PATH=/home/scm/bin/xosadb2update`
  存在且可执行；`upgrade()` 默认 `update_args='-f -a -e data'`（保留 data 区）未变；
  probe/versions 只读函数可调用。未对真实设备执行升级，未改默认

### 验证
- `scripts/verify_screenshot_lifecycle.py` 对 172.16.10.246 实机截图 3 张：记录入库、
  per-device prune 只保留最新 N=2、单删/全局 prune/统计通过（临时 SQLite 库，不污染线上）
- `tests/test_screenshot_lifecycle.py` 13 项单测全通过（prune/清理/释放整合/rotate 透传）
- 全量 `pytest tests/ -q`：17 failed / 70 passed；17 项为仓库既存失败（干净 HEAD
  同名单 17/57），无新增回归；新增 13 项单测全通过
- 前端 `cd web && npm run build` 通过；Python 全模块导入 + py_compile 通过

### 备注
- 设备端 vendor 二进制 `xosscreen -r 90/180/270` 在本机实测 Segmentation fault
  （旋转是二进制自身 bug，非本系统逻辑）；实机验证统一用 rotate=0，前端仍按所选
  rotate 调用 API，rotate 取值的接收/透传由 mocked 单测覆盖

## [0.23.0] - 2026-11-09

### 新增
- 设备截图 + 芯片/浮点能力，经 MCP 释放：
  - `app/vendor/xosdbg`（软浮点 eabi，无 FPU 机型）/ `app/vendor/vxosdbg`
    （硬浮点 eabihf，带 VFP 机型）两个静态 ARM 二进制入库，保持可执行
  - 新 `app/screenshot.py`（标准库 + subprocess）：GNU `timeout` + subprocess 双保险，
    绝不无限挂起；浮点 ABI 三级判定——① 机型配置 float_abi/has_fpu →
    ② adb 读 `/proc/cpuinfo` Features（含 vfp/neon 即硬浮点）→ ③ 运行时兜底
    （分别 push 后执行 `--version`，挑可正常运行的二进制）；带截图时 ABI 不匹配自动换另一个
  - 流程：connect → 选二进制 → push `/data/xosdbg`（不可写/空间不足自动退 `/tmp/xosdbg`）
    → chmod → `xosscreen -s` 生成设备端 jpg → pull 到 `app/var/screenshots/<device>_<UTC>.jpg`
    → 校验 JPEG → 清理设备端临时文件（best-effort）
  - `prober_real.py` 探测额外读 `/proc/cpuinfo`，把 features / cpu_part /
    cpu_implementer / has_fpu 放入 `ProbeResult.extra`
  - `ProductType` 增 chip_model / float_abi(hard/soft/auto,默认 auto) / has_fpu(默认 0)，
    `models.py` + `migrations.py` inspect 判列幂等 ALTER；品类注册/编辑可填写，
    注册时从探测结果自动回填（只补空/auto，不覆盖人工设定，不阻塞注册）
  - MCP 新增 `res_screenshot`（30→31 工具，require_auth，DomainError 转 error）
  - REST 新增管理员 `POST /api/devices/{device_id}/screenshot`（cookie 鉴权）与
    `GET /api/screenshots/{file_name}`（FileResponse，白名单正则 + basename + 目录包含
    三层校验防路径穿越）
  - 前端设备表操作列加「截图」按钮（admin），成功后 el-image 弹窗预览；
    设备类型编辑/新增表单加芯片·浮点字段
  - `db_source.py`：xosadb2update 路径做成可配置常量 `XOSADB2UPDATE_PATH`
    （env 可覆盖），确认默认 `/home/scm/bin/xosadb2update` 存在且默认 `update_args`
    仍为 `-f -a -e data`（保留 data 区，不升级 data 区）

### 验证
- 对 172.16.10.246（qm10xv_full，硬浮点）截图成功：cpuinfo 判 hard → vxosdbg，
  `-s` 抓图 + pull 回主机 JPEG（SOI/EOI 可打开）；`scripts/verify_screenshot.py`
- 前端 `web/` `npm run build` 通过；`pytest tests/ -q` 全量回归通过

## [0.22.0] - 2026-11-09

### 变更
- 设备页重构为两级展示，去除「未分类」分组（无 model_class 的设备不再显示）：
  - 概况页：顶部总览统计（全部/可用/占用/离线/待检），下方按品类卡片展示各品类
    占用、可用、离线、待检数量，点击卡片进入该品类明细
  - 品类详情页：返回概况 + 品类名，状态 tab（全部/占用/可用/离线/待检）过滤，
    保留关键字搜索，表格展示单设备 ID/名称/工程配置/位置/责任人/Agent/健康/状态/ADB
- 纯前端改动，已浏览器实测：概况统计、品类卡片下钻、tab 过滤、返回均正常，无控制台报错

## [0.21.0] - 2026-11-09

### 新增
- 吸纳 dbxostest.py 核心能力，新增 app/db_source.py（标准库实现，无 CLI/邮件/报告外围）：
  - 智能适配提供的 DB 目录：支持源别名 daily/release、完整 http(s) URL、可多级 project_path
  - 探测 DB 目录可用性并判定层级（group 源根 / project 含数字版本 / version 含包）
  - 整数 DB 版本发现：指定版本优先，其次 latest/，再 HTML 解析，二分查找兜底稀疏版本
  - 列出/下载 CURRENT*.tar.gz 包、解压并定位 qmimages/script.ini
  - 读取设备当前 DB 版本（adb shell /.DB_*）
  - 经 xosadb2update 执行 DB 版本升级（默认 -f -a -e data，保留 data）
- MCP 新增 5 个工具（25→30）：res_db_probe、res_db_versions、res_db_device_version、
  res_db_prepare（下载+解压，需凭据）、res_db_upgrade（端到端升级，需凭据）
- 实测：源根 71 工程；嵌套工程 XOS_SDK_Daily/10xv_lv 版本 131，latest 包
  CURRENT-build_J131_261109.tar.gz 下载（47.7MB）、解压、script.ini 定位均通过

## [0.20.0] - 2026-11-09

### 新增
- Web 手工添加设备入口（管理员，设备页「添加设备」）：与 MCP 两段式注册同验证、同信息要求，
  支持两种模式：
  - IP 直连：指定 IP/端口探测后确认注册（POST /devices/probe、/devices/register）
  - 设备发现：集成 adbscan 扫描能力（新 app/discovery.py，自动探测本机 /24 或指定网段，
    并发扫描 5555 后回读 product_name/MAC），列表展示并标记是否已登记，选中后补充编辑再添加
- Agent 意见收集：新表 agent_feedback；MCP 新增 res_feedback（category/content），
  任何有效凭据可提交；设置内新增「Agent 意见」tab，管理员可采纳/暂缓/驳回并填写评审意见，
  支持按状态筛选，用于批判性吸收采纳

### 修复
- 凭据发放幂等：batch-generate 支持 idempotency_key，网络重试命中同一键直接返回原批次、
  不再重复建凭据；batch-send 对已发送结果做短期重放，避免响应丢失导致重复发信
- 设备页 Agent 列空白：auto-import 不写 register_agent；leasing.apply 占用时回写
  device.register_agent，并对有活跃租约但该字段为空的设备从 credential.agent_label 回填

### 清理
- 硬删快速重试产生的重复凭据 49–53（删前已备份，确认无 lease/queue 引用）
- 版本号 0.19.5 -> 0.20.0

## [0.19.5] - 2026-11-09

### 修复
- 修复「接入申请」页点击生成凭据预览无反应：预览弹窗原嵌在设置页条件块内，接入申请页不渲染；
  将预览弹窗移至 el-main 顶层，任意页面均可弹出
- 版本号 0.19.4 -> 0.19.5

## [0.19.4] - 2026-11-09

### 新增
- MCP 工具 res_roadmap：查询路线图与后续逐步释放的能力（todo/backlog），数据源为可维护的 app/roadmap.py
- 侧边栏新增「接入申请」独立页（管理员），承接发接入凭据流程

### 调整
- 信息架构整合：占用/排队/异常合并为「资源调度」子标签；审计移入「设置」子标签；
  侧边栏由 8 项收敛为 6 项（普通用户 5 项）
- 版本号 0.19.3 -> 0.19.4

## [0.19.3] - 2026-11-09

### 修复
- 修复 agent_label 回写丢失：MCP 鉴权中间件解析身份后关闭其会话，导致 credential/principal 游离；
  `_guard` 与注册包装现在用 session.merge 把身份对象并入当前会话，agent_info 标签修改可正常提交
- 版本号 0.19.2 -> 0.19.3

## [0.19.2] - 2026-11-09

### 变更
- 系统介绍内嵌于设置页时隐藏「返回 TRES 控制台」；仅独立全窗口打开 intro.html 时才显示
- 版本号 0.19.1 -> 0.19.2

## [0.19.1] - 2026-11-09

### 变更
- 系统介绍从侧边栏独立入口改为「设置」内的子标签页（iframe 内嵌 intro.html）
- 系统介绍补充总体架构分层图与详细模块图（模块职责 + 源文件路径），纯 HTML/CSS 离线可用
- 版本号 0.19.0 -> 0.19.1

## [0.16.0] - 2026-11-08

### 新增
- 运行时配置助手 `app/runtime_config.py` + `PUT /api/settings`（白名单键，DB KV 覆盖 pydantic 默认，立即生效）
- `DELETE /api/product-types/{type_code}`：无引用才物理删除；有设备/活动租约/排队引用返回 409
- 凭据 `manual_holders`：无邮箱也可生成 token（占位 `manual-<id>@local`，界面不暴露）；batch-send 跳过无邮箱条目

### 变更
- 设置页系统参数改为可编辑表单；设备类型 Tab 增加删除（二次确认）；发凭据支持「仅姓名」条目
- leasing / catalog / patrol / 凭据签发读取运行时配置
- 版本号 0.16.0

## [0.14.0] - 2026-11-08

### 新增
- 4 个固件 MCP 工具：`res_firmware_versions`（DB 版本目录）、`res_flash`（异步刷机）、`res_flash_status`（状态 + 日志尾）、`res_firmware_status`（semver 门禁）
- 刷机复用 `dbxostest.py` + `xosadb2update`：后台线程执行，`flash_job` 落库，QUEUED/RUNNING/SUCCEEDED/FAILED 状态机，日志逐 job 落盘
- 默认保留 data 分区（`preserve_data=True` → `-e data`）；清空 data 必须 `confirm_erase_data=True`
- `product_type` 增加 `db_project_name` / `required_major` / `required_minor` / `required_patch`；`device` 增加 `firmware_version`
- `res_apply` 版本门禁：major/minor 不满足跳过该设备，全部不满足报 NO_COMPATIBLE_DEVICE；未知版本警告放行；patch 落后仅带提示
- 真实设备探测（`prober_real`）读取 `/etc/fw_version`（回退 `/etc/version`），巡检回填 `device.firmware_version`

### 变更
- `product_type` 5 个真实机型回填 db_project_name：esl2 / framex / moto_ld_102d / 10xh_sdk_demo_lh / XOS_SDK_Daily/10xv_lv
- 版本号 0.14.0

## [0.13.0] - 2026-11-08

### 新增
- 发接入凭据改为两步式：先「生成凭据（预览）」调 `/api/credentials/batch-generate`，弹窗展示每人 token / 邮件正文 / MCP 配置，再「确认发送邮件」调 `/api/credentials/batch-send`
- 设备类型分「启用中 / 已停用」两区：主区只列 enabled 类型，停用类型收进折叠面板；停用走旧 disable 接口，启用走 `PUT /api/product-types/{type_code}` body `{enabled: true}`
- `/api/product-types` 列表返回 `enabled` 字段

### 变更
- `/api/version` 的 `name` 由 `Quamm RES` 改为 `Quamm TRES`，`scripts/verify_v1.py` 断言同步更新
- 版本号 0.13.0

## [0.12.0] - 2026-11-08

### 新增
- product_type 扩展 6 个工程/编译元数据字段（defconfig / sdk_repo_cmd / build_cmd / image_path / jenkins_url / notes）；幂等迁移只 ALTER ADD COLUMN
- 完整度判定：defconfig + SDK 获取命令 + 编译命令 + 镜像路径四列都非空 = 【完整】，缺任一 = 【信息不全】；允许信息不全机型存在
- Web 设置页新增「设备类型」Tab：列表打完整度标签，admin 可弹窗编辑 6 字段（PUT /api/product-types/{type_code}）
- res_apply 支持两种二选一：`product_type=`（按机型池申请 / 机型等待队列）或 `device_id=`（指定设备，兼容旧用法 target=）
- res_list_products 每个机型返回 总数 / available / leased(活跃租约) / queued(机型排队人数)
- Web 排队列表行可展开：显示 agent_label + 申请人 email/name、等待机型、已等多久

### 说明
- `/api/version` 的 `name` 当时仍为旧展示名，0.13.0 起统一为 `Quamm TRES`（verify_v1.py 断言同步更新）；版本号由 VERSION 单一真源读取
- 排队测试用例（verify_v1.py）同步改为按机型（product_type）申请，32 项验收保持全 PASS

## [0.11.0] - 2026-11-08

### 新增
- 全局改名：产品展示名 Quamm RES -> Quamm TRES（网页 title / MCP server name / README / 日志前缀 / MCP 配置 key）
- Web 登录：rr_ token 换 8 小时 HttpOnly 会话 cookie；`/api/auth/login|me|logout`；admin/user 两档权限
- 首次引导：库中无 role=admin token 时引导生成第一个管理员（已有 admin@corp.com 保留）
- 人员通讯录（contacts 表，17 人种子）+ 设置页通讯录 Tab（增删改查）
- 发接入凭据：通讯录多选 / 手填邮箱 + 权限 + 备注，后端签 rr_ token 并 SMTP 发 MCP 配置邮件
- SMTP 在线配置（settings 表）+ 发测试邮件
- 凭据台账扩展：name / role / note / 是否激活 / 创建时间；续期 / 吊销
- 租约列表显示申请人 email + name（token 关联联系人）
- user 登录后只看自己的租约 / 申请 / 凭据，看不到他人与占用详情

### 说明
- `/api/version` 的 `name` 自 0.13.0 起统一为 `Quamm TRES`；此前为兼容历史验收脚本保留旧值。

## [0.10.0] - 2026-11-08

### 新增
- 三域骨架（设备申请 / 设备注册 / 设备管理）
- 5 类机型字典 + 20 条一人一 token 凭据
- 20 台模拟设备经真实 MCP 链路注册入库
- 巡检闭环（L3/suspect/offline/恢复）与可用池口径对齐
- 17 个 MCP 工具
- Web 八个一级菜单

### 修复
- res_list_products / res_my_leases 空集合崩溃
- res_whoami is_admin 误判

### 已知限制
- 真实 ADB 探测未接入（仅 mock 后端）
- 串口资源未纳入
- 通知仅落库，未接企微/邮件
