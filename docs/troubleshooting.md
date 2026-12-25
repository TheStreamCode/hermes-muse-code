# Troubleshooting details

This page expands the failure modes summarized in the [README](../README.md#troubleshooting).

## Account-specific models disappear from the picker

Use **Refresh models** once after updating the plugin or switching accounts to populate the snapshot. A write to Hermes' `auth.json` can invalidate its catalog even when the Muse login has not changed. The in-process picker reads the snapshot locally without waiting for a probe. With `plugins.isolation: host`, Hermes 1.0.2 and 1.0.3 copy the static fallback at plugin discovery. That picker can still show only the seven standard models until Hermes refreshes its catalog. See [models and catalog cache](models.md#model-catalog-cache).

## The provider shows as unconfigured

No completed login was found: run `hermes auth add muse-code`. A missing or empty cache means no login completed yet under the same `HERMES_HOME` as the Hermes process.

If `hermes auth status muse-code` reports a login but chat says "No usable credentials found for provider 'muse-code'", the running Hermes has a plugin older than 0.6.4, which only exported the key inside the process that imported it. Update the plugin and restart the gateway.

### The gateway keeps the old key

Since 0.6.4 the provider reads the cache when Hermes resolves the credential, so a completed login is used by the next turn without a restart. Older versions exported the key only at import, which left workers that started before the login on the previous key or on none at all.

Restart after `hermes plugins update muse-code-subscription`: the running gateway keeps the previous plugin version until `hermes gateway restart --yes`.

## Meta rejects requests from this client

A 403 with `client_attestation_denied` means Meta applied its client restriction (Muse Code subscriptions cover the Muse Code client only). The wire adapter normally renames the colliding tool names away; if the refusal persists, one of these is true:

- the adapter is out of the path: no loopback port bound (the plugin log names the failure), `MUSE_CODE_ADAPTER=off` is set, or an older plugin version is still loaded;
- a `base_url` under `model:` in `$HERMES_HOME/config.yaml` (written by the `hermes model` picker) overrides the provider profile and bypasses the adapter. Remove the `model.base_url` line, keep `model.provider: muse-code`, and restart the gateway;
- Meta changed the gate to a real per-client signature, which nothing in this plugin can forge; the subscription then cannot be used from Hermes.

Signing in again cannot remove a client restriction (the key is not expired). Use Muse Code for the subscription, or a separate pay-as-you-go Meta Model API key for other clients, subject to Meta's terms.

## Requests fail with "authentication failed"

On hosts older than 0.23 a refused request and a bad key reach the user with the same `authentication failed` text: the 403 `client_attestation_denied` is not classified separately until 0.23. Do not re-login first; check which adapter answered.

The adapter starts on first use, and every process owns its own instance, so a loopback port reported by one process is not necessarily the one in use now. Ask the port directly:

```bash
python muse_adapter.py --health http://127.0.0.1:43219/v1
```

It prints `adapter_version`, `pid`, `port`, `passthrough`, and `upstream`, or says that no adapter answered. A port held by an adapter without this answer belongs to another process or to an older plugin, and that process is not the one serving the request. Every relayed response also carries `x-muse-adapter: <version>`, and each refused request logs one warning line with the method, path, upstream status, adapter version, port, and pid, but no body and no credential.

## Requests fail with 402 billing_not_configured

An explicit `MUSE_CODE_SUB_TOKEN` wins over the minted key, by design. If the environment or `$HERMES_HOME/.env` sets it to an old Meta API key (for example a pay-as-you-go key), Meta answers `402 billing_not_configured` and the subscription key is never used. Remove that line so the plugin exports the minted key, drop any pooled credential made from it (`hermes auth remove muse-code <id>`), then run `hermes gateway restart --yes`. `hermes auth status muse-code` shows the resolved state.
