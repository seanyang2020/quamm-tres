# Quamm TRES 部署说明（含反代子路径）

## 版本

以仓库根目录 `VERSION` 为准。Web 静态资源来自 `web/dist`（`cd web && npm run build`）。

## 本地默认端口

```bash
python -m uvicorn app.main:app --host 0.0.0.0 --port 9100
```

- 控制台：`http://127.0.0.1:9100/`
- Shell 页：`http://127.0.0.1:9100/shell.html`
- xterm：`http://127.0.0.1:9100/vendor/xterm.js`

## 线上常见形态：cpolar + 子路径 `/tres201`

运维约定（须写入本 README，禁止只存在于某台机器面板）：

| 公网路径 | 后端 |
|----------|------|
| `https://<cpolar-host>/tres201/*` | 去掉前缀 `/tres201` 后转发到 `127.0.0.1:9100` |

示例：

- 控制台：`https://2.tcp.cpolar.cn:13917/tres201/#/ctrlres`
- Shell：`https://…/tres201/shell.html`（**不是** `/shell.html`）
- 静态：`https://…/tres201/vendor/xterm.js`、`https://…/tres201/assets/index-*.js`

前端运行时用 `appBase()` / `appUrl()` 从 `location.pathname` 推前缀；
**不要**再手写以 `/` 开头的跨页跳转或 `public/` 资源路径。

## Caddy 示例（子路径反代）

```caddyfile
:13917 {
  handle_path /tres201/* {
    reverse_proxy 127.0.0.1:9100
  }
}
```

`handle_path` 会剥掉 `/tres201` 前缀。若用 `handle` + `uri strip_prefix` 亦可，效果需与上表一致。

## 本地子路径预览（开发默认建议走这条）

先起后端，再起一条剥前缀的反代（任选其一）。

### A) Python 一次性前缀代理

```bash
# 终端 1
python -m uvicorn app.main:app --host 127.0.0.1 --port 9100

# 终端 2（剥 /tres201）
python - <<'PY'
from starlette.applications import Starlette
from starlette.routing import Mount
from starlette.requests import Request
from starlette.responses import Response
import httpx, uvicorn

UP = "http://127.0.0.1:9100"
PREFIX = "/tres201"

async def proxy(request: Request):
    path = request.url.path
    if path.startswith(PREFIX):
        path = path[len(PREFIX):] or "/"
    url = UP + path
    if request.url.query:
        url += "?" + request.url.query
    async with httpx.AsyncClient() as client:
        r = await client.request(
            request.method, url,
            content=await request.body(),
            headers={k: v for k, v in request.headers.items() if k.lower() != "host"},
            timeout=30.0,
        )
    return Response(r.content, status_code=r.status_code, headers=dict(r.headers))

app = Starlette(routes=[Mount("/", route=None)])  # placeholder
# 更简单：用下面 ASGI 包装 + uvicorn 同进程测，或直接用 Caddy。
print("prefer Caddy snippet below for local preview")
PY
```

### B) Caddy 本地预览（推荐）

```bash
# 终端 1
python -m uvicorn app.main:app --host 127.0.0.1 --port 9100

# 终端 2
caddy run --config - <<'EOF'
:18080 {
  handle_path /tres201/* {
    reverse_proxy 127.0.0.1:9100
  }
}
EOF

# 浏览器打开 http://127.0.0.1:18080/tres201/
# curl 探活：
curl -sI http://127.0.0.1:18080/tres201/shell.html | head -1
curl -sI http://127.0.0.1:18080/tres201/vendor/xterm.js | head -1
```

### C) 仅用 pytest 冒烟（无浏览器）

```bash
cd web && npm run build && cd ..
python -m pytest tests/test_subpath_proxy_smoke.py tests/test_web_base_path.py -q
```

## 发布前部署门禁（脚本片段，勿直接改 201）

在指向**公网或预览** base 的环境执行；失败则中止发布：

```bash
PUBLIC_BASE="${PUBLIC_BASE:-https://2.tcp.cpolar.cn:13917/tres201}"
PUBLIC_BASE="${PUBLIC_BASE%/}"

fail=0
for path in /shell.html /vendor/xterm.js; do
  code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 15 "${PUBLIC_BASE}${path}")
  echo "$code ${PUBLIC_BASE}${path}"
  [ "$code" = "200" ] || fail=1
done

# assets 带 hash：先从 index 或目录探测一个 js
js=$(curl -fsS --max-time 15 "${PUBLIC_BASE}/" | grep -oE 'assets/index-[^\" ]+\.js' | head -1)
if [ -n "$js" ]; then
  code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 15 "${PUBLIC_BASE}/${js}")
  echo "$code ${PUBLIC_BASE}/${js}"
  [ "$code" = "200" ] || fail=1
else
  echo "WARN: 未能从入口 HTML 解析 assets/index-*.js"
  fail=1
fi

exit $fail
```

## Lint / 测试门禁

```bash
python -m pytest tests/test_web_base_path.py tests/test_subpath_proxy_smoke.py tests/test_adb_exec_ansi.py -q
python -m pytest tests -q
```

`test_web_base_path` 禁止 App.vue / shell.html 再引入根路径 `href="/…"`、`window.open('/…')` 等。
