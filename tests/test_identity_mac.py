"""占位 MAC 启发式与可用指纹判定（0.54.27）。"""
from __future__ import annotations

from app.domain.identity import is_placeholder_mac, is_usable_mac, mac_match_key


def test_mac_match_key_normalizes():
    assert mac_match_key("A0:AC:78:A0:D6:C6") == "a0ac78a0d6c6"
    assert mac_match_key("a0-ac-78-a0-d6-c6") == "a0ac78a0d6c6"
    assert mac_match_key("  a0ac78a0d6c6  ") == "a0ac78a0d6c6"
    assert mac_match_key("") is None
    assert mac_match_key(None) is None
    assert mac_match_key("not-a-mac") is None


def test_placeholder_factory_eth0():
    """本 bug 工厂占位：denylist + ≥5 字节 step±1。"""
    assert is_placeholder_mac("04:a1:a2:a3:a4:a5") is True
    assert is_usable_mac("04:a1:a2:a3:a4:a5") is False


def test_placeholder_all_zero_all_f_same_arith():
    assert is_placeholder_mac("00:00:00:00:00:00") is True
    assert is_placeholder_mac("ff:ff:ff:ff:ff:ff") is True
    assert is_placeholder_mac("11:11:11:11:11:11") is True
    assert is_placeholder_mac("aa:aa:aa:aa:aa:aa") is True
    assert is_placeholder_mac("00:11:22:33:44:55") is True  # 六字节等差
    assert is_usable_mac("00:11:22:33:44:55") is False


def test_real_mac_and_fe_local_admin_not_placeholder():
    assert is_placeholder_mac("8c:87:d0:17:a0:d8") is False
    assert is_usable_mac("8c:87:d0:17:a0:d8") is True
    # fe: 本地管理位不得单独判占位（v0.28.2 / esl2）
    assert is_placeholder_mac("fe:47:b5:cd:b5:0d") is False
    assert is_usable_mac("fe:47:b5:cd:b5:0d") is True


def test_invalid_mac_not_placeholder_not_usable():
    assert is_placeholder_mac("not-a-mac") is False
    assert is_usable_mac("not-a-mac") is False
    assert is_usable_mac("") is False
    assert is_usable_mac(None) is False
