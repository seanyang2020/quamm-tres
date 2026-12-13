# 串口终端：显示换行 / 回车发送

`web/public/shell.html`（构建后为 `web/dist/shell.html`）是独立全屏 xterm 页。TCP COM / serialhub 对下行字节**纯透传**；不同固件行尾（仅 CR、仅 LF、CRLF）会导致「日志不换行」或「回车无效」。本页在**浏览器渲染层**与**键盘 Enter 映射**上提供可配置能力，**不改后端收发字节流、不改落盘日志**。

## 权威来源与缓存

| 层级 | 角色 |
|------|------|
| **deskserialhub 本机端口配置** | **权威来源**（端侧任务 t1656） |
| **TRES 透传** | `GET/PUT …/shell-newline`（不落库） |
| 浏览器 `localStorage` | **仅缓存**（离线/代理未就绪时占位） |

字段与端侧严格对齐：

- `display_newline`: `"auto"` \| `"normalize"` \| `"raw"`，默认 `"auto"`
- `enter_newline`: `"cr"` \| `"lf"` \| `"crlf"`，默认 `"cr"`

缓存键：`tres-shell-eol:<node_id>:<slot>`，JSON 使用上述字段名（读时兼容旧键 `display` / `enter`）。

## 权威链与接口

权威链：**端侧 deskserialhub 端口配置 → TRES 透传 → 浏览器 localStorage 缓存**。TRES **不**在数据库存这两字段；端侧不可达时 **不**编造默认值冒充端侧，客户端退回本地缓存。

开页：`App.vue` 的 `openWlShell` 给 `shell.html` 带上相对路径
`nl_api=api/wirelog/nodes/<node_id>/ports/<slot>/shell-newline`（无 host；由 `resolveNlApiUrl` 拼 base）。

鉴权与串口 shell 一致：登录会话；GET 至少 read；PUT 须节点已授权 **且** 通过 `_shell_write_access` + `_shell_lease_write_access`（与 shell `can_write` 同口径，不可放宽）。

### GET `/api/wirelog/nodes/{node_id}/ports/{slot}/shell-newline`

TRES：用节点 `local_token` 调端侧 `GET /api/ports`，按 binding.`com_name` 匹配端口，取 `sn` 与两字段。

成功 200：

```json
{
  "display_newline": "auto",
  "enter_newline": "cr",
  "source": "endpoint",
  "sn": "USB-SN-001"
}
```

| 情况 | 状态 | body |
|------|------|------|
| 未登录 | 401 | 会话失效 |
| 节点/绑定不存在 | 404 | `NODE_NOT_FOUND` / `BINDING_NOT_FOUND` |
| binding 无 com_name，或端侧 ports 无匹配 / 无 sn | 409 | `COM_NAME_MISSING` / `PORT_NOT_MATCHED` / `PORT_SN_MISSING` |
| 端侧不可达 / 无 token | 503 | `{ "code": "ENDPOINT_UNREACHABLE", "message": "…" }` |

客户端：503/超时/非 2xx → **静默**保持 localStorage（或默认），不把 TRES 编造值当权威。

### PUT `/api/wirelog/nodes/{node_id}/ports/{slot}/shell-newline`

请求体：

```json
{
  "display_newline": "normalize",
  "enter_newline": "lf"
}
```

TRES：先定位 `sn`，再 `PUT /api/ports/{sn}/params`；成功回写后的值（含 `source`/`sn`）。

| 情况 | 状态 |
|------|------|
| 未登录 | 401 |
| 无写权（未授权 / 无租约） | 403 `SHELL_WRITE_DENIED` |
| 枚举非法 | 400 `INVALID_NEWLINE` |
| 端侧拒绝 | 502 `ENDPOINT_REJECTED` |
| 端侧超时/不可达 | 503 `ENDPOINT_UNREACHABLE` |

客户端：PUT 失败 hint「未保存到端侧…」，**不回滚**下拉。

## 为什么只在渲染层做归一化

- 后端 `wirelog` / TCP COM 保持字节原样，便于对账、抓包、落盘与多客户端一致。
- 行尾语义因设备而异：进度条常用裸 `\r` 覆盖同行；日志设备可能只用 `\r` 换行。
- 实现：`convertEol: false`，在 `term.write` 之前经 `createDisplayEolNormalizer` 流式处理；WebSocket `out` 帧的原始 `data` 不变。

## 显示换行（`display_newline`）

| 值 | 文案 | 语义 |
|----|------|------|
| `auto`（**默认**） | 自动 | 裸 LF → CRLF；裸 CR **保持**；CRLF 原样。**必须与旧 `convertEol: true` 完全一致**。 |
| `normalize` | 全归一 | CR、LF、CRLF **一律**输出 CRLF。适合只用 CR 换行的设备；进度条会变成多行。 |
| `raw` | 原样 | 完全透传，交给设备控制序列 / xterm 默认解释。 |

