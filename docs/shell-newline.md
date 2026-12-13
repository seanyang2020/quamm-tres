# 串口终端：显示换行 / 回车发送

`web/public/shell.html`（构建后为 `web/dist/shell.html`）是独立全屏 xterm 页。TCP COM / serialhub 对下行字节**纯透传**；不同固件行尾（仅 CR、仅 LF、CRLF）会导致「日志不换行」或「回车无效」。本页在**浏览器渲染层**与**键盘 Enter 映射**上提供可配置能力，**不改后端收发、不改落盘日志**。

## 为什么只在渲染层做归一化

- 后端 `wirelog` / TCP COM 保持字节原样，便于对账、抓包、落盘与多客户端一致。
- 行尾语义因设备而异：进度条常用裸 `\r` 覆盖同行；日志设备可能只用 `\r` 换行。渲染侧可按端口偏好切换，而不污染原始流。
- 实现：`convertEol: false`，在 `term.write` 之前经 `createDisplayEolNormalizer` 流式处理；WebSocket `out` 帧的原始 `data` 不变。

## 显示换行（三档）

工具条「显示换行」；按 `(node_id, slot)` 存 `localStorage`（键 `tres-shell-eol:<node_id>:<slot>`）。

| 值 | 文案 | 语义 |
|----|------|------|
| `auto`（**默认**） | 自动 | 裸 LF → CRLF；裸 CR **保持**（进度条可用）；CRLF 原样。行为对齐旧版 `convertEol: true`。 |
| `normalize` | 全归一 | CR、LF、CRLF **一律**输出 CRLF。适合只用 CR 换行的设备；进度条会变成多行。 |
| `raw` | 原样 | 完全透传，交给设备控制序列 / xterm 默认解释。 |

跨 chunk：若一块以 `\r` 结尾、下一块以 `\n` 开头，按 **一个** CRLF 处理（归一化器记住 pending CR）。

## 回车发送（三档）

工具条「回车发送」；同样按 `(node_id, slot)` 持久化。

| 值 | 文案 | Enter 发出 |
|----|------|------------|
| `cr`（**默认**） | CR(`\r`) | `\r`（xterm 默认） |
| `lf` | LF(`\n`) | `\n` |
| `crlf` | CRLF(`\r\n`) | `\r\n` |

仅当 `onData` 收到**单独的** `\r`（Enter）时映射；Backspace（DEL→BS）及其它按键 / 粘贴多字节串不受影响。

## hint 栏

底部 hint 追加当前模式，例如：`显示换行=全归一 · 回车发送=LF`，避免「看不出为什么换行了」。

## 代码位置

- 算法：`web/public/shellEol.js`（`web/src/shellEol.js` 为 re-export，供 `node --test`）
- 单测：`web/tests/shellEol.test.mjs`（cwd=`web`：`node --test tests/shellEol.test.mjs`）
- 页面：`web/public/shell.html`

## 手动验证（示例端口）

对只发 CR 或只发 LF 的 raw TCP（如 `172.16.60.153:20020`）：

1. 打开串口终端，确认 hint 为默认「自动 / CR」。
2. 设备若只用 `\r` 换行：自动模式下同行覆盖（像不换行）→ 切「全归一」应逐行显示。
3. 设备若只用 `\n`：自动 / 全归一均应换行；「原样」且无外层转换时可能挤在一行（取决于 xterm）。
4. 输入命令后 Enter 无响应：依次试「回车发送」CR / LF / CRLF，找到固件期望值；刷新后偏好应保留。
