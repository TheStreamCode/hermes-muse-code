"""Muse Code subscription provider — Muse chat models billed to the monthly sub.

No third-party CLI required. Authentication is a Meta device-code login
(performed once via ``muse_code_login.py``): the device flow mints a
stable, account-bound inference key that this provider reads from a local
credential cache. The flow parameters are compatible with the published
behavior of oh-my-pi (MIT-licensed; see NOTICE).

Resolution order: an explicitly configured ``MUSE_CODE_SUB_TOKEN`` wins;
otherwise the cached key from the login step. Any failure is a silent
miss (provider simply shows as unconfigured); misses are debug-logged
without secret material.

Credential cache: ``$HERMES_HOME/muse-code-sub.json`` (override with
``MUSE_CODE_SUB_CREDENTIALS``).

Inference goes through a loopback wire adapter (``muse_adapter.py``): Meta
refuses subscription requests whose flat tool names collide with Muse Code's
builtin names, so the adapter aliases exactly those names on the wire and
restores them in the response. If the adapter cannot bind a loopback port,
the provider keeps the direct endpoint and logs a warning.

The Hermes imports are guarded: outside the Hermes runtime (pytest
collection, linters) the module stays importable and registers nothing.
"""

import asyncio
import json
import logging
import os
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from threading import get_ident
from urllib.parse import urlsplit
from weakref import ReferenceType, ref

logger = logging.getLogger(__name__)

ENV_VAR = "MUSE_CODE_SUB_TOKEN"
CREDENTIALS_ENV_VAR = "MUSE_CODE_SUB_CREDENTIALS"
CREDENTIALS_FILENAME = "muse-code-sub.json"
# Direct upstream and fallback endpoint; the profile normally points at the
# loopback wire adapter started by _adapter_base_url().
DEFAULT_BASE_URL = "https://api.meta.ai/v1"

# The subscription key is exported into the process environment because
# Hermes resolves api_key providers from env_vars (providers/base.py and
# agent/client_lifecycle.py); there is no provider callback for a raw key.
# Only values written here are touched on refresh; an explicit user value wins.
_ENV_KEY_OWNED: str | None = None

try:
    from providers import register_provider
    from providers.base import ProviderProfile
except ImportError:
    _HERMES_AVAILABLE = False
    _start_adapter = None
else:
    from . import model_catalog

    _HERMES_AVAILABLE = True
    try:
        from .muse_adapter import start_adapter as _start_adapter
    except ImportError:  # pragma: no cover - only a broken install layout
        _start_adapter = None


def default_credentials_path() -> str:
    """Location of the device-login credential cache."""
    override = os.getenv(CREDENTIALS_ENV_VAR, "").strip()
    if override:
        return override
    home = os.getenv("HERMES_HOME", "").strip() or os.path.join(
        os.path.expanduser("~"), ".hermes"
    )
    return os.path.join(home, CREDENTIALS_FILENAME)


def read_cached_key(path: str | None = None) -> str:
    """Return the cached subscription key, or "" when absent/unusable."""
    try:
        with open(path or default_credentials_path(), encoding="utf-8") as fh:
            blob = json.load(fh)
    except Exception:
        return ""
    if not isinstance(blob, dict):
        return ""
    key = blob.get("apiKey", "")
    return key.strip() if isinstance(key, str) and key.strip() else ""


def _ensure_subscription_key() -> None:
    """Keep the provider env var aligned with the login cache.

    Refresh the value when the cache changed, remove it when the cache is gone,
    and never overwrite a value the user set explicitly.
    """
    global _ENV_KEY_OWNED
    explicit = os.getenv(ENV_VAR, "").strip()
    if explicit and explicit != _ENV_KEY_OWNED:
        _ENV_KEY_OWNED = None
        return
    key = read_cached_key()
    if key:
        if key != _ENV_KEY_OWNED:
            os.environ[ENV_VAR] = key
            _ENV_KEY_OWNED = key
    elif _ENV_KEY_OWNED is not None:
        os.environ.pop(ENV_VAR, None)
        _ENV_KEY_OWNED = None


