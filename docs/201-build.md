# 201 编译打包指南

两个 DeskSerialHub 分支共用 201 的 Windows Server 2022 构建虚拟机，按顺序派发。构建入口为子模块的 [build201.py](../vendor/deskserialhub/tools/build201.py)，执行器通过 SSH 与 WinRM 调用远端 Nuitka。TRES 服务端部署单独走主仓的 [release-to-201.sh](../scripts/release-to-201.sh)，可先用 `--dry-run` 预演。

| DeskSerialHub 分支 | 发布预设 | 产物 | TRES 包库 | 令牌环境变量 |
|---|---|---|---|---|
| main | main | TRESEndPoint.exe | 201 | TRES_TOKEN |
| feat/rsb-bridge-0440 | feat | MCPEndPoint.exe | 10.25 | TRES_TOKEN_FEAT |

## 准备

在 TRES 根目录运行。确认 SSH 别名 `201` 可用，设置 `RSB_ROOT` 指向独立的 feat 工作树。核对两份源码、提交、版本和 RSB 开关。构建工具打包的是工作目录，先排除未提交文件、凭据和本机配置。令牌只从环境变量读取，不写入日志或仓库。

```bash
MAIN_ROOT="$PWD/vendor/deskserialhub"
TOOL="$MAIN_ROOT/tools/build201.py"
: "${RSB_ROOT:?请指定 feat 工作树}"
git -C "$MAIN_ROOT" status -sb
git -C "$RSB_ROOT" status -sb
python "$TOOL" vm status
```

发布前 main 全量 pytest 必须通过。两个分支分别验证注册、串口及套件契约，运行方式见 [AGENTS.md](../AGENTS.md)。运行端侧测试时使用对应 Python 环境，Linux 无显示器时用 xvfb-run。

```bash
(cd "$MAIN_ROOT" && python -m pytest -q tests)
(cd "$RSB_ROOT" && python -m pytest -q tests)
env -u DESKSERIALHUB_ROOT python -m pytest -q tests/test_endpoint_contract.py
DESKSERIALHUB_ROOT="$RSB_ROOT" python -m pytest -q tests/test_endpoint_contract.py
```

## 仅构建

每次派发使用唯一任务名。脚本自动启动虚拟机、上传、构建、取回产物及自检。以下命令不部署到本机工具目录，也不上传包库。

```bash
RUN=$(date -u +%Y%m%d%H%M%S)
python "$TOOL" build --repo "$MAIN_ROOT" --entry TRESEndPoint.py --name "ds${RUN}m" --no-deploy
```

## 已授权的双分支发布

发布会覆盖工具目录中的对应程序，发布器核对新包清单、回下载 SHA-256 后默认清理本库同文件名、同 elsb/Windows/prod 的旧正式包。main 仅限 201，feat 仅限 25。用 `--keep-old` 保留旧包。先核对两端源码版本与 `VER` 一致。遇到同版本 409 时停止核对，避免误删现有包。两次构建之间使用 `--keep-vm`，若中断，确认无其他任务后用 `vm down` 收尾。

```bash
: "${VER:?请指定发布版本}" "${TRES_TOKEN:?缺少 main 令牌}" "${TRES_TOKEN_FEAT:?缺少 feat 令牌}"
RUN=$(date -u +%Y%m%d%H%M%S)
python "$TOOL" build --repo "$MAIN_ROOT" --entry TRESEndPoint.py --name "ds${RUN}m" \
  --publish main --version "$VER" --notes "main $(git -C "$MAIN_ROOT" rev-parse --short HEAD)" --keep-vm &&
python "$TOOL" build --repo "$RSB_ROOT" --entry TRESEndPoint.py --name "ds${RUN}f" \
  --publish feat --version "$VER" --notes "feat $(git -C "$RSB_ROOT" rev-parse --short HEAD)"
```

## 153 笔记本部署

