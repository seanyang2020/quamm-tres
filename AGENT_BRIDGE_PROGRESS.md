# tres-1.2.3 —— register 即时可达性探测 + reach 加速 + 状态暴露 — 停住等审

> task_id: `tres-1.2.3`
> 范围：register 即时探测、reach 默认 60s、node-res/Web 暴露 reach_*、单测、VERSION 1.2.3；不 push / 不部署

## 完成项

1. `comres.register` 对新建/endpoint·tcp_port 变化端口即时并发探测（0.8s / 最多 8 / 4 线程），响应带 `reach`；探测异常不阻断。
2. `comres_reach_interval_s` 代码默认 300→60；worker 变更才 info。
3. `_tcp_com_item` + Web「不可达」徽标；docs 字段表补齐。
4. 新增 7 条单测；全量 pytest `684 passed`；vite build 通过。
5. 提交：`feat(comres): register 即时可达探测 + reach 60s + 1.2.3`。

## 等审

- 请审证据四要素；勿自动部署 / push。
