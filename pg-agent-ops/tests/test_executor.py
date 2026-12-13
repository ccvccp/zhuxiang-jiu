"""Executor 参数白名单 / 结果解析 / 路径防线测试（不触真实子进程）。"""
import json

import pytest

from app import executor_agent as ex

META = {
    "action_name": "测试", "risk": "low", "max_autonomy": "L2",
    "exec_script": "action/clean_pg_log.ps1", "timeout_sec": 60,
    "params_schema": {
        "retention_days": {"type": "int", "required": False, "min": 7, "max": 90},
        "db_name": {"type": "str", "required": True, "enum": ["zhuxiang_db", "postgres"]},
        "index_name": {"type": "str", "required": False, "pattern": "^idx_[a-z0-9_]{1,20}$"},
    },
}


def test_params_ok():
    assert ex.validate_params(META, {"db_name": "zhuxiang_db", "retention_days": 14}) == []


def test_unknown_param_rejected():
    errs = ex.validate_params(META, {"db_name": "postgres", "evil": "x"})
    assert any("未知参数" in e for e in errs)


def test_required_missing():
    errs = ex.validate_params(META, {})
    assert any("db_name" in e for e in errs)


def test_enum_violation():
    errs = ex.validate_params(META, {"db_name": "pg_agent_ops"})
    assert any("白名单" in e for e in errs)


def test_int_range():
    assert ex.validate_params(META, {"db_name": "postgres", "retention_days": 3})
    assert ex.validate_params(META, {"db_name": "postgres", "retention_days": 999})
    assert ex.validate_params(META, {"db_name": "postgres", "retention_days": "14"})


def test_pattern_violation_blocks_injection():
    errs = ex.validate_params(META, {"db_name": "postgres",
                                     "index_name": "idx_x; DROP TABLE users"})
    assert any("格式" in e for e in errs)


def _result_json(**kw):
    base = {"success": True, "message": "ok", "rollback_triggered": False,
            "action_key": "a", "timestamp": "2026-11-24T00:00:00Z"}
    base.update(kw)
    return json.dumps(base)


def test_parse_result_last_line():
    out = "some log line\n" + _result_json()
    r = ex.parse_result(out)
    assert r["success"] is True


def test_parse_result_missing_keys_fail_closed():
    with pytest.raises(ValueError):
        ex.parse_result('{"success": true}')


def test_parse_result_empty():
    with pytest.raises(ValueError):
        ex.parse_result("")


def test_parse_result_non_bool_success():
    with pytest.raises(ValueError):
        ex.parse_result(_result_json(success="yes"))


def test_parse_result_not_json():
    with pytest.raises(json.JSONDecodeError):
        ex.parse_result("plain text only")


def test_script_path_traversal_blocked():
    with pytest.raises(ValueError):
        ex._script_path("..\\..\\windows\\system32\\cmd.exe")


def test_script_path_missing_script():
    with pytest.raises(ValueError):
        ex._script_path(None)