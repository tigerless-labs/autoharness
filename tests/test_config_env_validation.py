"""Verify _int_env warns on invalid values and _bool_env restricts to 0/1."""
import os
import warnings
from unittest.mock import patch


def test_int_env_warns_on_invalid():
    # Reload to pick up patched env
    from autoharness import config as cfg
    with patch.dict(os.environ, {"AUTOHARNESS_TEST_INT": "abc"}):
        with warnings.catch_warnings(record=True) as w:
            warnings.simplefilter("always")
            result = cfg._int_env("AUTOHARNESS_TEST_INT", 42)
            assert result == 42
            assert len(w) == 1
            assert "not a valid integer" in str(w[0].message)


def test_int_env_silent_on_missing():
    from autoharness import config as cfg
    with patch.dict(os.environ, {}, clear=True):
        with warnings.catch_warnings(record=True) as w:
            warnings.simplefilter("always")
            result = cfg._int_env("AUTOHARNESS_NONEXISTENT_XYZ", 99)
            assert result == 99
            assert len(w) == 0


def test_bool_env_warns_on_non_binary():
    from autoharness import config as cfg
    with patch.dict(os.environ, {"AUTOHARNESS_TEST_BOOL": "2"}):
        with warnings.catch_warnings(record=True) as w:
            warnings.simplefilter("always")
            result = cfg._bool_env("AUTOHARNESS_TEST_BOOL", False)
            assert result is False
            assert len(w) == 1
            assert "should be 0 or 1" in str(w[0].message)

    with patch.dict(os.environ, {"AUTOHARNESS_TEST_BOOL": "-1"}):
        with warnings.catch_warnings(record=True) as w:
            warnings.simplefilter("always")
            result = cfg._bool_env("AUTOHARNESS_TEST_BOOL", True)
            assert result is True
            assert len(w) == 1
            assert "using default 1" in str(w[0].message)


def test_bool_env_accepts_0_and_1():
    from autoharness import config as cfg
    with patch.dict(os.environ, {"AUTOHARNESS_TEST_B1": "1", "AUTOHARNESS_TEST_B0": "0"}):
        with warnings.catch_warnings(record=True) as w:
            warnings.simplefilter("always")
            assert cfg._bool_env("AUTOHARNESS_TEST_B1", False) is True
            assert cfg._bool_env("AUTOHARNESS_TEST_B0", True) is False
            assert len(w) == 0


def test_child_isolation_uses_bool_env_validation():
    import importlib

    from autoharness import config as cfg
    try:
        with patch.dict(os.environ, {"AUTOHARNESS_CHILD_ISOLATION": "2"}):
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                importlib.reload(cfg)
        assert cfg.CHILD_ISOLATION is False
        assert any("AUTOHARNESS_CHILD_ISOLATION=2 should be 0 or 1" in str(item.message)
                   for item in caught)
    finally:
        importlib.reload(cfg)


def test_int_env_rejects_values_below_minimum():
    from autoharness import config as cfg
    with patch.dict(os.environ, {"AUTOHARNESS_TEST_MIN": "-3"}):
        with warnings.catch_warnings(record=True) as w:
            warnings.simplefilter("always")
            assert cfg._int_env("AUTOHARNESS_TEST_MIN", 50, minimum=1) == 50
            assert len(w) == 1
            assert "below the minimum 1" in str(w[0].message)


def test_int_env_accepts_value_at_minimum():
    from autoharness import config as cfg
    with patch.dict(os.environ, {"AUTOHARNESS_TEST_MIN": "0"}):
        with warnings.catch_warnings(record=True) as w:
            warnings.simplefilter("always")
            assert cfg._int_env("AUTOHARNESS_TEST_MIN", 5, minimum=0) == 0
            assert len(w) == 0


def test_string_env_trims_values_and_rejects_explicit_blank():
    from autoharness import config as cfg
    with patch.dict(os.environ, {"AUTOHARNESS_TEST_MODEL": "  sonnet  "}):
        assert cfg._str_env("AUTOHARNESS_TEST_MODEL") == "sonnet"
    with patch.dict(os.environ, {"AUTOHARNESS_TEST_MODEL": "   "}):
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            assert cfg._str_env("AUTOHARNESS_TEST_MODEL") is None
        assert any("AUTOHARNESS_TEST_MODEL is empty" in str(item.message) for item in caught)


def test_negative_reflect_cadence_does_not_trigger_every_turn(tmp_path):
    import importlib

    from autoharness import config as cfg
    from autoharness.hook import on_stop
    with patch.dict(os.environ, {"AUTOHARNESS_REFLECT_EVERY_N": "-1"}):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            importlib.reload(cfg)
    try:
        assert cfg.REFLECT_EVERY_N == 50
        assert on_stop.on_stop({"session_id": "s1"}, root=tmp_path)["triggered"] is False
    finally:
        importlib.reload(cfg)


def test_invalid_min_flush_falls_back_to_one():
    import importlib

    from autoharness import config as cfg
    try:
        with patch.dict(os.environ, {"AUTOHARNESS_MIN_FLUSH_N": "0"}):
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                importlib.reload(cfg)
        assert cfg.MIN_FLUSH_N == 1
        assert any("AUTOHARNESS_MIN_FLUSH_N=0 is below the minimum 1" in str(item.message)
                   for item in caught)
    finally:
        importlib.reload(cfg)


def _curator_launches(tmp_path, raw, stops):
    import importlib

    from autoharness import config as cfg
    from autoharness.hook import dispatch
    from autoharness.lib import layer
    roots = {layer.GLOBAL: tmp_path / "g", layer.PROJECT: tmp_path / "p"}
    fired = []
    try:
        with patch.dict(os.environ, {"AUTOHARNESS_CONSOLIDATE_EVERY_N": raw}):
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                importlib.reload(cfg)
            for _ in range(stops):
                verdict = dispatch.dispatch({"hook_event_name": "Stop", "session_id": "s1"},
                                            roots=roots, reflect=lambda *a: None,
                                            consolidate=lambda run_id, r: fired.append(run_id))
                assert "error" not in verdict
        return cfg.CONSOLIDATE_EVERY_N, fired, [str(item.message) for item in caught]
    finally:
        importlib.reload(cfg)


def test_negative_consolidate_cadence_does_not_curate_every_turn(tmp_path, monkeypatch):
    monkeypatch.delenv("AUTOHARNESS_CHILD_SESSION", raising=False)
    value, fired, messages = _curator_launches(tmp_path, "-1", 3)
    assert value == 250
    assert fired == []
    assert any("AUTOHARNESS_CONSOLIDATE_EVERY_N=-1 is below the minimum 0" in m for m in messages)


def test_zero_consolidate_cadence_still_disables_the_curator(tmp_path, monkeypatch):
    monkeypatch.delenv("AUTOHARNESS_CHILD_SESSION", raising=False)
    value, fired, messages = _curator_launches(tmp_path, "0", 6)
    assert value == 0
    assert fired == []
    assert messages == []


def test_positive_consolidate_cadence_launches_every_nth_stop(tmp_path, monkeypatch):
    monkeypatch.delenv("AUTOHARNESS_CHILD_SESSION", raising=False)
    value, fired, messages = _curator_launches(tmp_path, "2", 6)
    assert value == 2
    assert fired == ["s1-c2", "s1-c4", "s1-c6"]
    assert messages == []
