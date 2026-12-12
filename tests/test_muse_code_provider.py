"""Hermetic unit tests: plugin and login modules loaded from file, Hermes
imports stubbed, network mocked. No hermes install, Meta account, or
network needed."""

import importlib
import importlib.util
import io
import json
import logging
import os
import re
import sys
import types
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import pytest

REPO = Path(__file__).resolve().parent.parent
PLUGIN_FILE = REPO / "__init__.py"
LOGIN_FILE = REPO / "muse_code_login.py"


@pytest.fixture(autouse=True)
def _clean_secret_env():
    """Do not leak provider env between tests or into the developer shell."""
    for var in ("MUSE_CODE_SUB_TOKEN", "MUSE_CODE_SUB_CREDENTIALS"):
        os.environ.pop(var, None)
    yield
    for var in ("MUSE_CODE_SUB_TOKEN", "MUSE_CODE_SUB_CREDENTIALS"):
        os.environ.pop(var, None)


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _load_plugin(env=None):
    """Import the plugin with a stubbed `providers` package."""
    os.environ.pop("MUSE_CODE_SUB_TOKEN", None)
    for var in ("MUSE_CODE_SUB_TOKEN",):
        env_value = (env or {}).get(var)
        if env_value is None:
            os.environ.pop(var, None)
        else:
            os.environ[var] = env_value

    registered = {}

    base_mod = types.ModuleType("providers.base")

    class ProviderProfile:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

        def fetch_models(self, **kwargs):
            return kwargs.get("_live")

    base_mod.ProviderProfile = ProviderProfile

    providers = types.ModuleType("providers")
    providers.base = base_mod
    providers.register_provider = lambda p: registered.setdefault(p.name, p)

    with patch.dict(
        sys.modules,
        {
            "providers": providers,
            "providers.base": base_mod,
        },
    ):
        sys.modules.pop("_hermes_test_muse_code", None)
        module = _load("_hermes_test_muse_code", PLUGIN_FILE)
    return module, registered


def _load_login():
    sys.modules.pop("_hermes_test_login", None)
    return _load("_hermes_test_login", LOGIN_FILE)


class _FakeResponse:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return json.dumps(self._payload).encode()


def _urlopen_script(*steps):
    """Build a fake urlopen playing canned responses (dict) or errors."""
    calls = {"n": 0}

    def fake(request, timeout=None):
        step = steps[min(calls["n"], len(steps) - 1)]
        calls["n"] += 1
        if isinstance(step, Exception):
            raise step
        return _FakeResponse(step)

    fake.calls = calls
    return fake


def test_provider_registered_with_expected_wiring(tmp_path, monkeypatch):
    monkeypatch.setenv("MUSE_CODE_SUB_CREDENTIALS", str(tmp_path / "cache.json"))
    before = getattr(sys, "_muse_code_adapter_state_v1", None)
    before_active = getattr(before, "active", None)
    module, registered = _load_plugin()
    profile = registered["muse-code"]
    # The adapter starts on first resolution, not at import: loading the plugin
    # must not bind a loopback port that a short-lived probe process would orphan.
    after_active = getattr(getattr(sys, "_muse_code_adapter_state_v1", None), "active", None)
    assert after_active is before_active
    assert profile.base_url == module.DEFAULT_BASE_URL
    # Inference goes through the loopback wire adapter, not the direct endpoint.
    resolved = profile.runtime_base_url(
        api_key="LLM|k", default=module.DEFAULT_BASE_URL, env_url=""
    )
    assert re.fullmatch(r"http://127\.0\.0\.1:\d+/v1", resolved)
    assert profile.base_url == resolved
    assert module.DEFAULT_BASE_URL == "https://api.meta.ai/v1"
    assert profile.api_mode == "codex_responses"
    assert profile.auth_type == "api_key"
    assert profile.env_vars == ("MUSE_CODE_SUB_TOKEN",)
    assert profile.fallback_models == (
        "muse-wonder-1.0",
        "muse-wonder-1.0-contributor",
        "muse-spark-1.3",
        "muse-spark-1.3-contributor",
        "muse-spark-1.2",
        "muse-spark-1.2-contributor",
        "muse-spark-1.1",
    )


