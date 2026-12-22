# `GET /api/node-res/resource-status` 字段说明

鉴权：节点 `Bearer` token（`rr_`）。聚合本节点 `tcp-com` / `powercom` 占用与绑定视图。

## 公共字段（每条 `resources[]`）

| 字段 | 说明 |
|---|---|
| `kind` | `tcp-com` / `powercom` |
| `key` | tcp-com=COM 名；powercom=`{power_dev}:CHn` |
| `endpoint` | tcp-com=端口号；powercom=`power_dev` |
| `occupied` | 是否占用 |
| `lease_id` | 占用时关联租约；未占用为 `null` |
| `holder` | `{email,name}` |
| `device_id` | **仅占用时**非空（兼容 deskserialhub 1.2.0+） |
| `display_name` | **仅占用时**非空 |
| `purpose` / `expires_at` / `origin` | 占用相关；未占用多为 `null` |

## 1.2.2 新增：绑定设备视图（未占用也返回）

### tcp-com

| 字段 | 说明 |
|---|---|
| `bound_device_id` | 绑定设备 id；未绑定 `null` |
| `bound_display_name` | 设备显示名 |
| `device_owner` | 设备 owner |
| `device_register_agent` | 注册 Agent |
| `device_share_scope` | `shared` / `private` / `restricted` |
| `device_allowed_agent_labels` | Agent 标签名单（list；无则 `[]`） |

### powercom

| 字段 | 说明 |
|---|---|
| `bound_device_id` | 来自 `PowerResBinding.device_id`；无绑定 `null` |
| `bound_display_name` | 绑定设备显示名 |
| `device_owner` | 绑定设备 owner |

## 1.2.3 新增：tcp-com 可达性

| 字段 | 说明 |
|---|---|
| `reach_ok` | TRES→endpoint TCP 探测结果；未测为 `null` |
| `reach_error` | 失败短码（`refused` / `timeout` / `no_route` / …）；成功为 `null` |
| `reach_checked_at` | ISO 时间；未测为 `null` |

节点侧可用 `bound_device_id` + 自身 TRES token 调 `POST /api/leases/apply`。

## 端侧最近一次自检

资源列表复用已有上报。读取列表、打开绑定详情或悬停时均不向硬件发命令。

| 资源 | 上报来源 | 返回字段与显示规则 |
|---|---|---|
| PowerCom | `/api/powerres/sync` 的设备快照，变化时增量同步，定期全量同步 | 同一控制器的空闲和在租通道返回 `device_state`（`ok`、`absent`、`busy`、`faulted`、`unknown`）、`last_probe_at_ms`（Unix 毫秒）、`error_code`。通道开关与控制器健康独立。 |
| TCP-COM | `/api/comres/register` 和 `/api/comres/heartbeat` | `health_state` 表示端侧状态。枚举在线不保证板卡有响应，中心 TCP 检测仍单独使用 `reach_*`。 |

端侧优先显示本机快照，插拔后无需等待轮询。缺少本地快照时使用中心缓存，轮询过期有标记。旧端未提供自检数据时允许缺字段或为 null，不据此判断离线。旧中心不返回新增字段时，新端仍可显示本机结果。两端可独立升级，无需数据库迁移。验收覆盖关电但控制器正常、拔出时保留上次通道状态、在租状态不变，以及串口本地探测成功但中心 TCP 检测失败。
