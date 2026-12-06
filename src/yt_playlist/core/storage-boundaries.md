# Storage boundaries

Feature controllers own complete commands. SQL repositories supply detached
facts, committed file IDs and guarded head changes. File ports receive paths,
bytes or receipts. Codecs and plans interpret supplied values without discovering
SQL state or opening files. The [runtime owner inventory](runtime-file-owners.md)
defines record IDs, paths, pack limits and the pending/write/ready convention.
Connection-bound SQL adapters reuse the connection's existing serving lock,
including after rebinding or reopening. Plain offline connections stay owned by
their calling preparation/recovery command.

## Application layers

| Layer | Responsibility |
| --- | --- |
| Resource | Decode HTTP, WebSocket or CLI input; validate transport/origin; render application outcomes. |
| Controller | Acquire facts, coordinate providers and storage, and apply domain decisions. |
| Repository | Execute SQLite queries and supplied changes, including transactions, claims, identity checks and snapshots. |
| Integration access (IAO) | Provider protocol, pacing and transport validation through an explicit access boundary. |
| File access (FAO) | Mechanical reads, writes, publication and deletion using supplied paths and content. |
| Business logic | Matching, ranking, eligibility and state-transition rules over supplied facts. |

Composition roots wire these capabilities. Directory names do not establish a
boundary: a controller can live under `library` or `rec`, and a SQL query can
still encode business policy. Keep business rules detached from input acquisition.
Repositories do not import recommendation policy, Store or web orchestration.
Neutral contracts carry data rather than SQL connections or callbacks.

Fitting, ranking and encoding finish before bounded publication. Repositories
own SQL transactions; controllers coordinate file work outside them. Failed
publication preserves the previous usable head. The runtime file inventory
owns the receipt protocol and paths, and the
[worker contract](README.md#worker-write-ownership) owns execution.

## Enrichment ownership

| Repository | Responsibility |
| --- | --- |
| `enrichment` | Canonical field changes, manual choices and conflicts. |
| `enrichment_state` | Provider outcomes/configuration, refresh progress, retry deadlines, cooldowns and artwork state. |
| `enrichment_queue` | Candidate selection/admission, requeueing and pass progress. |
| `enrichment_reports` | Coverage, provenance, timeline and conflict-review projections. |

Shared subject and eligibility SQL belongs in `repos/enrichment_sql.py`.
Provider precedence and conflict decisions belong to their domain policies;
controllers coordinate their application. Conflict choices and resolution state
commit together. A failed provider refresh retains prior evidence. Queue
membership and provider completion keep their concrete identity checks.

The [supported release baseline](README.md#startup-and-migrations) defines the
upgrade floor. Numbered migration history remains immutable metadata. Bounded
regular upgrades preserve applied history; unsupported older installations are
rejected before writes. Supported installed owners continue serving
reads and writes according to their format. New runtime files follow the
record-ID convention in the runtime owner inventory.

## HTTP content

`web/fao_response.py` adapts FAO `Content` to Starlette delivery. It owns the
materialization lease through normal completion, disconnect or cancellation.
It streams bytes instead of handing a temporary path to a server after the
response returns. Range delivery, logical cache headers and compression remain
supported. `web/fao_static.py` composes this adapter; `core/fao.py` owns mechanical
read/write, prepared publication, deletion and content materialization.

## Preparation commands

Runtime preparation is scheduled by `rec/progressive.py`. It receives bounded
source commands from `library/preparation_composition.py` and publishes through
feature controllers and their SQL and file capabilities. The storage CLI in
`core/migrations/__main__.py` frames connections and results for read-only audit
and bounded regular upgrade. The pre-release preparation CLI, its conversion
controllers and source adapters were retired.

`controllers/musical_profiles.py` and `controllers/embeddings.py` own current
profile and vector publication. Their repositories reserve and publish SQL
references; `core/profile_files.py` and `core/embedding_files.py` encode and
read the bodies. The file readers retain supported installed formats and the
reference helpers support snapshot export before cutover. Connection-ownership
checks exercise the active Settings and profile repositories.

## Runtime retention

Managed-file and collection retention keep the explicit controllers, SQL queries
and database-free candidate/file ports composed in
`library/retention_composition.py`. Current ownership, file identity, reader
fences and generation/revision predicates govern final deletion. No reporting
transaction or cross-repository recovery protocol encloses these owners.
