# 反馈与建议

## 入口和处理流程

- 登录 TRES 后，左侧账号区上方的「问题反馈」在新标签页打开网页。管理员也能在「设置 → 反馈与建议」里发起反馈。
- DeskSerialHub 成功注册后，在 ☰ 菜单点「问题反馈…」。停止共享、未注册或授权失效时隐藏。原设置中的反馈表单已移除，关于信息保留。
- 选择类型，描述问题，可直接粘贴、拖入或选择截图，在日志框粘贴相关片段。提交前手动遮盖敏感信息。成功后保留反馈编号。
- 管理员在「设置 → 反馈与建议」按状态筛选，点「查看详情与附件」查看原文、放大截图、阅读日志。保留采纳、暂缓、驳回、删除及删除审计。删除反馈同步删除材料。

## 接口和存储

| 接口 | 调用方与行为 |
|---|---|
| POST /api/feedback/ticket | 已获批准的节点用 Bearer node_token 换取 30 分钟单次提交凭证。仅将短期凭证放入网页 URL 片段，页面加载后清除。刷新或过期需从菜单重新打开。 |
| POST /api/feedback | TRES 登录会话或单次凭证。服务端确定提交来源。成功提交后凭证失效。 |
| GET /api/feedback | 管理员列表。新增 has_evidence 标记，列表不加载截图及日志。 |
| GET /api/feedback/{feedback_id}/evidence | 管理员按需读取 logs、images，禁止缓存。 |

网页请求使用 JSON。category 沿用 bug、improvement、question、praise。content 必填，最多 4000 字，logs 最多 50000 字。images 为最多 4 张 PNG、JPEG、WebP 静态图的 data URL，单张不超过 3 MiB 和 1600 万像素，合计不超过 6 MiB。反向代理应允许至少 10 MiB 请求体以容纳 Base64 编码。页面不会自动抓取本地日志或截图。

## 升级与验收

先按 requirements.lock 更新 TRES 依赖并构建 web，再重启中心。启动建表会添加 feedback_ticket 和 feedback_evidence，已有 agent_feedback 保留。旧端 /api/comres/feedback 和 MCP 继续使用原通道。再升级 DeskSerialHub，旧中心缺少入口时会提示升级。无需更改注册或心跳报文。

验收时检查未注册隐藏、注册后显示、注销后隐藏。分别从两个入口提交带截图和多行日志的反馈，核对来源、编号和附件。检查普通用户无法读取列表及材料，过期或复用的凭证不可提交，删除后附件不可读取。