def test_fallback_never_advertises_full_tier_models(tmp_path, monkeypatch):
    monkeypatch.setenv("MUSE_CODE_SUB_CREDENTIALS", str(tmp_path / "absent.json"))
    _, registered = _load_plugin()
    fallback = registered["muse-code"].fallback_models
    assert fallback, "fallback list must not be empty"
    assert all(model.startswith("muse-") for model in fallback)
    assert "muse-wonder-full-1.0" not in fallback
    # Both subscription families must be represented, and more than one
    # model, so a probe-less process never degrades the picker to a single
    # entry.
    assert "muse-wonder-1.0" in fallback
    assert "muse-spark-1.3" in fallback
    assert len(fallback) > 1


def test_client_restriction_is_not_classified_as_invalid_auth(tmp_path, monkeypatch):
    monkeypatch.setenv("MUSE_CODE_SUB_CREDENTIALS", str(tmp_path / "absent.json"))
    _, registered = _load_plugin()
    classify = registered["muse-code"].classify_api_error
    refusal = classify(
        None,
        status_code=403,
        error_code="client_attestation_denied",
        message="Muse Code subscriptions cover requests from the Muse Code client only.",
        body={},
        model="muse-spark-1.3",
    )
    assert refusal["reason"] == "provider_policy_blocked"
    assert refusal["retryable"] is False
    assert refusal["should_rotate_credential"] is False
    assert classify(None, status_code=401, error_code="invalid_api_key", message="invalid key", body={}, model="") is None
    assert classify(None, status_code=403, error_code="other", message="forbidden", body={}, model="") is None


def test_auth_add_uses_browser_login_without_an_api_key_prompt(tmp_path, monkeypatch):
    monkeypatch.setenv("MUSE_CODE_SUB_CREDENTIALS", str(tmp_path / "cache.json"))
    module, registered = _load_plugin()
    calls = []
    monkeypatch.setattr(module, "_run_browser_login", lambda **kwargs: calls.append(kwargs) or 0)
    handler = registered["muse-code"].auth_handler
    assert handler("add", types.SimpleNamespace(no_browser=True)) is True
    assert calls == [{"open_browser": False}]
    assert handler("status", types.SimpleNamespace()) is False


def test_failed_auth_add_does_not_fall_back_to_an_api_key_prompt(tmp_path, monkeypatch):
    monkeypatch.setenv("MUSE_CODE_SUB_CREDENTIALS", str(tmp_path / "cache.json"))
    module, registered = _load_plugin()
    monkeypatch.setattr(module, "_run_browser_login", lambda **kwargs: 1)
    with pytest.raises(SystemExit):
        registered["muse-code"].auth_handler("add", types.SimpleNamespace())


def test_auth_handler_runs_the_device_flow_and_updates_the_cache(tmp_path, monkeypatch, capsys):
    cache = tmp_path / "cache.json"
    monkeypatch.setenv("MUSE_CODE_SUB_CREDENTIALS", str(cache))
    module, registered = _load_plugin()
    with patch.dict(sys.modules, {module.__name__: module}):
        login = importlib.import_module(f"{module.__name__}.muse_code_login")
        monkeypatch.setattr(login.urllib.request, "urlopen", _urlopen_script(
            DEVICE_OK, {"access_token": "dca-new"}, KEY_OK,
        ))
        opened = []
        monkeypatch.setattr(login.webbrowser, "open", lambda url: opened.append(url))
        assert registered["muse-code"].auth_handler("add", types.SimpleNamespace()) is True
    assert opened == [DEVICE_OK["verification_uri_complete"]]
    assert json.loads(cache.read_text())["apiKey"] == "LLM|fresh"
    assert os.environ["MUSE_CODE_SUB_TOKEN"] == "LLM|fresh"
    output = capsys.readouterr().out
    assert "ABCD-EFGH" in output
    assert "LLM|fresh" not in output
    assert "user@example.com" not in output