def _explicit_env_key() -> str:
    """``MUSE_CODE_SUB_TOKEN`` as a user set it (``.env`` first, then the environment).

    Hermes prefers ``$HERMES_HOME/.env`` over a stale shell export; use its own
    helper so this keeps that order instead of a bare ``os.getenv``.
    """
    try:
        from agent.credential_pool import get_env_prefer_dotenv

        value = get_env_prefer_dotenv(ENV_VAR)
    except Exception:  # noqa: BLE001 - hook absent on older hosts or in a stub tree
        value = os.getenv(ENV_VAR, "")
    return (value or "").strip()


@dataclass(frozen=True)
class _CatalogTarget:
    path: Path
    key: str = field(repr=False)


class _EndpointModels(list[str]):
    """Weak-referenceable result shared by setup and relay discovery."""


@dataclass(frozen=True)
class _PickerMerge:
    """One fallback read for Hermes' synchronous merge, never inherited by a child task."""

    path: Path
    models: tuple[str, ...]
    owner: tuple[int, int]
    result: ReferenceType[_EndpointModels] | None = None


_MERGE_FALLBACK: ContextVar[_PickerMerge | None] = ContextVar("muse_merge", default=None)


def _picker_owner() -> tuple[int, int]:
    try:
        task = asyncio.current_task()
    except RuntimeError:  # No running event loop in a synchronous picker.
        task = None
    return get_ident(), id(task)


def _catalog_target(*, refresh: bool = False) -> _CatalogTarget | None:
    """Resolve the active profile; picker reads never change the process environment."""
    try:
        from agent import secret_scope
    except ImportError:
        return None  # We cannot establish which home this process is serving.

    if secret_scope.serves_routed_profile():
        # A routed request must never inherit the launch profile's paths or
        # environment. A bare home override has no trusted login binding.
        home = secret_scope.current_secret_scope_home()
        scope = secret_scope.current_secret_scope()
        if scope is None:
            return None
        if home:
            login = Path(home) / (scope.get(CREDENTIALS_ENV_VAR) or CREDENTIALS_FILENAME)
            key = (scope.get(ENV_VAR) or "").strip() or read_cached_key(str(login))
            return _CatalogTarget(Path(home) / (CREDENTIALS_FILENAME + ".models.json"), key)
        # Multiplexed launch scopes are unstamped. Require positive confirmation
        # that there is no secondary home before using the launch directory.
        is_foreign = getattr(secret_scope, "override_names_routed_home", None)
        if is_foreign is None or is_foreign():
            return None
    elif refresh:
        _ensure_subscription_key()
    path = default_credentials_path()
    key = _explicit_env_key()
    if not key or key == _ENV_KEY_OWNED:
        # A long-lived process can still have our old export after logout or a switch.
        key = read_cached_key(path)
    return _CatalogTarget(Path(path + ".models.json"), key)


def _catalog_endpoint(url: str) -> tuple | None:
    """Compare origins and case-sensitive paths without rewriting outgoing URLs."""
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        return None
    if not parts.hostname or parts.username is not None or parts.query or parts.fragment:
        return None
    if port is None:
        port = {"https": 443, "http": 80}.get(parts.scheme)
    return parts.scheme, parts.hostname, port, parts.path.rstrip("/")


def _adapter_base_url() -> str:
    """Start the loopback wire adapter once and return the provider base URL.

    Meta refuses subscription requests whose flat tool names collide with Muse
    Code's builtin names; ``muse_adapter`` aliases exactly those names on the
    wire and restores them in the response. Starting is idempotent, so repeated
    imports and registrations reuse the same server. If no loopback port can be
    bound, keep the direct endpoint (the pre-0.6 behavior) and warn: only the
    exception type is logged, never credentials or payloads.

    Called lazily, never at import: a short-lived process that only loads the
    plugin (the admission probe, ``hermes plugins validate``, a linter) must not
    bind a loopback port. Each process owns its adapter on the first free port,
    so an adapter left behind by another process is never adopted as this one's.
    """
    if _start_adapter is None:
        return DEFAULT_BASE_URL
    try:
        adapter = _start_adapter(log=logger.debug, error_log=logger.warning)
    except Exception as error:  # noqa: BLE001 - a bind failure must not break import
        logger.warning(
            "Muse Code wire adapter unavailable (%s); using %s directly",
            type(error).__name__,
            DEFAULT_BASE_URL,
        )
        return DEFAULT_BASE_URL
    return adapter.base_url