双分支部署还需同步到 `LAPTOP-AA1E1GQM`（`172.16.60.153`）的 `C:\tools\xos_tools\`。构建脚本不会自动执行这一步。仅构建时跳过部署。

1. 确认主机名、运行的发行版及串口占用。将 main 的 `TRESEndPoint.exe` 和 RSB 的 `MCPEndPoint.exe` 一起暂存，核对 Windows 文件版本及两份 SHA-256。
2. 备份原程序与 `deskserialhub-version.txt`。在没有传输或在用会话时正常退出程序，替换两版文件并更新版本记录，保留节点配置和凭据。
3. 只启动原先运行的发行版。以启动文件判断版本，RSB 的解包子进程也叫 `TRESEndPoint.exe`。复核安装文件哈希、201 上的节点版本、心跳、端口及电源同步。端口注册与设备指纹绑定分开验收。

## feat 主机身份兼容

已绑定 RSB 主机身份的机器要求客户端在注册时提供本机证明。feat 1.2.50 已合入 feat/rsb-bridge-0440 到 afd9ca4 的相关改动。构建前核对实际源码包含 elsb/rsb_identity.py、elsb/rsb_tcp.py 和注册调用，运行 tests/test_rsb_register_ack.py、tests/test_rsb_close.py 和 tests/test_rsb_tcp.py。main 与 feat 有独立的源码差异，不能只替换 features.py 生成 feat。

验收应同时确认 8780 的 health.rsb.registered、端口注册、TRES 心跳和电源同步。若出现 IDENTITY_CONFLICT，保留本机密钥和配对，检查客户端版本与服务地址。禁止打包密钥和记录注册原文。

## 验收

- 检查产物自检日志，确认 Tk/Tcl、图标、Web 和电源配置已包含。失败时用 `python "$TOOL" status --name 任务名` 查日志。
- 发布时分别查两库的 `GET /api/packages`，核对 elsb、Windows、prod、版本、文件名和大小。显式发布缺少对应令牌、发布脚本或上传失败时返回非零。核对工具目录副本已同步，旧脚本可能跳过上传仍返回成功。
- 检查 201 的 `/home/versions/build201/src` 为空，`out` 仅留 `put.log`，虚拟机工作目录已清理。用 `python "$TOOL" vm status` 确认 VM_STOPPED 和 WinRM 关闭。


## TRES 服务端发布与回滚

在主仓运行 `bash scripts/release-to-201.sh --preflight`，会构建 Web 并在 201 临时目录演练安装，结束后清理，不切换服务。无参数只安装到新版本目录。`--activate` 可直接发布，也可启用已安装的同版本目录。已安装目录不会被本地文件覆盖，修改构建后请使用新版本号。201 上同时只允许一个部署事务。

- 新增运行依赖时同步维护 `requirements.txt` 和 `requirements.lock`。发布按 `requirements.txt` 解析，复用共享 venv 里满足约束的包。201 的 quamm 用户需要能从配置的 pip 源获取缺少的 wheel。补装的包随版本存放，依赖两个 systemd 服务从 `current` 执行 `python -m` 的加载顺序。离线复检、`pip check` 或 API、Worker 导入失败均在切换前退出。
- 激活要求已有有效的 `current` 软链接供回滚。原子切换后重启两项服务，在约 60 秒内重试，要求两项服务均为 active、进程号稳定、工作目录正确且 `/api/health` 返回 HTTP 200、status 为 ok、版本匹配。若设置 `TRES_PUBLIC_BASE`，201 还必须能访问该地址的首页、入口 JS、Shell 和 xterm 脚本。
- 重启失败或验收超时会恢复旧链接，重启并复查两个服务。回滚成功也返回非零并保留失败版本。若提示回滚验收失败，请立即检查 `readlink -f /opt/quamm-tres/current` 和 `journalctl -u quamm-tres -u quamm-worker -n 100`。回滚仅覆盖代码和随版本安装的依赖，数据库迁移需单独确保向后兼容。

## TRES 历史目录

`scripts/release-to-201.sh --activate` 默认在两项服务都切换到新目录且健康检查通过后删除版本号更低、VERSION 标记匹配的发布目录。数据库、配置、日志、备份和数据目录移至 `/opt/quamm-tres/retained-data/<旧版本>/`。显式传 `--keep-old` 可保留历史代码。清理后回滚需重新部署旧构建。25 使用原地更新，无历史发布目录。
