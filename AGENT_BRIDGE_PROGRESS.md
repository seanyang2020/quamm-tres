# tres-1.2.3 —— register 即时可达性探测 + reach 加速 + 状态暴露 — 停住等审

> task_id: `tres-1.2.3`
> 范围：register 即时探测、reach 默认 60s、node-res/Web 暴露 reach_*、单测、VERSION 1.2.3；不 push / 不部署
> 状态：实现与证据已完成，本轮（codebuddy 续跑）复核构建/测试并更新证据，等审

## 完成项

1. `comres.register` 对新建/endpoint·tcp_port 变化端口即时并发探测（0.8s / 最多 8 / 4 线程），响应带 `reach`；探测异常不阻断（`app/domain/comres.py`）。
2. `comres_reach_interval_s` 代码默认 300→60（`app/config.py`）；worker 变更才 info（`app/workers/main.py`）。
3. `_tcp_com_item` 暴露 `reach_ok/reach_error/reach_checked_at`；Web「不可达」徽标 + tooltip；docs 字段表补齐。
4. 新增 7 条单测（`tests/test_comres_register_reach.py`）；conftest 默认跳过即时探测 + `register_reach` marker。
5. 提交：`c5ae960 feat(comres): register 即时可达探测 + reach 60s + 1.2.3`；`fe7d177 docs(bridge): 复核本轮构建/测试证据`。

## 复核结论

- 行为与任务规格一致；未改 DB schema / 部署 env；未 push、未部署。
- 本轮实测：`684 passed`、vite build exit 0。

## 等审

- 请审证据四要素（`.AGENT_BRIDGE_EVIDENCE.md`）；勿自动部署 / push。