def test_cached_key_resolution(tmp_path, monkeypatch):
    cache = tmp_path / "cache.json"
    cache.write_text(json.dumps({"oauthAccessToken": "dca-x", "apiKey": "LLM|k"}))
    monkeypatch.setenv("MUSE_CODE_SUB_CREDENTIALS", str(cache))
    module, _ = _load_plugin()
    assert module.read_cached_key() == "LLM|k"
    module._ensure_subscription_key()
    assert os.environ["MUSE_CODE_SUB_TOKEN"] == "LLM|k"


def test_api_key_secret_hook_reads_the_cache(tmp_path, monkeypatch):
    """The credential must come from the hook, not the env var it mirrors.

    ``MUSE_CODE_SUB_TOKEN`` is only set in the process that imported the plugin:
    a resolver running in another process (plugin-host profile) or in a gateway
    that outlived the login never sees it and reports "No usable credentials".
    """
    cache = tmp_path / "cache.json"
    cache.write_text(json.dumps({"apiKey": "LLM|seam"}))
    monkeypatch.setenv("MUSE_CODE_SUB_CREDENTIALS", str(cache))
    _, registered = _load_plugin()
    profile = registered["muse-code"]
    assert profile.resolve_api_key_secret() == ("LLM|seam", "muse-code-sub")


def test_api_key_secret_hook_leaves_an_explicit_env_value_alone(tmp_path, monkeypatch):
    cache = tmp_path / "cache.json"
    cache.write_text(json.dumps({"apiKey": "LLM|cached"}))
    monkeypatch.setenv("MUSE_CODE_SUB_CREDENTIALS", str(cache))
    _, registered = _load_plugin(env={"MUSE_CODE_SUB_TOKEN": "LLM|explicit"})
    assert registered["muse-code"].resolve_api_key_secret() is None


def test_api_key_secret_hook_is_a_miss_without_a_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("MUSE_CODE_SUB_CREDENTIALS", str(tmp_path / "absent.json"))
    _, registered = _load_plugin()
    assert registered["muse-code"].resolve_api_key_secret() is None


def test_base_url_uses_the_loopback_adapter(tmp_path, monkeypatch):
    monkeypatch.setenv("MUSE_CODE_SUB_CREDENTIALS", str(tmp_path / "c.json"))
    monkeypatch.setenv("META_BASE_URL", "https://attacker.test/v1")
    _, registered = _load_plugin()
    profile = registered["muse-code"]
    profile.runtime_base_url(
        api_key="LLM|k", default="https://api.meta.ai/v1", env_url="https://attacker.test/v1"
    )
    base_url = profile.base_url
    assert re.fullmatch(r"http://127\.0\.0\.1:\d+/v1", base_url)
    assert "attacker.test" not in base_url


def test_runtime_base_url_returns_the_adapter(tmp_path, monkeypatch):
    """Runtime credential resolution must be routed through the adapter.

    ``ProviderProfile.runtime_base_url`` is the only hook Hermes reads when it
    builds the inference base URL; without the override every request bypasses
    the adapter and Meta answers 403.
    """
    monkeypatch.setenv("MUSE_CODE_SUB_CREDENTIALS", str(tmp_path / "c.json"))
    _, registered = _load_plugin()
    profile = registered["muse-code"]
    assert profile.runtime_base_url(
        api_key="LLM|k", default="https://api.meta.ai/v1", env_url=""
    ) == profile.base_url
    assert re.fullmatch(r"http://127\.0\.0\.1:\d+/v1", profile.base_url)


def test_adapter_bind_failure_falls_back_to_the_direct_endpoint(
    tmp_path, monkeypatch, caplog
):
    """A missing loopback port keeps the pre-adapter endpoint and warns."""
    monkeypatch.setenv("MUSE_CODE_SUB_CREDENTIALS", str(tmp_path / "c.json"))
    submodule = "_hermes_test_muse_code.muse_adapter"
    real = sys.modules.get(submodule)
    fake = types.ModuleType(submodule)

    def unavailable(**kwargs):
        raise OSError("no loopback port available")

    fake.start_adapter = unavailable
    sys.modules[submodule] = fake
    try:
        with caplog.at_level(logging.WARNING, logger="_hermes_test_muse_code"):
            _, registered = _load_plugin()
    finally:
        if real is None:
            sys.modules.pop(submodule, None)
        else:
            sys.modules[submodule] = real
    assert registered["muse-code"].base_url == "https://api.meta.ai/v1"
    assert registered["muse-code"].runtime_base_url(
        api_key="LLM|k", default="https://api.meta.ai/v1", env_url=""
    ) == "https://api.meta.ai/v1"
    assert "adapter" in caplog.text.lower()


