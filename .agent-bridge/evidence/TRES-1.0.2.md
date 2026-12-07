# TRES 1.0.2 复盘：反代子路径 Shell 404 / xterm / WS

task_id: `TRES-1.0.2`  
VERSION: `1.0.2`

## a) 为什么会产生这个低级错误

开发与联调长期在根路径（`http://127.0.0.1:9100/`）打开控制台，点击「串口 Shell」时
`window.open('/shell.html?…')`、以及 `web/public/shell.html` 里写死的
`/vendor/xterm.js`、`/api/wirelog/.../shell` 都能工作，问题被环境一致性掩盖。

线上 TRES 经 cpolar **子路径**暴露：`https://…/tres201/#/ctrlres`，反代规则是
`/tres201/*` 去前缀转发到 `127.0.0.1:9100`。浏览器仍按「站点根」去请求
`/shell.html`、`/vendor/xterm.js`、`ws://host/api/...`，前缀丢失 → 404 /
xterm 加载失败 / WS 握手失败。后端与 `web/dist` 产物本身是好的
（本机 `9100/shell.html` 与 `/tres201/shell.html` 经反代均为 200）。

直接逃逸点：vite `base: './'` **只**重写打包进 `index.html` 的 `./assets/*`；
`window.open` 与 `web/public/` 下手写静态页**不经过打包器**，相对 base 配置对其无效。
同时缺少「发布后对公网 base 做 smoke」与「本地默认走带前缀反代」的 E2E，回归门禁空白。

## b) 代码/流程上的根因

1. **无统一 base 抽象**：各处手拼以 `/` 开头的路径；`apiUrl` 曾依赖 vite
   `BASE_URL='./'` 的相对解析，对跨页 `window.open` 与 public 页仍无效。
2. **反代前缀只存在于运维手工配置**（cpolar / 某台 Caddy），仓库内无可审计文档，
   开发者默认不知道线上不是根路径。
3. **没有门禁**：无「禁止根路径资源引用」的测试/CI；无发布前对
   `<public_base>/shell.html`、`vendor/xterm.js`、`assets/index-*.js` 的 200 断言。

## c) 从根本上避免的机制（可执行）

### 1. Lint / 测试门禁

```bash
.venv/bin/python -m pytest tests/test_web_base_path.py tests/test_subpath_proxy_smoke.py -q
.venv/bin/python -m pytest tests -q
```

- `test_web_base_path`：扫描 App.vue 禁止 `window.open('/`、`href="/`、`src="/`；
  shell.html 资源须相对路径；WS 须经 `appBase`/`appUrl`；并镜像断言 `appBase` 行为。
- `test_subpath_proxy_smoke`：ASGI 剥 `/tres201` 前缀后断言静态资源 200。

### 2. 部署门禁（失败中止发布；勿直接改 201）

见 `deploy/README.md` 中 `PUBLIC_BASE=…` 的 curl 片段：对
`<public_base>/shell.html`、`/vendor/xterm.js`、入口解析出的 `assets/index-*.js`
做 HTTP 200 断言。

### 3. 预览环境（开发自测默认走子路径）

```bash
python -m uvicorn app.main:app --host 127.0.0.1 --port 9100
caddy run --config - <<'EOF'
:18080 {
  handle_path /tres201/* {
    reverse_proxy 127.0.0.1:9100
  }
}
EOF
# 打开 http://127.0.0.1:18080/tres201/
```

无 Caddy 时可用本仓库 `tests/test_subpath_proxy_smoke.py` 的 ASGI 包装做同等冒烟。

### 4. 文档

`deploy/README.md` 写明 cpolar `/tres201` 与 Caddy `handle_path` 规则，前缀可审计，
不再只活在某台机器面板里。

## 本次未覆盖风险

- cpolar / 公网侧 **WebSocket Upgrade** 是否完整转发（本地冒烟未测 WS 握手）。
- TLS 证书与隧道端口漂移。
- 非 `/tres201` 的其它子路径命名（逻辑通用，但发布脚本需改 `PUBLIC_BASE`）。
- hash SPA 在「无尾斜杠且服务端 302」与「pathname 被改写」的极端 CDN 行为。
