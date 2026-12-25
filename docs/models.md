# Models and catalog cache

## Contributor-tier models

The catalog also lists `*-contributor` variants. Meta offers them at a lower quota in exchange for using that traffic as training data; they are not a free upgrade of the standard model, and the choice is the account holder's. The plugin never selects one on its own: background work (title generation, compression) runs on whatever model you picked, so picking a contributor model extends that consent to those calls too. Pick the plain id when you want the standard tier.

## Model catalog cache

The default snapshot is `$HERMES_HOME/muse-code-sub.json.models.json`. For the launch profile, the plugin appends `.models.json` to the login cache path. A secondary profile served by the same process keeps its snapshot in its own Hermes home. If Hermes cannot identify the active profile, the picker uses the static list.

The file contains model ids, a timestamp, and an integrity tag tied to the active key. It contains no key, email, or account id. A key change, logout, or one hour of age makes a snapshot unusable. Expiry does not delete the file. You can delete it without signing out.

A complete, non-empty discovery replaces the snapshot. When saves overlap in the same plugin instance, the newer snapshot takes precedence. If the file cannot be replaced, the running process keeps the new list in memory for up to one hour. Other processes can still see the previous file until it expires or a refresh succeeds. If Hermes passes the plugin a list with malformed ids, the picker keeps usable live models without replacing the snapshot. Hermes discards rows without an `id` before the plugin sees them. A failed refresh does not extend the snapshot's lifetime. The service determines model access.
