# Muse Spark for Hermes Agent

Muse Spark in Hermes Agent billed to the Muse Code subscription

[![CI](https://github.com/TheStreamCode/hermes-muse-code/actions/workflows/ci.yml/badge.svg)](https://github.com/TheStreamCode/hermes-muse-code/actions/workflows/ci.yml)
[![License](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Release](https://img.shields.io/github/v/release/TheStreamCode/hermes-muse-code)](https://github.com/TheStreamCode/hermes-muse-code/releases/latest)

Provider plugin for [Hermes Agent](https://github.com/NousResearch/hermes-agent) that signs in with a Muse Code subscription. A successful login does not guarantee model access: Meta may reject subscription requests from clients other than Muse Code.

> **Unofficial and experimental.** This plugin uses a Muse Code subscription credential from Hermes Agent. Meta's terms limit that credential to Muse Code, so this use may not be supported and Meta may suspend or revoke accounts or credentials. Use it at your own risk; the authors cannot recover an account. Read [DISCLAIMER.md](DISCLAIMER.md) before installing.

## Install

```powershell
hermes plugins install TheStreamCode/hermes-muse-code --enable
```

Hermes loads the provider from `$HERMES_HOME/plugins/muse-code-subscription`; restart long-lived Hermes processes after installing or re-running the login script.

## Quick start

1. Start the Meta device login with `hermes auth add muse-code`.
2. Approve the code in the browser. If the browser does not open, use the printed URL and code.
3. Sign in before opening the model picker (Hermes otherwise treats this provider as an API-key provider), then start a chat:

   ```powershell
   hermes chat -m muse-spark-1.3 --provider muse-code
   hermes model
   ```

The login mints an account-bound inference key and caches it locally. The cache stores exactly `apiKey`, `accountId`, and `email`; the OAuth access token stays in memory, never on disk, and the key is never printed. A 401 may mean a revoked key: run the login once more, but do not loop, since the mint endpoint is rate-limited and the plugin never re-mints on its own.

## Features

- Registers a `muse-code` provider over the Responses API, forwarding inference through a loopback adapter to `https://api.meta.ai/v1`.
- Runs the wire adapter (`muse_adapter.py`, `127.0.0.1` only, first free port of 43219-43222): it renames colliding client tool declarations, restores them in responses, and normalizes the Responses parameters Meta requires. `MUSE_CODE_ADAPTER=off` keeps the proxy but disables reshaping. Rules are pinned in [ADAPTER_CONTRACT.md](ADAPTER_CONTRACT.md).
- Owns the Meta device-code login (RFC 8628): explicit, user-driven authentication with no third-party CLI.
- Discovers models from the live account catalog, excluding the known non-chat families `sam-*`, `muse-image-*`, and `muse-voice-*`.
- Keeps the last successful catalog for the current login for one hour, and falls back to seven standard models without a usable snapshot. See [models and catalog cache](docs/models.md).
- Exports the cached key as `MUSE_CODE_SUB_TOKEN`, refreshed on cache changes; an explicit value always wins.
- Runs stdlib-only: no runtime dependencies beyond the Hermes host.

## Requirements

- Hermes Agent `>= 0.23.0` with model-provider plugin discovery.
- Python 3.11 or newer for the stdlib-only one-time login script.
- An active Muse Code subscription on the Meta account used at login.

## Configuration

| Variable                    | Purpose                                                                       | Default                           |
| --------------------------- | ----------------------------------------------------------------------------- | --------------------------------- |
| `MUSE_CODE_SUB_TOKEN`       | Explicit subscription key. Wins over the cache; set it to pin a key manually. | from the login cache              |
| `MUSE_CODE_SUB_CREDENTIALS` | Overrides the path of the credential cache.                                   | `$HERMES_HOME/muse-code-sub.json` |
| `MUSE_CODE_ADAPTER`         | `off` keeps the proxy but disables the reshaping and normalization.           | unset                             |

Select the `muse-code` provider in `hermes model` or via `--provider muse-code`. The provider base URL is the loopback adapter's `/v1` origin (`http://127.0.0.1:<port>/v1`), forwarding to `https://api.meta.ai/v1`; there is no endpoint override (`META_BASE_URL` is ignored). If no loopback port binds, the provider falls back to `https://api.meta.ai/v1` directly and logs a warning.

## Privacy and security

The subscription key lives owner-only in the local cache and process memory; it is never logged or written to a configuration file. Network use is limited to `auth.meta.com` (device login) and `api.meta.ai` (key minting, inference). The local adapter listens on `127.0.0.1` only, forwards `Authorization` unchanged, and never reads, stores, or logs credentials or bodies. To remove access, delete `$HERMES_HOME/muse-code-sub.json` (or the path in `MUSE_CODE_SUB_CREDENTIALS`) and restart Hermes. See [SECURITY.md](SECURITY.md), [AUTH_CONTRACT.md](AUTH_CONTRACT.md), and [ADAPTER_CONTRACT.md](ADAPTER_CONTRACT.md).

## Troubleshooting

### Account-specific models disappear from the picker

Use **Refresh models** once after updating the plugin or switching accounts to populate the snapshot. A write to Hermes' `auth.json` can invalidate its catalog even when the Muse login has not changed. See [catalog cache details](docs/troubleshooting.md#account-specific-models-disappear-from-the-picker).

### The provider shows as unconfigured

No completed login was found: run `hermes auth add muse-code`. If `hermes auth status muse-code` reports a login but chat says "No usable credentials found for provider 'muse-code'", update the plugin and restart the gateway. See [gateway credential details](docs/troubleshooting.md#the-gateway-keeps-the-old-key).

### Meta rejects requests from this client

A 403 with `client_attestation_denied` means Meta applied its client restriction. The wire adapter normally renames colliding tool names; if the refusal persists, the adapter may be out of the path or a `model.base_url` override may bypass it. Signing in again cannot remove a client restriction. See [rejection diagnostics](docs/troubleshooting.md#meta-rejects-requests-from-this-client).

### Requests fail with "authentication failed"

On hosts older than 0.23 a refused request and a bad key share the same message. Check which adapter answered before re-logging in; the [adapter health check](docs/troubleshooting.md#requests-fail-with-authentication-failed) prints the active port, pid, and version.

### Requests fail with 402 billing_not_configured

An explicit `MUSE_CODE_SUB_TOKEN` wins over the minted key, by design. Remove an old Meta API key from the environment or `$HERMES_HOME/.env`, remove any pooled credential made from it, and restart the gateway. See [billing diagnostics](docs/troubleshooting.md#requests-fail-with-402-billing_not_configured).

## Development

Requirements: Python 3.11 or newer and the Hermes checkout used by CI.

```bash
git clone https://github.com/TheStreamCode/hermes-muse-code.git
cd hermes-muse-code
python -m pip install pytest==9.1.1 pyyaml==6.0.3 ruff==0.16.8
python -m pytest -q
python .github/scripts/validate-plugin.py --path .
ruff check .
```

The pinned tool versions match CI. The hermetic unit suite stubs Hermes imports and mocks network calls, so no Meta account is needed. The plugin stays stdlib-only; do not add third-party runtime dependencies.

With the Hermes Agent 1.0.2 or 1.0.3 Python environment, run `python tests/check_hermes_picker.py` to check profile switching, relay discovery, catalog invalidation, and write failures offline. The check uses temporary Hermes homes and synthetic catalogs.

## Support

Usage questions and workflows belong in GitHub Discussions; reproducible defects belong in GitHub Issues (bug report form; see [SUPPORT.md](SUPPORT.md)). Problems that also reproduce without this provider belong to the [Hermes Agent project](https://github.com/NousResearch/hermes-agent/issues). The plugin cannot obtain, restore, or protect a Meta account, subscription, or credential.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Pull requests must pass the required CI checks.

## License

MIT — see [`LICENSE`](LICENSE); the software is provided "as is" (see [DISCLAIMER.md](DISCLAIMER.md) for the risk notice and liability terms). Third-party marks are listed in [`TRADEMARKS.md`](TRADEMARKS.md). Flow parameters are compatible with the published behavior of oh-my-pi (MIT); see [NOTICE](NOTICE).

---

Maintained by [Michael Gasperini (Mikesoft)](https://mikesoft.it).
If this project is useful to you, consider [sponsoring its maintenance](https://github.com/sponsors/TheStreamCode).
