# quamm-res 0.54.32 —— update manifest 节点 token + 包名兼容 elsb — 停住等审

> task_id: `quamm-res-0.54.32`  
> 状态：**实现完成 + 全量 pytest 504 passed**；已本地 commit；未 push / tag / 部署 201  
> VERSION：`0.54.32`

## 做了什么

1. **A**：`web_auth` 新增可复用节点 token 鉴权（复用 `wirelog._auth_node`），`require_login_or_node` = cookie 或 Bearer 其一。
2. **B**：`GET /api/update/manifest` 改用上述鉴权；包名 `elsb`→`deskserialhub`→`tres-serialhub`；返回 `name`；404「该渠道暂无 elsb 安装包」。
3. **C**：`GET /api/packages/{id}/download` 同样放行 node_token；审计 actor=`node:<node_id>`。
4. 版本 0.54.32；新增 `tests/test_update_manifest_node_token.py`；顺手修测试夹具机型字典 + mcp http `agent_info`，全量绿。

## 未做 / 待审

- 未改前端 `web/dist`
- 未 push / tag / 部署 172.16.1.201
- 上线需重启 `quamm-tres.service`（纯后端）；**不需要**重建 web/dist

---

# t1282 放开 usr 手动探测 + 探测失败原因（0.54.28）— 历史

> 见 git 历史；本文件顶部为当前任务。
