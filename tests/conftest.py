"""pytest 公共 fixture：临时 SQLite + 预置机型/20 token + mock 探测。"""
from __future__ import annotations

import pytest

from app import models  # noqa: F401
from app.db import configure, get_session_factory, init_db
from app.domain.probe import MockProber, set_prober
from app.domain import devicelock
from app.models import Credential, Principal, ProductType
from app.seed import seed_admin, seed_product_types, seed_tokens
from app.security import AuthContext
from app.utils import utcnow

# 单元测试不跑真实 adb 物理闸门（无设备，避免超时拖慢/卡死）
devicelock.physical_gate_enabled = False

# v0.17 起生产 seed.PRODUCT_TYPES=[]；测试仍需要稳定的 5 类机型字典。
_TEST_PRODUCT_TYPES = (
    ("QM102V", "QM102V", True, True, 1, 5555, "QM102V"),
    ("QM10XD", "QM10XD", True, False, 2, 5555, "QM10XD"),
    ("QM108H", "QM108H", False, True, 1, 5555, "QM108H"),
    ("QM102V-Lite", "QM102V Lite", False, False, 1, 5555, "QM102V-Lite"),
    ("BES2800BP", "BES2800BP", False, False, 2, 5555, "BES2800BP"),
)


def _seed_test_product_types(session) -> None:
    for code, name, has_screen, has_led, serial_count, adb_port, pattern in _TEST_PRODUCT_TYPES:
        if session.get(ProductType, code) is None:
            session.add(
                ProductType(
                    type_code=code,
                    display_name=name,
                    has_screen=has_screen,
                    has_led=has_led,
                    serial_count=serial_count,
                    adb_port=adb_port,
                    enabled=True,
                    model_pattern=pattern,
                    created_at=utcnow(),
                )
            )
    session.commit()


class Db:
    def __init__(self, url: str):
        configure(url)
        init_db()
        self.factory = get_session_factory()
        s = self.factory()
        try:
            seed_product_types(s)
            _seed_test_product_types(s)
            self.tokens = seed_tokens(s, count=20)
            admin_pair = seed_admin(s)
            if admin_pair is not None:
                self.tokens.append(admin_pair)
        finally:
            s.close()

    def session(self):
        return self.factory()

    def auth(self, email: str) -> AuthContext:
        s = self.factory()
        try:
            p = s.query(Principal).filter(Principal.email == email).first()
            c = s.query(Credential).filter(Credential.principal_id == p.id).first()
            return AuthContext(principal=p, credential=c, email=p.email, is_admin=p.is_admin)
        finally:
            s.close()

    def token(self, email: str) -> str:
        for e, t in self.tokens:
            if e == email:
                return t
        raise KeyError(email)

    def call(self, email: str, fn, **kwargs):
        """以某人的身份直接调用 MCP 工具函数（真实接口层，跳过 HTTP JSON-RPC）。"""
        from app.security import set_auth

        # v0.18 起申请/注册强制带 agent_info；测试夹具统一注入，避免逐用例改造。
        if fn.__name__ in ("res_apply", "res_device_register") and "agent_info" not in kwargs:
            kwargs["agent_info"] = "pytest-agent/1.0"
        with set_auth(self.auth(email)):
            return fn(**kwargs)


@pytest.fixture
def db(tmp_path):
    url = f"sqlite:///{tmp_path}/test.db"
    return Db(url)


def register_device(db: Db, email: str, dev, position_code: str, owner: str) -> dict:
    """通过真实接口（res_device_probe -> res_device_register）注册一台模拟设备。"""
    from app.mcp.server import res_device_probe, res_device_register

    probe = db.call(
        email,
        res_device_probe,
        ip=dev.ip,
        port=dev.port,
        agent_info="pytest-agent/1.0",
    )
    return db.call(
        email,
        res_device_register,
        form_id=probe["form_id"],
        position_code=position_code,
        owner=owner,
        agent_info="pytest-agent/1.0",
    )


@pytest.fixture(autouse=True)
def mock_prober(monkeypatch):
    """测试统一用模拟设备 HTTP 探测，并显式放行 mock（生产默认关闭）。"""
    from app.config import settings

    set_prober(MockProber())
    monkeypatch.setattr(settings, "probe_backend", "mock")
    monkeypatch.setattr(settings, "allow_mock_probe", True)
    yield


@pytest.fixture(autouse=True)
def skip_register_reach_probe_by_default(monkeypatch, request):
    """默认跳过 register 即时 TCP 探测，避免非路由 IP 超时拖慢全量用例。

    需要真实即时探测的用例加 ``@pytest.mark.register_reach``（见
    ``tests/test_comres_register_reach.py``）。
    """
    if request.node.get_closest_marker("register_reach"):
        return
    monkeypatch.setattr(
        "app.domain.comres._probe_bindings_for_register",
        lambda *a, **k: {"checked": 0, "ok": 0, "failed": [], "by_id": {}},
    )


@pytest.fixture(autouse=True)
def relax_heartbeat_frequency_by_default(monkeypatch, request):
    """默认关闭心跳频率下限，避免同用例内连续 heartbeat 被 429。

    需要测频率限制的用例加 ``@pytest.mark.heartbeat_freq``。
    """
    from app.domain import comres as comres_mod

    comres_mod.reset_heartbeat_frequency_state()
    if request.node.get_closest_marker("heartbeat_freq"):
        return
    monkeypatch.setattr(comres_mod, "check_heartbeat_frequency", lambda *a, **k: None)


@pytest.fixture(autouse=True)
def db_sources_configured_for_tests(monkeypatch):
    """1.2.5 第三批：测试统一注入中性 DB 源，不依赖内网 IP / 部署配置。

    tests/test_db_sources_config.py 的同名场景 fixture 会在本 fixture 之后覆盖为
    「全缺 / 仅文件 / 仅旧变量」等隔离场景。
    """
    from app import db_source
    from app.config import settings

    for key in ("RES_DB_SOURCES", "RES_DB_SOURCES_FILE", "RES_XOS_BASE_URL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(
        settings,
        "db_sources",
        "daily=http://db.example.test/Daily/XOS/;release=http://db.example.test/release/XOS/",
    )
    monkeypatch.setattr(settings, "db_sources_file", "/nonexistent/db_sources.toml")
    monkeypatch.setattr(settings, "xos_base_url", "")
    db_source.clear_sources_cache()
    yield
    db_source.clear_sources_cache()
