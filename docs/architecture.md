# Studio architecture

Studio is a local-first modular monolith. The Python launcher serves one
FastAPI application with a packaged React SPA. A single Studio process owns the
local analytics database and its background refresh and rebuild lifecycle.

The [architecture closure report](architecture-closure.md) records measured
scale limits and the reasons for keeping or changing the reviewed paths.

| Path | Responsibility |
| --- | --- |
| [Launcher and application](../src/datacoolie_studio/main.py) | Process ownership, startup recovery, background worker shutdown, HTTP boundary and static delivery |
| [Versioned API](../src/datacoolie_studio/api/v1) | HTTP contracts, request validation, conditional responses and translation of domain errors |
| [Workspace and sources](../src/datacoolie_studio/domains/workspace) | Project and Environment lifecycle, source registration and narrow projections for consumers |
| [Storage](../src/datacoolie_studio/domains/storage), [credentials](../src/datacoolie_studio/domains/credentials), [sync](../src/datacoolie_studio/domains/sync) | Provider capabilities and revisions, secret resolution, source observations and refresh orchestration |
| [Metadata](../src/datacoolie_studio/domains/metadata), [Assets](../src/datacoolie_studio/domains/assets), [Lineage](../src/datacoolie_studio/domains/lineage) | Draft and write-back lifecycle, shared asset identity and reference resolution, evidence graph construction |
| [Logs](../src/datacoolie_studio/domains/logs), [analytics](../src/datacoolie_studio/domains/analytics), [Monitoring](../src/datacoolie_studio/domains/monitoring) | Log inventory and staging, typed native ingest and publication, operational reports and evidence |
| [Shared read models](../src/datacoolie_studio/domains/read_models) | Derived-result fingerprints, cache storage, concurrent build coordination and invalidation |
| [Frontend app](../frontend/src/app), [features](../frontend/src/features), [shared](../frontend/src/shared) | Navigation and workspace shell, feature-owned query and rendering state, common API client, generated types and UI primitives |
| [Verification](../scripts/verify.py), [CI](../.github/workflows/ci.yml) | Deterministic tests, browser lifecycles, dependency audits, distribution build and platform smoke checks |

API routes call domain entry points. Domains consume narrow contracts from
other domains and share workspace persistence where appropriate. Analytics and
Logs can operate without Monitoring. Assets and workspace services compose
queries without making their collaborators depend on their entry points.
Architecture tests enforce these directions. [Boundary tests](../tests/architecture/test_architecture_boundaries.py)

Monitoring's route layer owns HTTP filters, ETags and response projection.
The page service and orchestration own request-level cache and identity checks.
Set-based read models and metrics own aggregation, and evidence hydration maps
selected analytics rows back to their provenance. Report aggregates, bounded
evidence and raw System Log export have distinct query contracts.

## Storage and data lifecycle

| Store | Authority and lifecycle |
| --- | --- |
| Source providers | Authoritative published metadata, SQL, code and log files |
| Workspace SQLite | Durable project and source state, drafts, manifests, observations, mappings and recovery records. Alembic owns schema upgrades. |
| Source materializations and backups | Rebuildable snapshots keyed by revisions, plus backup and recovery evidence for conditional write-back |
| DuckDB analytics | Rebuildable typed v6/v7 observations and derived facts. Publication binds a source generation to a committed analytics snapshot. |
| Result-cache SQLite | Disposable projections keyed by scope, producer version and exact dependencies. Bounded process memory accelerates reuse. |
| OS credential store | Provider secrets. Workspace records hold an opaque reference. |

The scheduler observes revisions and claims eligible work. Execution logs
stage in byte-budgeted batches, validate admission, and publish native typed
observations with physical provenance. System Log sync indexes filenames and
revisions. Preview and export open selected source objects on demand.
Structural features read local materializations and fingerprints. Environment
Context streams the relevant manifest projection in batches and hashes the
existing operations signature. Each Context request still traverses those rows.

The direct writer and concurrent readers use the same DuckDB instance. A
read-only transaction keeps readiness, generation, results and ETags aligned.
A replacement cache is built and validated separately. Exclusive maintenance
drains managed readers before swapping or clearing files and retains rollback
evidence during the swap. Source claims fence same-source work. The scheduling
loop processes due sources sequentially and shutdown drains its in-flight work
before releasing process ownership. [Publication](../src/datacoolie_studio/domains/analytics/publication.py) · [Connection manager](../src/datacoolie_studio/domains/analytics/connections.py) · [Scheduler](../src/datacoolie_studio/domains/sync/scheduler.py)

HTTP 304, process-memory cache, SQLite result-cache reuse and DuckDB queries
have separate costs. Readiness and generation checks occur before a validator
can bypass work. A stored compact evidence result can still need response
hydration. React Query owns in-browser server state and invalidation. Requests
that consume an abort signal are cancellable. Context reads may complete into
their own Environment's cache after navigation. The shared Environment version
ledger invalidates downstream queries on dependency changes. Hashed Vite assets
use immutable HTTP caching and the SPA shell revalidates. [Cache identity](../src/datacoolie_studio/domains/monitoring/page_cache.py) · [Frontend invalidation](../frontend/src/features/environments/environmentQueries.ts)

## Local trust and source writes

The launcher binds to loopback by default and disables proxy-derived client
addresses. The app checks Host against loopback, the listening address or the
configured concrete bind hostname. Unsafe browser requests must come from the
same origin or the two explicit loopback Vite development origins. Native
clients can send originless requests. Network binding exposes an unauthenticated
application to reachable clients. Use the launcher directly on loopback.
[HTTP policy](../src/datacoolie_studio/core/local_http.py) · [Launcher options](../README.md#configure-studio)

Sensitive credential and source operations retain loopback checks. Provider
capabilities, source revisions and path containment constrain write-back.
Metadata prepares a protected backup and write operation, applies an eligible
conditional provider write, then reconciles workspace state or leaves durable
recovery work. DataCoolie owns semantic validation and execution of the source
configuration. [Credential store](../src/datacoolie_studio/domains/credentials/store.py) · [Write execution](../src/datacoolie_studio/domains/metadata/write_executor.py) · [Recovery](../src/datacoolie_studio/domains/metadata/reconciliation.py)
