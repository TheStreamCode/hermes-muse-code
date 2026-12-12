"""Offline regression check for #23. Run with the Hermes 1.0.2 Python environment."""

import importlib.util
import io
import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch


def check_picker(home):
    from hermes_cli import model_switch_providers as picker
    from hermes_cli import models
    from hermes_cli.plugin_host_child import describe_profile
    from hermes_cli.plugin_host_wire import decode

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
    rows = [{"id": name} for name in live]
    rows.extend([{"id": "sam-test"}, {"id": "assetgen-test", "type": "image_generation"}])
    response = io.BytesIO(json.dumps({"data": rows}).encode())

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
        patch("hermes_cli.urllib_security.open_credentialed_url", return_value=response) as probe,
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
        probe.side_effect = TimeoutError
        assert models.probe_profile_catalog(profile.name, profile, "fixture", profile.base_url) == live
        probe.side_effect = None
        probe.return_value = io.BytesIO(b'{"data":[{"id":"muse-spark-1.3"}]}')
        assert models.cached_provider_model_ids(profile.name, force_refresh=True) == ["muse-spark-1.3"]
        assert pick() == ["muse-spark-1.3"]
        # A caller-supplied credential must not inherit the configured login's catalog.
        probe.return_value = io.BytesIO(b'{"data":[{"id":"muse-ember-1.1"}]}')
        assert models.probe_profile_catalog(profile.name, profile, "fixture", profile.base_url) == [
            "muse-ember-1.1"
        ]
        probe.return_value = io.BytesIO(b'{"data":[{"id":"muse-spark-1.3"}]}')
        foreign = models.probe_profile_catalog(profile.name, profile, "other", profile.base_url)
        assert foreign == list(cold)


if __name__ == "__main__":
    with TemporaryDirectory() as tmp:
        env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "TEMP", "TMP") if k in os.environ}
        env.update(HOME=tmp, USERPROFILE=tmp, HERMES_HOME=tmp)
        with patch.dict(os.environ, env, clear=True), patch(
            "socket.socket.connect", side_effect=AssertionError("unexpected network access")
        ) as connect:
            check_picker(Path(tmp))
            connect.assert_not_called()
