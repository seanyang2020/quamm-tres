# Quamm TRES 套件开发指南

## 仓库与职责

- 主仓库的 `app/` 负责资源管理、设备身份匹配、串口绑定与租约，`web/` 是管理控制台。
- `vendor/deskserialhub/` 是独立 Git 子模块。套件开发默认使用这里的代码。`elsb/` 管理本地串口服务，`registrar/` 负责采集、注册和心跳。
- 开始修改前分别检查 `git status --short` 和 `git -C vendor/deskserialhub status --short`，保留已有改动。首次检出后用 `git submodule update --init --recursive` 初始化主仓锁定的版本。

## 跨端变更

1. 修改设备身份、指纹、串口绑定、注册或心跳时，同时检查端侧的 `registrar/collector.py`、`registrar/main.py`、`registrar/tres_client.py` 和中心端的 `app/domain/comres.py`。涉及设备详情时还要检查 `app/domain/catalog.py`。
2. 统一列出发送字段、接收行为和验收场景。协议变更要说明新旧版本兼容性和升级顺序，更新相关文档及契约测试。设备身份规则见 `docs/04_设备注册与身份识别方案_V1.md`。
3. 区分串口桥的 `usb_serial` 与板卡的 `fingerprint.identity.sn`。验证旧端省略 `identity_state`、新端上报 `fresh` 或 `unknown` 时的绑定行为，保护人工绑定和在租设备。

## 联调与回归

在主仓根目录使用已安装依赖的 Python 环境运行。端侧测试从子模块目录启动，避免两套测试的导入路径互相影响。

```bash
python -m pytest -q tests/test_endpoint_contract.py
python -m pytest -q tests/test_comres_*.py tests/test_wirelog_*.py
(cd vendor/deskserialhub && python -m pytest -q tests/test_1236_register_*.py tests/test_registrar_collect_online.py)
```

契约测试默认加载主仓锁定的子模块。联调其他工作副本时可单次指定
`DESKSERIALHUB_ROOT=/path/to/deskserialhub python -m pytest -q tests/test_endpoint_contract.py`。
交付前用默认路径复测，报告两端测试结果和未覆盖的真机场景。

## 提交与版本

- 两个仓库独立提交。需要提交跨仓变更时，先提交端侧代码，确认该提交已在子模块远端可获取，再在主仓记录子模块引用与配套改动。
- 升级子模块前检查目标提交和协议变更，联调通过后再更新引用。用 `git diff --submodule=log` 核对版本变化。

## 编译与打包

- DeskSerialHub 两个分支的 Windows 编译打包统一派发到 201 构建虚拟机。使用子模块的 `tools/build201.py`，不在本机执行 Nuitka。
- 仅构建时传 `--no-deploy` 并省略 `--publish`。发布前先跑 main 全量回归，核对目标包库和分支，按 [201 编译打包指南](docs/201-build.md) 验收。