跨 chunk：若一块以 `\r` 结尾、下一块以 `\n` 开头，按 **一个** CRLF 处理。

## 回车发送（`enter_newline`）

| 值 | 文案 | Enter 发出 |
|----|------|------------|
| `cr`（**默认**） | CR(`\r`) | `\r` |
| `lf` | LF(`\n`) | `\n` |
| `crlf` | CRLF(`\r\n`) | `\r\n` |

仅当 `onData` 收到**单独的** `\r`（Enter）时映射；其它按键 / 粘贴不受影响。

## 页面行为（含 `nl_api`）

可选 query：`nl_api`（见下节契约）。

1. **打开页**：先套用 localStorage 缓存（或默认）→ 若有 `nl_api`，GET 端侧；成功则应用并写回缓存；失败（404/超时/跨域）**静默**保持缓存/默认。
2. **重连**：再次 GET（同容错）。
3. **改下拉**：本地**立即生效**并写缓存；若有 `nl_api` 则 PUT；失败时 hint 追加「未保存到端侧（离线），仅本地生效」，**不回滚**界面。
4. 不把 token 等凭据写进页面 URL 参数设计之外的位置，也不写入 debug/日志；请求使用 `credentials: 'same-origin'`（同源 cookie），body/query 不含密钥字段。

hint 例：`显示换行=全归一 · 回车发送=LF`；PUT 失败时再追加离线提示。

## 端侧对接契约（供 TRES 代理任务）

页面通过 query `nl_api` 拿到代理 URL 后，只发下列请求。TRES 应代理到 deskserialhub 本机端口配置；本页对后端字节流无其它依赖。

### URL

- Query：`nl_api`（可选）
  - 相对 app base：`api/wirelog/nodes/<node_id>/ports/<slot>/shell-newline`
  - 或带挂载前缀的绝对 path：`/tres201/api/wirelog/nodes/<node_id>/ports/<slot>/shell-newline`
  - 或绝对 URL：`https://…/…/shell-newline`
- 解析规则见 `resolveNlApiUrl`（`web/public/shellEol.js`）。
- 建议完整页例：  
  `shell.html?node_id=…&slot=1&nl_api=api/wirelog/nodes/…/ports/1/shell-newline`

### GET — 读取权威配置

- **Method**：`GET`
- **Headers**：`Accept: application/json`；`credentials: same-origin`
- **Timeout**：浏览器侧约 15s（AbortController）
- **响应 200 JSON**（字段名必须一致）：

```json
{
  "display_newline": "auto",
  "enter_newline": "cr"
}
```

- 其它字段可忽略；非法枚举由页面回落默认。
- **非 2xx / 超时 / 非 JSON / 跨域**：页面静默失败，不改当前 UI（已是缓存或默认）。

### PUT — 写回权威配置

- **Method**：`PUT`
- **Headers**：`Accept: application/json`；`Content-Type: application/json`；`credentials: same-origin`
- **Timeout**：约 15s
- **请求体**（仅此两字段；**不要**要求页面传 token）：

```json
{
  "display_newline": "normalize",
  "enter_newline": "lf"
}
```

- **响应**：2xx 即可（body 可空或回显同结构）。
- **失败**：页面保留用户所选值，hint 提示未保存到端侧。

### 错误与鉴权建议（代理实现方）

- 鉴权走既有 TRES / 节点会话（cookie 或网关），**勿**让 shell 页拼接 `?token=`。
- 404：代理未上线或端口不存在 → 页面已按静默回退处理。
- 校验枚举；未知值可 400 或由端侧拒绝（页面 PUT 失败仅 hint）。

## 代码位置

- 算法与 API 钩子：`web/public/shellEol.js`（`web/src/shellEol.js` re-export）
- 单测：`web/tests/shellEol.test.mjs`（`cd web && node --test tests/shellEol.test.mjs`）
- 页面：`web/public/shell.html`

## 手动验证（示例端口）

对只发 CR 或只发 LF 的 raw TCP（如 `172.16.60.153:20020`）：

1. 无 `nl_api`：行为同本地缓存；默认自动 / CR。
2. 设备只用 `\r` 换行：自动 → 同行覆盖；切「全归一」→ 逐行。
3. Enter 无响应：试 CR / LF / CRLF。
4. 带 `nl_api` 且代理 404：打开无报错，仍用缓存；改下拉后 hint 出现「未保存到端侧…」，界面不回滚。
5. 代理就绪后：打开/重连应拉到端侧值；改下拉后刷新/他端应看到同一配置。
