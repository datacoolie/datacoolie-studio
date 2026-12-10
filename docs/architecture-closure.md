# Architecture closure and scalability qualification

The baseline is `main` at `47f41ad`, after the architecture consolidation
and release artifact reconciliation. The package and lockfiles remain at
v0.2.2. [PR #1](https://github.com/datacoolie/datacoolie-studio/pull/1) · [PR #2](https://github.com/datacoolie/datacoolie-studio/pull/2) · [v0.2.2](https://github.com/datacoolie/datacoolie-studio/releases/tag/v0.2.2)

## Findings

| Area | Status | Disposition |
| --- | --- | --- |
| Environment Context manifest allocation | Resolved | SQLite rows stream in 2,048-row batches. Freshness and the canonical operations digest consume the same rows and preserve the API payload. |
| Full Context manifest scan | Deferred | Every manifest in scope still contributes to the operations fingerprint. Reducing rows visited would require a transactionally maintained summary with reconciliation across creation, replacement, deletion and legacy rows. |
| System Log per-file allocation | Resolved | The first two pages retain at most the required prefix per file. The query applies the existing global order after a file passes admission. |
| System Log full scan and deep offset | Deferred | Exact totals and diagnostics still require scanning selected objects. An early prototype sorting large prefixes twice increased the 50K-offset p50 from 1.32 to 1.60 seconds. Deep pages keep one global selection and retain memory proportional to the offset. |
| Monitoring routes, metrics and evidence | Retained | HTTP projection and conditional delivery, application orchestration, domain aggregation and hydration have different contracts. The largest modules still track related cases, including evidence grains and metric eligibility. |
| Test-only Monitoring projections | Resolved | Five Python projection modules have only test callers. They moved to test support, outside the shipped runtime. Serving page builders and their shared metric helpers remain domain-owned. |
| Assets and module dependencies | Retained | Assets and workspace entry points compose independently tested collaborators. Removing them would spread orchestration into routes. Domain and frontend import constraints have automated coverage. |
| Sources query lifecycle and CSS | Resolved | Full Sources and log-summary queries share polling and cancellation code while keeping their request and cache identities. Seven unused CSS tokens were removed. |
| Frontend server state and route loading | Retained | React Query owns invalidation, cancellation and retention. Existing lazy routes, virtualized tables and the Lineage worker remain in place. |
| Long-session query retention | Deferred | Monitoring has time-based retention and no fixed query-count cap. A short browser navigation sample cannot establish the retained heap after a long session. |
| DuckDB setup, readiness and publication | Retained | Managed per-request connections and read transactions preserve snapshot identity and allow maintenance to drain readers. Removing readiness or generation checks would change the publication contract. |
| Parallel Volume reason ordering | Deferred | Four-thread queries can emit the same candidate reasons in a different order. The 100K workload reproduced the ordering variation on both revisions. |
| HTTP 304, SQLite result cache and hydration | Retained | Conditional responses skip a result when its validator matches. Reused compact evidence can still require current-generation hydration. Cache state and invalidation remain observable independently of DuckDB. |
| Native ingestion and thread policy | Retained | Admission, revision checks and native typing serve separate correctness obligations. No new thread default or ingestion path was adopted. |
| Scheduler concurrency and resource contention | Deferred | The loop serializes its due-source refreshes. Same-source claims, publication isolation and cooperative shutdown have regression coverage. Performance under sustained scheduler backlog and real provider I/O needs a representative deployment workload. |
| Local HTTP trust | Resolved | Validate Host and mutation Origin before routes. The CLI and documented dev launch use direct peer addresses. Native requests, loopback IPv6 and the Vite path remain supported. |
| Secrets, source writes and recovery | Retained | Keep OS keyring references, loopback checks on sensitive paths, provider capability checks, revision guards, backup evidence and restart reconciliation. Live cloud service behavior and desktop keyring backends are outside deterministic fixtures. |
| CLI-to-Overview test isolation | Resolved | CLI tests restore launcher environment variables after each case. The previous leakage redirected a later Overview test to the CLI fixture's result-cache path. |
| Enterprise authentication and shared hosting | Not Applicable | The supported model is a direct local listener for a trusted workstation user. |
| Repository architecture and CI ownership | Resolved | The [architecture guide](architecture.md) owns the final structure and data lifecycle. Pull requests and main pushes run the platform matrix beside the Ubuntu release job. |

## Matched scale measurements

Windows 11, Python 3.11.9 and the same locked dependencies. Both revisions
read the same synthetic local data and use 100 rows per System Log page. Each
cell compares baseline → candidate. Context runs through the ASGI route.
System Log numbers measure the domain call before serializing the response.
The 100K System Log cell is one file, and the 10K and 1M cells use ten files.

| Workload | p50 ms | p95 ms | Peak RSS MiB | Process CPU s | Read MiB |
| --- | ---: | ---: | ---: | ---: | ---: |
| Context 10K | 127 → 55 | 290 → 236 | 180 → 168 | 1.2 → 0.8 | 19.7 → 19.8 |
| Context 100K | 1,180 → 797 | 1,497 → 902 | 246 → 170 | 9.6 → 6.4 | 262 → 262 |
| Context 1M | 10,431 → 8,140 | 10,835 → 8,325 | 983 → 170 | 41.4 → 32.5 | 1,815 → 1,815 |
| System Log 10K, first page | 78 → 65 | 157 → 103 | 176 → 169 | 0.6 → 0.6 | 26 → 26 |
| System Log 10K, offset 5K | 101 → 104 | 213 → 221 | 179 → 179 | 0.9 → 0.9 | 26 → 26 |
| System Log 100K, first page | 892 → 553 | 1,003 → 576 | 385 → 169 | 7.3 → 4.5 | 258 → 258 |
| System Log 100K, offset 50K | 1,319 → 1,065 | 1,942 → 1,206 | 399 → 398 | 10.9 → 8.7 | 258 → 258 |
| System Log 1M, first page | 11,127 → 5,836 | 11,529 → 6,015 | 386 → 169 | 31.3 → 17.5 | 967 → 967 |
| System Log 1M, offset 500K | 23,419 → 14,675 | 23,885 → 15,674 | 1,625 → 1,624 | 68.7 → 45.0 | 967 → 967 |

All nine payload hashes matched after dropping only the Context request clock.
Clock-free Context payloads were 970 bytes. System Log pages were about
98–101 kB in uncompressed JSON with raw records and file provenance included.
There were eight samples per smaller cell, four for Context at 1M and three
for System Log at 1M. Reported p95 values are nearest-rank sample estimates.
Process read counters include OS-cache traffic. The 1M read costs and deep
page memory remain capacity limits. [Reproduction commands](../scripts/benchmarks/README.md)

## Runtime and browser controls

- The 10K Registry route control used equal-depth archives on one volume and
  reversed the process order. Cold p50 was 739–745 → 675–726 ms and warm p50
  was 90–106 → 89–92 ms. The initial four-client cells ran more slowly on the
  candidate. These measurements qualify the one-client control and leave
  four-client latency as a limit. Fixed-scope records matched across revisions
  at each tested thread count.
- File-backed result-cache and publisher probes exercised warm 200, empty 304
  and a new ETag after commit. The 100K synthetic Freshness query reached
  4,456 ms p50 and sampled 208 MiB of spill with a 512 MiB DuckDB budget.
- Native ingestion at 1,024 and 10K records matched typed rows, provenance and
  six read models at one and four threads. Reversing process order gave
  1,018 → 1,016 ms and 2,423 → 2,353 ms p50 in the four-thread cells. This
  did not establish a thread default across workloads.
- In 12 interleaved Edge trials per revision, Sources cold readiness was
  215 → 233 ms p50 and 656 → 386 ms p95. It used six API requests, about
  231 kB of JS/CSS transfer and 5.1 MiB of sampled JS heap on both builds.
  Lineage cold rendering was 947 → 946 ms p50 on a populated local fixture.
  Projects warm navigation reused all fingerprinted JS/CSS.

## Verification scope

The focused Windows pass covered Host and Origin enforcement, CLI settings,
file-atomic log errors, Context fingerprint parity, release wiring and existing
log contracts. The CI smoke matrix exercises workspace startup, SPA serving,
path boundaries, DuckDB snapshot publication, Context and System Log on Windows
and macOS with Python 3.11/3.12 and on Ubuntu with Python 3.12. Ubuntu 3.11 runs
the complete release profile, including the installed-wheel smoke and browser
lifecycle suite. [Verification workflow](../.github/workflows/ci.yml)

Use the [Draft PR](https://github.com/datacoolie/datacoolie-studio/pull/3) for the
qualification checklist, CI outcomes and companion browser, registry and
ingestion receipts. Local synthetic evidence qualifies the measured workflows.
Large deep offsets, long-session browser retention and real provider latencies
remain outside the release performance envelope.
