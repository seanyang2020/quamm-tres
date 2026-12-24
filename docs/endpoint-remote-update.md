# 指定节点检查更新

先升级中心至 1.2.63，再安装端侧 1.2.69（main 或 feat）。首次更新仍用本机更新或安装包。控制台管理员在 CtrlRes 节点详情点击「立即检查更新」。MCP 管理员调用 `endpoint_check_update(node_id=..., status_only=False)` 发起，查询时显式传入 `status_only=True`，省略该参数会发起检查。管理员 HTTP 调用 GET /api/update/nodes/{node_id}/check 查询，POST 同一路径带 X-TRES-Action 为 check-update 发起。

- 端侧在注册及正常心跳发送 update_check_v1，取值 enabled、disabled 或 manual。两版全局设置里远程检查默认允许，可以单独关闭。「仅手动」同时禁止定时和远程检查。
- 中心仅在通过节点认证后向目标返回 update_check，包含 id 和 node_id。端侧只检查既有更新源，不接收地址、命令或强制安装参数。后续心跳用 update_check_ack 携带 id、state。scheduled 表示已安排，最终以新版本心跳为准。
- 单进程中心仅在内存保留请求，重启后需等端侧心跳再发。5 分钟内或有在途请求时合并，15 分钟过期。旧端无标记不可下发，旧中心忽略新增字段。远程诊断授权独立，见 [诊断试点](diagnostics-pilot.md)。
- 验收两版的正常、断网、重复、过期、关闭、仅手动、端口占用与租约场景。检查不改变绑定和租约，忙时推迟下载和安装。比对设备 ID、原有会话及任务，再确认空闲安装和版本心跳。