def _refresh_base_url() -> None:
    """Point the registered profile at the adapter, or at the fallback endpoint."""
    base_url = _adapter_base_url()
    if muse_code.base_url != base_url:
        muse_code.base_url = base_url


def register(ctx) -> None:
    """PluginManager entry point (also required by `hermes plugins validate`).

    Provider registration already happened at import; re-read the cache so a
    login that completed after import is picked up. The wire adapter is started
    on first use (``runtime_base_url``) rather than here: validation and
    admission probes run this hook in a bare interpreter that then exits, and
    an adapter started here would outlive the probe on a loopback port. Stdlib
    only, so those probes can still run it.
    """
    if _HERMES_AVAILABLE:
        _ensure_subscription_key()


# Meta Model API (Muse) wire vocabulary, vendored from Hermes core
# (agent/reasoning_effort.py, META_AI_EFFORTS @ Hermes v0.22.0): Meta
# rejects ``none``. Catalog rule 9 forbids third-party plugins from
# importing private core modules, so the two names the bundled meta-ai
# profile imports are copied here instead of imported. Like base_url and
# api_mode below, this is a Meta wire fact the plugin already pins; if
# Meta's accepted levels ever change, update this tuple (and the pin test).
_META_WIRE_EFFORTS = ("minimal", "low", "medium", "high", "xhigh")

# Canonical low→high ladder, vendored alongside the tuple above: clamp
# targets resolve against this ordering.
_EFFORT_LADDER = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")


def _clamp_effort(effort, supported):
    """Clamp a requested effort onto a wire's supported levels.

    Same contract as Hermes core ``clamp_effort`` for this call shape
    (no vendor overrides on the Meta wire): verbatim when supported,
    unknown, or empty; else the nearest weaker supported level, never
    escalating cost; else the weakest supported level. ``none`` is
    never a degradation target.
    """
    requested = str(effort or "").strip().lower()
    if not requested or not supported:
        return effort
    supported_norm = [lvl for lvl in (str(s).strip().lower() for s in supported) if lvl in _EFFORT_LADDER]
    if not supported_norm or requested in supported_norm:
        return effort
    if requested not in _EFFORT_LADDER:
        return effort
    candidates = [level for level in supported_norm if level != "none"]
    if not candidates:
        return effort
    requested_idx = _EFFORT_LADDER.index(requested)
    below = [level for level in candidates if _EFFORT_LADDER.index(level) < requested_idx]
    return max(below, key=_EFFORT_LADDER.index) if below else min(candidates, key=_EFFORT_LADDER.index)


def _classify_client_restriction(error, *, status_code, error_code, message, body, model):
    """Distinguish Meta's client restriction from a revoked credential."""
    if status_code != 403:
        return None
    text = str(message or "").lower()
    if error_code == "client_attestation_denied" or (
        "muse code subscriptions cover requests from the muse code client only" in text
    ):
        return {
            "reason": "provider_policy_blocked",
            "retryable": False,
            "should_rotate_credential": False,
        }
    return None


def _run_browser_login(*, open_browser=True):
    from .muse_code_login import main

    return main([], open_browser=open_browser)


def _auth_handler(action, args):
    if action != "add":
        return False
    if _run_browser_login(open_browser=not getattr(args, "no_browser", False)) != 0:
        raise SystemExit("Muse Code login failed.")
    _ensure_subscription_key()
    return True


