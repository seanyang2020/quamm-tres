"""Print Agent Bridge task payloads for review. Does not enqueue work."""
import argparse
import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENDPOINT = ROOT / "vendor/deskserialhub"
TREES = ROOT.parent / "quamm-res-worktrees/diag-v1"
SCOPE = """实现远程诊断 v1 的独立模块及测试。只改 files 并在当前 worktree 工作。
禁止提交、推送、发布、改版本、改公共入口、访问真实设备、连接线上服务或读取生产配置。
不打开串口、不发探测、不改租约或共享。所有外部依赖注入，用临时目录、模拟时钟和假数据。
只读快照和状态事件，白名单字段，拒绝原始串口、凭据、任意命令和文件读取。
会话必须绑定站点、节点、发行版、boot_id、端口、接线代次、操作者、模式和有效期。
未知授权拒绝。普通心跳仅提示 diag_pending，不传密钥、地址或命令。
会话模式 snapshot/trace。状态 queued/claimed/collecting/completed/rejected/revoked/expired/failed。
HTTP 前缀 /api/diagnostics。POST /sessions 接收 node_id、ports、mode、reason、ticket_ref、ttl，
返回 session_id、state、expires_at。POST /claim，GET /sessions/{id}，POST /sessions/{id}/stop。
POST 和 GET /sessions/{id}/events 使用 {events,ack_seq,gap}，GET 用 after 游标，WSS /sessions/{id}/stream。
中心授权回调 authorize_session(principal, session_id, action) 返回可信会话映射，拒绝抛 PermissionError。
端侧注入 build_snapshot(ports, cache) 返回 {ports:[{com,selected,online,tcp,identity_state,skip_reason,binding}]}，
EventBuffer.read(after, limit) 返回 {events,ack_seq,gap}，时间均为 UTC ISO 8601，缺失值为 null。
事件信封 session_id,boot_id,seq,ts_utc,com,stage,result,reason_code。seq 从 1 开始，按会话递增。
默认排队 120 秒，跟踪 600 秒且最多 1800 秒。交付变更列表、测试命令与结果、未覆盖项、接线说明。
遇到接口不一致先报告，由集成人裁决。"""
TASKS = {
    "sessions": (
        "tres", "deep",
        "app/domain/diag_sessions.py app/api/diag_router.py tests/test_diag_sessions.py",
        "实现会话状态机、创建/领取/查询/停止、独立认证和审计接口，存储与身份校验可注入。"
        "验证跨节点越权、撤销、离线过期、重复领取及并发互斥。输出 authorize_session 和状态转换接口。"),
    "stream": (
        "tres", "deep",
        "app/domain/diag_events.py app/api/diag_stream.py tests/test_diag_events.py",
        "实现 events 批量接收和读取、stream 的 WSS 发布/订阅，注入 authorize_session 并逐批检查。"
        "验证 Origin、断线补传、seq 去重和缺口、限流与过期关闭。禁止未授权缓存和原文落盘。"),
    "console": (
        "tres", "balanced",
        "web/src/NodeDiagnostics.vue web/src/diagClient.mjs web/tests/diagnostics.test.mjs",
        "实现独立 Vue 组件，输入 nodeId、ports、能力和可注入的请求客户端。"
        "快照、回执对比、跟踪、筛选、停止、到期和旧端降级。用模拟数据覆盖 23 COM4/5、53 COM5。"
        "使用 node --test 验证。不要编辑 App.vue。"),
    "snapshot": (
        "desk", "deep",
        "elsb/diag_snapshot.py elsb/diag_events.py tests/test_diag_snapshot.py",
        "实现 build_snapshot 和 EventBuffer，只读缓存副本，逐口输出识别、选择、TCP、跳过、注册、探测和绑定。"
        "缺失显示未知，15 分钟或 2000 条，快照最多 256 KiB。验证脱敏、并发读写、限长与无设备调用。"),
    "transport": (
        "desk", "deep",
        "registrar/diag_client.py registrar/diag_worker.py tests/test_diag_worker.py",
        "实现独立可关闭 worker。注入受信 HTTPS 客户端、端侧策略和快照事件提供者。"
        "提示去重、独立认证领取、WSS 与 HTTPS 批量降级、取消和断网退避。拒绝重定向及明文，"
        "32 KiB/s、5 MiB 总量，过载丢诊断数据。验证无任务无连接、撤销停传和心跳不阻塞。"),
}


def git(path, *args):
    return subprocess.check_output(["git", "-C", str(path), *args], text=True).strip()


def payloads(trees):
    result = []
    bases = {}
    owned = set()
    for name, (repo, tier, files, prompt) in TASKS.items():
        cwd = (trees / name).resolve(strict=True)
        source = ROOT if repo == "tres" else ENDPOINT
        base = git(cwd, "rev-parse", "HEAD")
        if bases.setdefault(repo, base) != base or owned.intersection(files.split()):
            raise ValueError(f"基线不一致或文件域重复 {name}")
        owned.update(files.split())
        if (git(cwd, "rev-parse", "--show-toplevel") != str(cwd)
                or git(cwd, "branch", "--show-current") != "diag/v1-" + name
                or git(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir")
                != git(source, "rev-parse", "--path-format=absolute", "--git-common-dir")
                or git(cwd, "status", "--porcelain")):
            raise ValueError(f"请核实任务目录、分支和未提交修改 {cwd}")
        result.append(dict(
            title="diag-v1-" + name, agent="cursor", machine="local", strictCwd=True,
            cwd=str(cwd), permission="accept_edits", tier=tier, files=files.split(),
            idempotencyKey=f"diag-v1-{name}-{base}",
            prompt=f"{SCOPE}\n基线 {base}\n文件 {files}\n{prompt}",
            executionPolicy=dict(driver="external", mode="ordinary", boundary="develop",
                                 isolation="shared", acceptance=["code", "test", "evidence"]),
        ))
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trees", type=Path, default=TREES)
    print(json.dumps(payloads(parser.parse_args().trees), ensure_ascii=False, indent=2))
