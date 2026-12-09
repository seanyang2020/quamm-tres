# knock-devicetype-120 —— R9 knock 按设备类型匹配 — 停住等审

> task_id: `knock-devicetype-120`
> 分支：`feat/knock-devicetype-120`（基线 `b97df59`）
> 范围：knock 名单 type/project/any；探测链路透传 device_type；前端匹配方式 UI；单测锁死触发条件。不含 VERSION/CHANGELOG、不 push、不部署。

## 完成项

1. `knock_projects` 扩展 match=type|project|any；老配置无 match=project；`project_name=*` 规范化为 any；唯一性按 `(match,key)`。
2. 匹配优先级：device_type → project_name → any（any 仅 `allow_wildcard=True` / 注册前）。
3. `probe` / `patrol` / `catalog` / `leasing` 申请路径透传 `device_type`；缺参退化为 project。
4. 前端 Knock 名单：匹配方式下拉 + 设备类型（`/api/product-types`）/ 工程 / 通配；文案写明优先级。
5. 新增 `tests/test_knock_match.py` + 扩展 `test_knock_probe_v2.py`；功能提交 `027118c`。
6. 续跑复验：全量 pytest 656 绿；`npm run build` 绿（exit 0）。

## 等审

- 请审证据四要素（见 `.AGENT_BRIDGE_EVIDENCE.md`）；勿自动部署 / push。
