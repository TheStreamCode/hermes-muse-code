"""Offline regression check for #23. Run with the Hermes 1.0.2 or 1.0.3 Python environment."""

import importlib.util
import io
import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch


def check_picker(home):
    from agent.runtime_scope import bind_profile_scope
    from agent.secret_scope import reset_multiplex_context, set_multiplex_context
    from hermes_cli import model_switch_providers as picker
    from hermes_cli import models
    from hermes_cli.plugin_host_child import describe_profile
    from hermes_cli.plugin_host_wire import decode
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    (home / "muse-code-sub.json").write_text(json.dumps({"apiKey": "fixture"}))
    path = Path(__file__).resolve().parents[1] / "__init__.py"
    spec = importlib.util.spec_from_file_location("muse_picker_check", path)
    plugin = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = plugin
    spec.loader.exec_module(plugin)
    profile = plugin.muse_code
    cold = profile.fallback_models
    live = [
        *cold,
        "muse-ember-1.1", "muse-ember-1.0",
        "muse-wonder-full-1.0", "muse-wonder-full-1.0-contributor",
        "assetgen-nano-1.0", "assetgen-pro-1.0",
    ]

    def response(ids):
        rows = [{"id": name} for name in ids]
        rows.extend([{"id": "sam-test"}, {"id": "assetgen-test", "type": "image_generation"}])
        return io.BytesIO(json.dumps({"data": rows}).encode())

    def pick():
        curated = picker._build_curated_lists("", "", "", non_blocking=True)
        return picker._live_or_curated_ids(profile.name, curated, non_blocking=True)

    # Keep Hermes' cache, fingerprint, merge and Desktop read path real. Isolate
    # discovery from unrelated providers and hold the background refresh pending.
    with (
        patch("providers.list_providers", return_value=[profile]),
        patch.object(models, "get_curated_nous_model_ids", return_value=[]),
        patch.object(models, "fetch_ollama_cloud_models", return_value=[]),
        patch.object(models, "_api_key_credentials", return_value=("fixture", profile.base_url)),
        patch("hermes_cli.urllib_security.open_credentialed_url", return_value=response(live)) as probe,
        patch.object(models, "_spawn_swr_refresh") as refresh,
    ):
        assert models.cached_provider_model_ids(profile.name, force_refresh=True) == live
        before = pick()
        assert before == live
        refresh.assert_not_called()
        (home / "auth.json").write_text('{"providers": {}}', encoding="utf-8")
        after = pick()
        refresh.assert_any_call(profile.name)
        probe.assert_called_once()
        print(f"Picker before/after unrelated auth write: {len(before)} -> {len(after)}")
        assert after == before, set(before) - set(after)
        # A host snapshot is shared across logins. Only the static field may cross.
        assert decode(describe_profile(profile)["fields"]["fallback_models"]) == list(cold)
        # A configured relay consumes the response directly, unlike setup's
        # probe_profile_catalog, even when both pass the same URL and login.
        relay = "https://other.invalid/v1"
        snapshot = home / "muse-code-sub.json.models.json"
        saved = snapshot.read_bytes()
        for error in (None, TimeoutError):
            probe.reset_mock()
            probe.side_effect = error
            probe.return_value = response(["muse-relayed"])
            with (
                patch.object(models, "_configured_relay_base_url", return_value=relay),
                patch.object(models, "_api_key_credentials", return_value=("other", relay)),
            ):
                relayed = models.provider_model_ids(profile.name)
            probe.side_effect = None
            if error is None:
                assert relayed == ["muse-relayed"]
            else:
                assert "muse-ember-1.1" not in relayed
            assert snapshot.read_bytes() == saved
            first, second = pick(), pick()
            probe.assert_called_once()
            case = "timeout" if error else "success"
            print(f"Foreign relay ({case}): {len(live)} -> {len(first)} -> {len(second)}")
            assert first == second == live
        other = home / "profiles" / "other"
        other.mkdir(parents=True, exist_ok=True)
        (other / "muse-code-sub.json").write_text(json.dumps({"apiKey": "second"}))
        token = set_hermes_home_override(other)
        try:
            assert profile.fallback_models == cold
            probe.side_effect = TimeoutError
            assert models.probe_profile_catalog(profile.name, profile, "second", profile.base_url) == list(cold)
            probe.side_effect = None
        finally:
            reset_hermes_home_override(token)
        with bind_profile_scope(other, hydrate_secrets=False):
            assert profile.fallback_models == cold
            probe.return_value = response(["muse-secondary"])
            assert models.probe_profile_catalog(profile.name, profile, "second", profile.base_url) == [
                "muse-secondary"
            ]
            assert profile.fallback_models == ("muse-secondary",)
        assert pick() == live
        with bind_profile_scope(other, hydrate_secrets=False):
            assert profile.fallback_models == ("muse-secondary",)
        token = set_multiplex_context(True)
        try:
            with bind_profile_scope(home, hydrate_secrets=False):
                assert list(profile.fallback_models) == live
        finally:
            reset_multiplex_context(token)
        print("Profile switch: launch -> isolated -> launch -> isolated")
        probe.side_effect = TimeoutError
        assert models.probe_profile_catalog(profile.name, profile, "fixture", profile.base_url) == live
        probe.side_effect = None
        probe.return_value = response(["muse-spark-1.3"])
        with patch.object(Path, "replace", side_effect=PermissionError):
            reduced = models.probe_profile_catalog(profile.name, profile, "fixture", profile.base_url)
        assert reduced == ["muse-spark-1.3"]
        assert pick() == reduced
        probe.return_value = response(reduced)
        assert models.cached_provider_model_ids(profile.name, force_refresh=True) == ["muse-spark-1.3"]
        assert pick() == ["muse-spark-1.3"]
        # A caller-supplied credential must not inherit the configured login's catalog.
        probe.return_value = response(["muse-ember-1.1"])
        assert models.probe_profile_catalog(profile.name, profile, "fixture", profile.base_url) == [
            "muse-ember-1.1"
        ]
        probe.return_value = response(["muse-spark-1.3"])
        foreign = models.probe_profile_catalog(profile.name, profile, "other", profile.base_url)
        assert foreign == list(cold)
        assert profile.fallback_models == ("muse-ember-1.1",)
        probe.return_value = response(["muse-spark-1.3"])
        foreign = models.probe_profile_catalog(profile.name, profile, "other", relay)
        assert foreign == list(cold)
        assert profile.fallback_models == ("muse-ember-1.1",)
        probe.side_effect = TimeoutError
        missed = models.probe_profile_catalog(profile.name, profile, "other", relay)
        assert "muse-ember-1.1" not in (missed or [])
        assert profile.fallback_models == ("muse-ember-1.1",)
        missed = models.probe_profile_catalog(profile.name, profile, "other", profile.base_url)
        assert "muse-ember-1.1" not in (missed or [])
        assert profile.fallback_models == ("muse-ember-1.1",)
        probe.side_effect = None
        probe.return_value = response(["muse-relayed"])
        with patch.object(models, "_configured_relay_base_url", return_value="https://relay.invalid/v1"):
            assert models.provider_model_ids(profile.name) == ["muse-relayed"]
        assert profile.fallback_models == ("muse-ember-1.1",)
        probe.return_value = response(["muse-valid", "bad\nid"])
        partial = models.probe_profile_catalog(profile.name, profile, "fixture", profile.base_url)
        assert partial == ["muse-valid"]
        assert profile.fallback_models == ("muse-ember-1.1",)


if __name__ == "__main__":
    with TemporaryDirectory() as tmp:
        env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "TEMP", "TMP") if k in os.environ}
        env.update(HOME=tmp, USERPROFILE=tmp, HERMES_HOME=tmp)
        with patch.dict(os.environ, env, clear=True), patch(
            "socket.socket.connect", side_effect=AssertionError("unexpected network access")
        ) as connect:
            check_picker(Path(tmp))
            connect.assert_not_called()