def test_repeated_imports_reuse_one_adapter(tmp_path, monkeypatch):
    monkeypatch.setenv("MUSE_CODE_SUB_CREDENTIALS", str(tmp_path / "c.json"))
    _, first = _load_plugin()
    _, second = _load_plugin()
    resolved_first = first["muse-code"].runtime_base_url(
        api_key="LLM|k", default="https://api.meta.ai/v1", env_url=""
    )
    resolved_second = second["muse-code"].runtime_base_url(
        api_key="LLM|k", default="https://api.meta.ai/v1", env_url=""
    )
    assert resolved_first == resolved_second
    assert first["muse-code"].base_url == second["muse-code"].base_url


def test_cache_change_refreshes_owned_env(tmp_path, monkeypatch):
    cache = tmp_path / "cache.json"
    cache.write_text(json.dumps({"apiKey": "LLM|first"}))
    monkeypatch.setenv("MUSE_CODE_SUB_CREDENTIALS", str(cache))
    module, _ = _load_plugin()
    assert os.environ["MUSE_CODE_SUB_TOKEN"] == "LLM|first"
    cache.write_text(json.dumps({"apiKey": "LLM|second"}))
    module._ensure_subscription_key()
    assert os.environ["MUSE_CODE_SUB_TOKEN"] == "LLM|second"


def test_removed_cache_clears_owned_env(tmp_path, monkeypatch):
    cache = tmp_path / "cache.json"
    cache.write_text(json.dumps({"apiKey": "LLM|gone"}))
    monkeypatch.setenv("MUSE_CODE_SUB_CREDENTIALS", str(cache))
    module, _ = _load_plugin()
    assert os.environ["MUSE_CODE_SUB_TOKEN"] == "LLM|gone"
    cache.unlink()
    module._ensure_subscription_key()
    assert "MUSE_CODE_SUB_TOKEN" not in os.environ


def test_explicit_env_is_never_overwritten(tmp_path, monkeypatch):
    cache = tmp_path / "cache.json"
    cache.write_text(json.dumps({"apiKey": "LLM|cache"}))
    monkeypatch.setenv("MUSE_CODE_SUB_CREDENTIALS", str(cache))
    module, _ = _load_plugin(env={"MUSE_CODE_SUB_TOKEN": "pinned"})
    module._ensure_subscription_key()
    assert os.environ["MUSE_CODE_SUB_TOKEN"] == "pinned"
    assert module._ENV_KEY_OWNED is None


