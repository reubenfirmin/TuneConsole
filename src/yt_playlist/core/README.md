# Database maintenance

## Startup and migrations

The oldest supported installed baseline is
[v0.1.21](https://github.com/reubenfirmin/TuneConsole/releases/tag/v0.1.21),
which shipped numbered schema 107 and regular change 228. Installed databases
apply only pending changes after that boundary. Fresh databases load a schema
compiled from the release's schema and seeds. Startup rejects older or
incompatible databases before writing to them.

`migrations/regular.py` owns incremental changes and the `schema_changes` ledger.
The release registry recognizes the old numbered ledger for supported upgrades.
The retirement migration saves its original version, name and timestamp rows
under `installed_numbered_history` in the `early_adopter_previous_history`
setting before removing the table. Each regular change and its ledger entry
commit together.

```sh
uv run python -m yt_playlist.core.migrations upgrade-schema /path/to/state.db
uv run python -m yt_playlist.core.migrations audit /path/to/state.db
```

Normal startup applies pending changes before opening the UI.
`upgrade-schema` runs the same changes on a stopped installation.
`audit` checks a committed snapshot read-only.

The compiler reads the frozen `migrations/schema/release-0.1.21.json`, applies
the later changes and writes `migrations/schema/current.json`.

```sh
uv run python scripts/export-current-schema.py
```

## Running app status

`GET /storage-maintenance/status` reports recommendation cleanup,
listening-history cleanup and pending playback feedback.

## Worker write ownership

`WorkerCoordinator` runs every background job with an independent query-only
reader of the application database. Foreground reads use their own readers;
they do not share a worker lock. Calculations run on a bounded reader executor,
leaving the coordinator thread free for urgent user commands throughout every
read phase. An independent evidence reader keeps local projection moving during
long calculations. Either reader wakes the coordinator by submitting a finalizer;
queued user writes take priority over these short publications.

Workers acquire data and compute results before calling `finalize(callback)`
or a domain function marked `@finalizer`. That synchronous callback receives
the sole writer only while publishing a bounded local result, receipt or
checkpoint. It must settle its transactions before returning. Providers and
cooperative handoffs are forbidden inside it. Subsequent computation reads
fresh committed state. Keep concrete destination and identity checks in the
publisher; normal new evidence belongs to the next pass.

Do not wrap an entire worker, promote background work to urgent priority,
catch read-only errors to retry with write access, or introduce another writer
or an additional executor. Move the offending publication to its owning finalizer. Plays,
ratings and impressions enter through the FAO journal and its coordinated
drain. Recommendation grooming runs at startup and every fifteen minutes,
independently of navigation and evidence capture.

Hearts capture local intent in that journal before acknowledging the request.
Projection commits existing recording and account rating contributions, then
marks the journal record ready for provider delivery. Delivery uses a reader,
retains unavailable actions, and visits later independent actions cyclically.
Provider and native-player responses never own the writer or the HTTP request.

## Ownership references

- [Schema owners and identity](../../../SCHEMA_OWNERSHIP.md)
- [Field invariants](../../../SCHEMA_INVARIANTS.md)
- [Retained storage contracts](storage-contracts.md)
- [Managed file storage](../../../experiments/retained_copy/FAO-OWNERS.md)
- [Retained-copy experiment history](../../../experiments/retained_copy/README.md)
- [Recommendation publication](../rec/README.md)