if _HERMES_AVAILABLE:
    _ensure_subscription_key()
    # Intentional parity copy of the bundled `meta-ai` provider profile: the
    # wire quirks below (Responses API, reasoning_effort mapping, vision
    # limits) must stay in sync with it; do not "simplify" them away.
    # The effort clamp is vendored above (catalog rule 9 forbids importing
    # it); keep it in sync with agent/reasoning_effort.py too.
    class MuseCodeSubscriptionProfile(ProviderProfile):
        """Meta Model API via the Muse Code subscription."""

        @property
        def fallback_models(self) -> tuple[str, ...]:
            # Desktop reads this field without calling fetch_models on a cache
            # miss. Re-read it so another process's refresh is visible too.
            cold = vars(self)["fallback_models"]
            target = _catalog_target()
            override = _MERGE_FALLBACK.get()
            if override is not None:
                _MERGE_FALLBACK.set(None)
                if (
                    target and target.path == override.path and override.owner == _picker_owner()
                    and (override.result is None or override.result() is not None)
                ):
                    return override.models
            if not target:
                return cold
            return model_catalog.load(target.path, target.key) or cold

        @fallback_models.setter
        def fallback_models(self, models: tuple[str, ...]) -> None:
            # Keep the dataclass field static in vars(): Hermes serializes it
            # once for isolated plugin hosts, independently of the active login.
            vars(self)["fallback_models"] = models

        def runtime_base_url(
            self, *, api_key: str, default: str, env_url: str
        ) -> str | None:
            """Point runtime inference at the loopback wire adapter.

            Runtime credential resolution only reads this hook, so without the
            override ``base_url`` is never consulted: requests go straight to
            ``api.meta.ai`` and Meta answers 403. Resolution is also the first
            moment the adapter is actually needed, so it starts here (idempotent
            per process) instead of at import; ``self.base_url`` then holds that
            adapter's URL, or the direct endpoint when no port could be bound.
            """
            _refresh_base_url()
            return self.base_url or None

        def resolve_api_key_secret(self) -> tuple[str, str] | None:
            """Hand Hermes the cached key directly instead of an env side effect.

            ``_ensure_subscription_key`` fills ``MUSE_CODE_SUB_TOKEN`` at import,
            in this process only: a resolver that runs elsewhere (a plugin-host
            profile under ``plugins.isolation: host``, or a gateway that started
            before the login) never observes it, and then the provider reports
            "No usable credentials". The cache file has no such scope, so read it
            here. An explicit env value that differs from the cache stays
            authoritative: returning None leaves that value to core's ladder.
            """
            cached = read_cached_key()
            if not cached:
                return None
            explicit = _explicit_env_key()
            if explicit and explicit != cached:
                return None
            return cached, "muse-code-sub"

        def seed_pool_credentials(
            self, *, suppressed_sources: frozenset[str], explicitly_configured: bool
        ) -> list[dict] | None:
            """Seed the credential pool row with THIS process's loopback adapter URL.

            Hermes resolves a provider through its credential pool before it ever
            calls ``runtime_base_url()``; a row seeded with the static
            ``api.meta.ai`` base URL wins over the hook, sends requests direct and
            Meta answers 403 ``client_attestation_denied``. Overriding this hook
            replaces the generic env seeding so the row carries the adapter URL
            started here (idempotent per process).
            """
            source = f"env:{ENV_VAR}"
            if source in suppressed_sources:
                return []
            key = _explicit_env_key() or read_cached_key()
            if not key:
                return []
            return [
                {
                    "source": source,
                    "access_token": key,
                    "base_url": _adapter_base_url(),
                    "label": ENV_VAR,
                }
            ]

        def fetch_models(
            self,
            *,
            api_key: str | None = None,
            base_url: str | None = None,
            timeout: float = 8.0,
        ) -> list[str] | None:
            target = _catalog_target(refresh=True)
            endpoint = _catalog_endpoint((base_url or "").strip() or self.base_url)
            native = endpoint is not None and endpoint in (
                _catalog_endpoint(self.base_url), _catalog_endpoint(DEFAULT_BASE_URL)
            )
            # A different login can also be probed during setup at a custom URL.
            # Mask the local catalog even if the underlying probe raises. An empty
            # tuple stops Hermes from doing a second fallback lookup on a miss.
            foreign = target and target.key and api_key and api_key != target.key
            _MERGE_FALLBACK.set(_PickerMerge(target.path, (), _picker_owner()) if foreign else None)
            # Discovery is a GET, which the adapter relays untouched, and Meta
            # serves /v1/models directly (verified with a subscription key), so
            # it does not need the loopback hop or a port binding.
            live = super().fetch_models(
                api_key=api_key, base_url=base_url, timeout=timeout
            )
            if target != _catalog_target():
                _MERGE_FALLBACK.set(None)
                return None  # The login or profile changed during discovery.
            models = model_catalog.chat_ids(live) if live is not None else None
            if foreign and not native:
                # Setup holds the result through its fallback merge. Hermes' relay
                # copies the ids and drops the result without a merge. Do not let
                # the pending override outlive that result, even on an empty probe.
                result = _EndpointModels(models or ())
                fallback = vars(self)["fallback_models"] if result else ()
                _MERGE_FALLBACK.set(_PickerMerge(target.path, fallback, _picker_owner(), ref(result)))
                return result
            if not target or not target.key or not api_key or not models:
                return models
            if foreign:
                fallback = vars(self)["fallback_models"]
                _MERGE_FALLBACK.set(_PickerMerge(target.path, fallback, _picker_owner()))
            elif native:
                # Hermes uses relay results directly, without a fallback merge.
                if model_catalog.cacheable(live):
                    model_catalog.save(target.path, target.key, models)
                else:
                    # Preserve the last complete snapshot for later reads, but
                    # don't prepend its stale ids to this partial response.
                    _MERGE_FALLBACK.set(_PickerMerge(target.path, (), _picker_owner()))
            return models

        def build_api_kwargs_extras(
            self,
            *,
            reasoning_config: dict | None = None,
            supports_reasoning: bool = False,
            **context,
        ):
            rc = reasoning_config or {}
            effort = str(rc.get("effort") or "").strip().lower()
            if rc.get("enabled") is False or effort == "none":
                mapped = "minimal"
            else:
                clamped = _clamp_effort(effort, _META_WIRE_EFFORTS)
                mapped = clamped if clamped in _META_WIRE_EFFORTS else "medium"
            return {}, {"reasoning_effort": mapped}

    muse_code = MuseCodeSubscriptionProfile(
        name="muse-code",
        display_name="Muse Code (subscription)",
        description="Muse chat models billed to the local Muse Code monthly login",
        signup_url="https://github.com/TheStreamCode/hermes-muse-code#login-once",
        env_vars=(ENV_VAR,),
        # Loopback wire adapter in front of api.meta.ai; started on first
        # resolution (see runtime_base_url), DEFAULT_BASE_URL until then or when
        # no port could be bound and the provider runs direct.
        base_url=DEFAULT_BASE_URL,
        auth_type="api_key",
        auth_handler=_auth_handler,
        classify_api_error=_classify_client_restriction,
        # Responses API engages Muse prompt caching; same wire as meta-ai.
        api_mode="codex_responses",
        supports_vision=True,
        supports_vision_tool_messages=False,
        default_max_tokens=16384,
        # default_aux_model intentionally unset (= main model): the bundled
        # profile's contributor-tier default would silently opt background
        # compression into data training.
        # Cold start only: no recent catalog for this login.
        # muse-wonder-full-1.0 (Power/Maximum tier) is excluded so the
        # fallback never advertises a model most subscribers cannot use.
        fallback_models=(
            "muse-wonder-1.0",
            "muse-wonder-1.0-contributor",
            "muse-spark-1.3",
            "muse-spark-1.3-contributor",
            "muse-spark-1.2",
            "muse-spark-1.2-contributor",
            "muse-spark-1.1",
        ),
    )

    register_provider(muse_code)