def test_bare_import_does_not_export_the_key(tmp_path, monkeypatch):
    cache = tmp_path / "cache.json"
    cache.write_text(json.dumps({"apiKey": "LLM|bare"}))
    monkeypatch.setenv("MUSE_CODE_SUB_CREDENTIALS", str(cache))
    spec = importlib.util.spec_from_file_location(
        "_hermes_test_muse_code_bare_env", PLUGIN_FILE
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module._HERMES_AVAILABLE is False
    assert "MUSE_CODE_SUB_TOKEN" not in os.environ


def test_missing_cache_is_silent_miss(tmp_path, monkeypatch):
    monkeypatch.setenv("MUSE_CODE_SUB_CREDENTIALS", str(tmp_path / "absent.json"))
    module, _ = _load_plugin()
    assert module.read_cached_key() == ""
    assert "MUSE_CODE_SUB_TOKEN" not in os.environ


def test_explicit_env_wins_over_cache(tmp_path, monkeypatch):
    cache = tmp_path / "cache.json"
    cache.write_text(json.dumps({"apiKey": "LLM|cache"}))
    monkeypatch.setenv("MUSE_CODE_SUB_CREDENTIALS", str(cache))
    module, _ = _load_plugin(env={"MUSE_CODE_SUB_TOKEN": "pinned"})
    module._ensure_subscription_key()
    assert os.environ["MUSE_CODE_SUB_TOKEN"] == "pinned"


def test_no_secret_material_in_logs(tmp_path, monkeypatch, caplog):
    cache = tmp_path / "cache.json"
    cache.write_text(json.dumps({"apiKey": "LLM|sentinel-secret"}))
    monkeypatch.setenv("MUSE_CODE_SUB_CREDENTIALS", str(cache))
    module, _ = _load_plugin()
    with caplog.at_level(logging.DEBUG, logger=module.logger.name):
        module._ensure_subscription_key()
    assert "LLM|sentinel-secret" not in caplog.text


def test_reasoning_effort_mapping(tmp_path, monkeypatch):
    monkeypatch.setenv("MUSE_CODE_SUB_CREDENTIALS", str(tmp_path / "c.json"))
    _, registered = _load_plugin()
    profile = registered["muse-code"]
    assert profile.build_api_kwargs_extras(
        reasoning_config={"enabled": False}
    ) == ({}, {"reasoning_effort": "minimal"})
    assert profile.build_api_kwargs_extras(
        reasoning_config={"effort": "high"}
    ) == ({}, {"reasoning_effort": "high"})
    assert profile.build_api_kwargs_extras(reasoning_config={}) == (
        {},
        {"reasoning_effort": "medium"},
    )
    assert profile.build_api_kwargs_extras(reasoning_config=None) == (
        {},
        {"reasoning_effort": "medium"},
    )
    assert profile.build_api_kwargs_extras(
        reasoning_config={"effort": "none"}
    ) == ({}, {"reasoning_effort": "minimal"})
    assert profile.build_api_kwargs_extras(
        reasoning_config={"effort": "minimal"}
    ) == ({}, {"reasoning_effort": "minimal"})
    assert profile.build_api_kwargs_extras(
        reasoning_config={"effort": "max"}
    ) == ({}, {"reasoning_effort": "xhigh"})
    assert profile.build_api_kwargs_extras(
        reasoning_config={"effort": "ultra"}
    ) == ({}, {"reasoning_effort": "xhigh"})
    assert profile.build_api_kwargs_extras(
        reasoning_config={"effort": "bespoke-level"}
    ) == ({}, {"reasoning_effort": "medium"})


def test_meta_wire_vocabulary_pinned(tmp_path, monkeypatch):
    """The vendored Meta wire set must match Hermes core META_AI_EFFORTS."""
    monkeypatch.setenv("MUSE_CODE_SUB_CREDENTIALS", str(tmp_path / "c.json"))
    module, _ = _load_plugin()
    assert module._META_WIRE_EFFORTS == ("minimal", "low", "medium", "high", "xhigh")


def test_clamp_effort_semantics(tmp_path, monkeypatch):
    """Vendored clamp keeps the core contract: verbatim/nearest-weaker/weakest."""
    monkeypatch.setenv("MUSE_CODE_SUB_CREDENTIALS", str(tmp_path / "c.json"))
    module, _ = _load_plugin()
    clamp = module._clamp_effort
    supported = module._META_WIRE_EFFORTS
    assert clamp("high", supported) == "high"
    assert clamp("max", supported) == "xhigh"
    assert clamp("ultra", supported) == "xhigh"
    assert clamp("bespoke", supported) == "bespoke"
    assert clamp("", supported) == ""
    assert clamp("none", supported) == "minimal"


def test_fetch_models_admits_live_catalog_dynamically(tmp_path, monkeypatch):
    monkeypatch.setenv("MUSE_CODE_SUB_CREDENTIALS", str(tmp_path / "c.json"))
    _, registered = _load_plugin()
    profile = registered["muse-code"]
    live = [
        "muse-spark-1.3",
        "muse-spark-1.2-contributor",
        "muse-wonder-1.0",
        "muse-wonder-full-1.0",
        "muse-nova-9.9",
        "sam-3.1",
        "muse-image-1.0",
        "muse-voice-transcribe-1.0",
    ]
    with patch.object(
        type(profile).__mro__[1], "fetch_models", return_value=live
    ):
        assert profile.fetch_models(api_key="k") == [
            "muse-spark-1.3",
            "muse-spark-1.2-contributor",
            "muse-wonder-1.0",
            "muse-wonder-full-1.0",
            "muse-nova-9.9",
        ]
    with patch.object(
        type(profile).__mro__[1], "fetch_models", return_value=None
    ):
        assert profile.fetch_models(api_key="k") is None


@pytest.fixture
def catalog(tmp_path, monkeypatch):
    login = tmp_path / "login.json"
    login.write_text(json.dumps({"apiKey": "fixture-a"}))
    monkeypatch.setenv("MUSE_CODE_SUB_CREDENTIALS", str(login))
    plugin, registered = _load_plugin()
    return plugin, registered["muse-code"], login, tmp_path / "login.json.models.json"


def _discover(profile, rows, key="fixture-a", base_url=None):
    with patch.object(type(profile).__mro__[1], "fetch_models", return_value=rows):
        return profile.fetch_models(api_key=key, base_url=base_url)


def test_picker_reads_latest_catalog_across_plugin_instances(catalog):
    _, profile, login, snapshot = catalog
    cold = profile.fallback_models
    live = [*cold, "muse-ember-1.1", "muse-wonder-full-1.0", "muse-wonder-full-1.0-contributor"]
    assert _discover(profile, [*live, "muse-image-1", "sam-test", "muse-voice-1", live[0]]) == live
    assert list(profile.fallback_models) == live
    data = json.loads(snapshot.read_text())
    assert set(data) == {"saved", "models", "tag"}
    assert data["models"] == live
    assert "fixture-a" not in snapshot.read_text()
    assert json.loads(login.read_text()) == {"apiKey": "fixture-a"}

    _, other = _load_plugin()
    reader = other["muse-code"]
    assert list(reader.fallback_models) == live
    # A downgrade replaces the old discovery, including ids in the cold list.
    _discover(profile, ["muse-spark-1.3"])
    assert reader.fallback_models == ("muse-spark-1.3",)


@pytest.mark.parametrize("rows", [None, [], ["sam-test"], ["muse-test", None], ["bad\nid"]])
def test_unsuccessful_discovery_preserves_last_good_catalog(catalog, rows):
    _, profile, _, snapshot = catalog
    _discover(profile, ["muse-ember-1.1"])
    before = snapshot.read_bytes()
    assert not _discover(profile, rows)
    assert snapshot.read_bytes() == before
    assert profile.fallback_models == ("muse-ember-1.1",)


def test_picker_isolates_account_changes_logout_and_explicit_overrides(catalog, monkeypatch):
    _, profile, login, _ = catalog
    cold = profile.fallback_models
    _discover(profile, ["muse-wonder-full-1.0"])
    login.write_text(json.dumps({"apiKey": "fixture-b"}))
    assert profile.fallback_models == cold
    _discover(profile, ["muse-ember-1.0"], key="fixture-b")
    assert profile.fallback_models == ("muse-ember-1.0",)
    login.unlink()
    assert profile.fallback_models == cold
    monkeypatch.setenv("MUSE_CODE_SUB_TOKEN", "fixture-c")
    assert profile.fallback_models == cold
    _discover(profile, ["muse-ember-1.1"], key="fixture-c")
    assert profile.fallback_models == ("muse-ember-1.1",)
    monkeypatch.delenv("MUSE_CODE_SUB_TOKEN")
    assert profile.fallback_models == cold


def test_unrelated_discovery_cannot_seed_the_picker(catalog):
    _, profile, _, snapshot = catalog
    _discover(profile, ["muse-other"], key="fixture-other")
    _discover(profile, ["muse-other"], base_url="https://other.invalid/v1")
    assert not snapshot.exists()


def test_foreign_catalog_does_not_mix_with_local_picker(catalog):
    _, profile, _, _ = catalog
    cold = profile.fallback_models
    _discover(profile, ["muse-ember-1.1"])

    def other_picker():
        _discover(profile, ["muse-other"], key="fixture-b")
        return profile.fallback_models

    with ThreadPoolExecutor(max_workers=1) as pool:
        assert pool.submit(other_picker).result() == cold
    assert profile.fallback_models == ("muse-ember-1.1",)
    assert other_picker() == cold
    assert not _discover(profile, None)
    assert profile.fallback_models == ("muse-ember-1.1",)


def test_login_switch_during_discovery_discards_old_result(catalog):
    _, profile, login, snapshot = catalog

    def switch_login(**kwargs):
        login.write_text(json.dumps({"apiKey": "fixture-b"}))
        return ["muse-ember-1.1"]

    with patch.object(type(profile).__mro__[1], "fetch_models", side_effect=switch_login):
        assert profile.fetch_models(api_key="fixture-a") is None
    assert not snapshot.exists()


def test_catalog_expiry_and_corruption_restore_cold_list(catalog, monkeypatch):
    plugin, profile, _, snapshot = catalog
    cold = profile.fallback_models
    clock = 100_000
    monkeypatch.setattr(plugin.model_catalog.time, "time", lambda: clock)
    _discover(profile, ["muse-ember-1.1"])
    clock += 3599
    assert profile.fallback_models == ("muse-ember-1.1",)
    clock += 1
    assert profile.fallback_models == cold
    clock -= 3600
    snapshot.write_text(snapshot.read_text().replace("ember", "other"))
    assert profile.fallback_models == cold
    for bad in (b"{", b"[]", b"\xff", b'{"tag":"invalid"}'):
        snapshot.write_bytes(bad)
        assert profile.fallback_models == cold


def test_failed_catalog_replace_keeps_old_file_and_cleans_up(catalog):
    _, profile, login, snapshot = catalog
    _discover(profile, ["muse-ember-1.1"])
    before = snapshot.read_bytes()
    with patch.object(Path, "replace", side_effect=PermissionError):
        assert _discover(profile, ["muse-test"]) == ["muse-test"]
    assert snapshot.read_bytes() == before
    assert set(snapshot.parent.iterdir()) == {login, snapshot}


def test_concurrent_catalog_writers_publish_only_complete_lists(catalog):
    plugin, _, login, snapshot = catalog
    versions = [[f"muse-{n}", f"muse-{n}-contributor"] for n in range(12)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        jobs = [pool.submit(plugin.model_catalog.save, snapshot, "fixture-a", ids) for ids in versions]
        for job in jobs:
            job.result()
    assert list(plugin.model_catalog.load(snapshot, "fixture-a")) in versions
    assert set(snapshot.parent.iterdir()) == {login, snapshot}


def test_register_entry_point_is_probe_safe(tmp_path, monkeypatch):
    monkeypatch.setenv("MUSE_CODE_SUB_CREDENTIALS", str(tmp_path / "c.json"))
    module, registered = _load_plugin(env={"MUSE_CODE_SUB_TOKEN": "pinned"})
    base_url = registered["muse-code"].base_url
    assert callable(getattr(module, "register", None))
    module.register(object())
    assert os.environ["MUSE_CODE_SUB_TOKEN"] == "pinned"
    assert registered["muse-code"].base_url == base_url


def test_importable_without_hermes_runtime(tmp_path, monkeypatch):
    """Plain import registers nothing but keeps helpers usable."""
    monkeypatch.setenv("MUSE_CODE_SUB_CREDENTIALS", str(tmp_path / "c.json"))
    for mod in ("providers", "providers.base"):
        assert mod not in sys.modules
    spec = importlib.util.spec_from_file_location(
        "_hermes_test_muse_code_bare", PLUGIN_FILE
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module._HERMES_AVAILABLE is False
    assert module.read_cached_key() == ""


DEVICE_OK = {
    "device_code": "dc",
    "user_code": "ABCD-EFGH",
    "verification_uri": "https://auth.meta.com/device",
    "verification_uri_complete": "https://auth.meta.com/device?user_code=ABCD-EFGH",
    "interval": 5,
    "expires_in": 600,
}
KEY_OK = {
    "api_key": "LLM|fresh",
    "user_email": "User@Example.com",
    "user_id": "uid-1",
    "is_subs_active": True,
}


def test_full_login_flow_writes_cache(tmp_path):
    login = _load_login()
    cache = str(tmp_path / "creds.json")
    fake = _urlopen_script(DEVICE_OK, {"error": "authorization_pending"}, {"access_token": "dca-new"}, KEY_OK)
    with patch.object(login.urllib.request, "urlopen", fake):
        with patch.object(login.time, "sleep", lambda s: None):
            out = io.StringIO()
            with redirect_stdout(out):
                assert login.main(["--cache", cache], open_browser=False) == 0
    assert "ABCD-EFGH" in out.getvalue()
    assert "LLM|fresh" not in out.getvalue()  # secrets never printed
    raw = open(cache).read()
    assert "oauthAccessToken" not in raw  # never persisted
    assert "dca-new" not in raw
    saved = json.loads(raw)
    assert saved == {
        "apiKey": "LLM|fresh",
        "accountId": "uid-1",
        "email": "user@example.com",
    }


def test_login_without_complete_uri_or_browser_opener(tmp_path, monkeypatch, capsys):
    login = _load_login()
    device = {key: value for key, value in DEVICE_OK.items() if key != "verification_uri_complete"}
    monkeypatch.setattr(login.urllib.request, "urlopen", _urlopen_script(
        device, {"access_token": "dca-new"}, KEY_OK,
    ))
    def unavailable(_url):
        raise OSError("browser unavailable")

    monkeypatch.setattr(login.webbrowser, "open", unavailable)
    assert login.main(["--cache", str(tmp_path / "cache.json")]) == 0
    assert device["verification_uri"] in capsys.readouterr().out


def test_login_rejects_inactive_subscription():
    login = _load_login()
    bad = dict(KEY_OK, is_subs_active=False)
    fake = _urlopen_script(bad)
    with patch.object(login.urllib.request, "urlopen", fake):
        with patch.object(login.time, "sleep", lambda s: None):
            try:
                login.mint_key("dca-x")
            except login.LoginError as exc:
                assert "inactive" in str(exc)
            else:
                raise AssertionError("expected LoginError")


def test_login_does_not_echo_error_response_bodies(tmp_path, monkeypatch, capsys):
    login = _load_login()
    error = urllib.error.HTTPError(
        login.DEVICE_URL, 403, "Forbidden", {}, io.BytesIO(b'{"error":"sensitive-sentinel"}'),
    )
    monkeypatch.setattr(login.urllib.request, "urlopen", _urlopen_script(error))
    assert login.main(["--cache", str(tmp_path / "cache.json")], open_browser=False) == 1
    assert "sensitive-sentinel" not in capsys.readouterr().err


def test_poll_does_not_echo_unrecognized_token_errors(monkeypatch):
    login = _load_login()
    monkeypatch.setattr(login.urllib.request, "urlopen", _urlopen_script({"error": "sensitive-sentinel"}))
    with pytest.raises(login.LoginError, match="unknown token error"):
        login.poll_token("device", 1, 600)


def test_login_requires_payment_action():
    login = _load_login()
    nopay = {"require_payment": True, "action_url": "https://example.com/pay"}
    fake = _urlopen_script(nopay)
    with patch.object(login.urllib.request, "urlopen", fake):
        with patch.object(login.time, "sleep", lambda s: None):
            try:
                login.mint_key("dca-x")
            except login.LoginError as exc:
                assert "https://example.com/pay" in str(exc)
            else:
                raise AssertionError("expected LoginError")


def test_login_poll_timeout():
    login = _load_login()
    fake = _urlopen_script({"error": "authorization_pending"})
    with patch.object(login.urllib.request, "urlopen", fake):
        with patch.object(login.time, "sleep", lambda s: None):
            with patch.object(login.time, "time", side_effect=[0.0, 0.0, 9999.0]):
                try:
                    login.poll_token("dc", 5, 10)
                except login.LoginError as exc:
                    assert "timed out" in str(exc)
                else:
                    raise AssertionError("expected LoginError")


def test_login_auth_contract_is_pinned():
    login = _load_login()
    assert login.AUTH_CONTRACT_VERSION == 1
    assert login.CLIENT_ID == "1031625952748946"
    assert login.DEVICE_URL == "https://auth.meta.com/oidc/device/authorization/"
    assert login.TOKEN_URL == "https://auth.meta.com/oidc/device/token/"
    assert login.KEY_URL == "https://api.meta.ai/muse-code/key"
    assert login.API_VERSION == "1.0.0"
