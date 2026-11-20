# Project binding and client

Select one binding once in the project's AGENTS.md (an absolute path, or a path resolved relative to that declared project root). Carry that path across its worktrees explicitly. Alternatively set `M_MEMORY_BINDING` for the current project process, not globally across unrelated projects. `--binding` / `--memory-binding` override that environment setting. Do not discover bindings by walking parents or selecting the first reachable library.

The binding stores connection and scope configuration only, not knowledge. Each device uses its own token file and trusted public CA. Relative file paths resolve relative to the binding file. Keep credentials and machine-specific bindings out of pushable repositories.

```json
{
  "version": 1,
  "backend": "agent-memory",
  "url": "https://memory.example:8443",
  "token_file": "device-token",
  "ca_file": "root.crt",
  "read_libraries": ["PROJECT_LIBRARY_UUID"],
  "write_library": "PROJECT_LIBRARY_UUID",
  "allowed_source_libraries": ["PROJECT_LIBRARY_UUID"],
  "budget_bytes": 8192,
  "indexes": {
    "PROJECT_LIBRARY_UUID": {
      "id": "INDEX_UUID", "revision": "INDEX_REVISION_UUID", "method": "bm25"
    }
  },
  "context_libraries": {"local": "PROJECT_LIBRARY_UUID"}
}
```

Choose actual UUIDs from the owner's selected libraries and index configuration. `write_library` may be null for read-only use. Multiple read libraries require explicit `--library`; there is no automatic all-library search or ranking/precedence. Context scope mappings must belong to the selected read libraries. A separate binding can select a personal library as the write target. Selecting global scope does not authorize writes to a read-only preference library.

The standalone helper requires Python 3.10+ and only its standard library:

```text
python <m-memory>/scripts/memory_client.py --binding <binding.json> check
python <m-memory>/scripts/memory_client.py --binding <binding.json> capabilities
python <m-memory>/scripts/memory_client.py --binding <binding.json> search "export timeout" --category requirements
python <m-memory>/scripts/memory_client.py --binding <binding.json> search "export timeout" --category requirements --target source --limit 2
python <m-memory>/scripts/memory_client.py --binding <binding.json> search "EXPORT_TIMEOUT" --category specs --method fts --limit 3
python <m-memory>/scripts/memory_client.py --binding <binding.json> read <object-uuid> --revision <observed-revision>
python <m-memory>/scripts/memory_client.py --binding <binding.json> commit
```

Read-only tool adapters should expose the existing `target` choice (`source`, `derived`, `both`) and selected `object_revisions`, so callers can read primary rules and resolve missing clauses within an observed document. Preserve the selected method, library, revisions and budgets; narrowing a target is explicit, not an automatic fallback. Do not make a tool's reduced parameter surface force repeated whole-library discovery.

A conversational adapter can report task-local new/repeated section identities beside the original question to help the caller notice repeated evidence. Keep only identities in process memory, separate this feedback from source content, and retain the actual results. A count of new spans is not a semantic sufficiency score or proof of absence; index sequence watermarks are not object counts. Such feedback belongs to the adapter, not the storage service or a persistent reading cache.

An optional reviewed-answer client can use the scope-safe claim contract in [retrieval](retrieval.md#scope-safe-answer-review): validate original-question references, read evidence references and bounded-uncertainty fields before rendering. The [pi helper](reviewed-client.md) annotates source spans with explicit IDs, resolves them to actual evidence, and counts on-demand protocol reads; it does not ask the model to copy quotes or count result positions. Further reads require independent reviewer authorization tied to an actual evidence gap. Do not silently trim or rewrite an overbroad model answer and then call it reviewed; reject the draft and revise it explicitly. Neither this contract nor a transport schema bypasses library permissions, revision checks or the need to review meaning. The ordinary `memory_client.py` does not start a model or reviewer.

`commit` reads a JSON bundle from stdin. Keep the exact request and idempotency key in the active session for uncertain-result reconciliation; do not save a permanent local knowledge replica. The local Agent authors source/summary content and provides CAS revisions. The helper does not generate summaries, decide when to write, or automatically retry. Use `commit --archive` for closeout commits; it requires an explicit lease guard.

```json
{
  "idempotency_key": "unique-logical-write-key",
  "operations": [
    {"action": "patch", "object_id": "SOURCE_UUID", "expected_revision": "READ_SOURCE_REVISION", "content": "Updated requirement"},
    {"action": "patch", "object_id": "SUMMARY_UUID", "expected_revision": "READ_SUMMARY_REVISION", "content": "Updated summary", "dependencies": [{"source_library_id": "PROJECT_LIBRARY_UUID", "source_object_id": "SOURCE_UUID"}]}
  ]
}
```

New source creation uses `action:create`, a client UUID, `kind:source`, title, content and metadata such as `{"category":"specs"}`. New summaries use `kind:derived` and explicit dependencies. No current-document update solely because a fix finished. Indexes are separately configured maintenance, not side effects of search.

`capabilities` reads only `/v1/capabilities` on the bound origin with the same credential, TLS, no-redirect and response-budget protections. It does not enumerate libraries or change selected scope. Use it when a retrieval feature requires advertised protocol support; `check` remains selected-library index discovery.

For bounded source sections, provenance, history and leases use the JSON `request` command with a library-relative suffix. It cannot select a different service origin:

```text
... request GET objects/<object-uuid>/trace --query depth=1
... request GET objects/<object-uuid>/references --query direction=outgoing
... request GET section-indexes/<index-uuid>/objects/<object-uuid> --query expected_revision=<revision> --query offset=0 --query limit=3
... request POST locks/archive/acquire --body-stdin
```

Supply the server's lease TTL payload, then include its token/fence/name in each protected commit; renew/release via the documented runtime API. Do not remove the guard after a failure. `request --body-stdin` accepts full search payloads for advanced strategies. `search` uses the binding's method by default; `--method` explicitly selects a method for this call without changing the binding, index, scope or byte budget. All five section/document methods are supported, but their required vectors/model fields and server capabilities must already be satisfied; the client never generates embeddings or falls back. `--limit` bounds candidates from 1 to 50; a conflicting limit in stdin is rejected. `search --body-stdin` accepts extra fields such as metadata filters, caller-computed vectors and object_revisions; it cannot override method, index revision, query or target. The API's method/profile/coverage validation remains authoritative.

The client enforces configured library/source/response-budget boundaries, disables proxy environment inheritance and redirects, verifies TLS, and never caches knowledge. An oversized response fails explicitly; narrow the read to sections or deliberately change the configured budget. A failed or lost write response can have committed: inspect current state/receipt or replay the identical still-live idempotency key, never blindly issue a fresh key. For attachments use the existing `agent-memory request --binary-file/--output` transport with the same explicit binding URL/CA/device and selected library; do not use downloaded attachments as a text knowledge mirror.

For explicitly selected metadata alternatives, search stdin accepts `metadata_any` with 1..16 nonempty JSONB containment conditions. They are ORed, then ANDed with `metadata_filter`, selected libraries/target, current revisions and permissions. BM25 corpus statistics use the same filtered set. The client uses the distinct scoped/search or scoped/document-search path and checks the actual filter echo, preventing silent widening on an older service.

Document search may explicitly add `rerank: "title-coverage-v1"`; this uses ranked/document-search, checks its policy echo, and prioritizes title-token coverage and specificity within at most 1000 existing method candidates. It does not build another index or run a model, and cannot repair first-stage misses. Without the option, ordinary ranking remains selected.

Opt-in `representation: "source-first-v1"` uses source/document-search for document ranking. It retains the same method, scope and revision guards, returns a bounded original prefix for the first candidate, and retains at most 384 UTF-8 bytes of each other candidate's current matched section. These `section_excerpt` rows retain section identity and character bounds; an identity-only `locator` has no body evidence. Original byte bounds, total bytes and an actual next cursor describe the primary original's coverage. The response, including all excerpts, identities and wrappers, shares the caller's existing byte budget. Programmatic `lookup_title(..., source_first=True)` uses `/v1/source/search` with the explicitly selected exact-index configuration revision. Only a unique untruncated title result acquires an original; duplicate titles remain locators. Both paths require the representation echo; unsupported services fail without substituting a different representation or expanding the budget.

For bounded original reads, GET objects/<uuid>/chunk starts at byte zero or its returned next_start_byte. Compare the returned object/revision with the observed identity before using the UTF-8 chunk; this endpoint has no expected_revision query guard. The reviewed helper performs these checks. Programmatic lookup_title uses exact title equality, an explicit compatible index-config revision and the selected read library; it does not enable arbitrary root endpoints or scope discovery.

For reviewed-answer title navigation, the binding may additionally select `title_index_config_revisions: {"<selected-read-library-uuid>": "<exact-config-revision-uuid>"}`. This is an explicit configuration pin, not a content cache. The helper uses it instead of discovering index-configs once in every task; each actual lookup still sends the expected exact configuration revision for server validation. A stale, incompatible, unavailable or unauthorized configuration fails without rediscovery or method fallback. Omit this map to retain task-local discovery. Every mapped library must already be in the selected read libraries; no library or index configuration is created or expanded.

## Named contexts

With a service binding, m-context chooses only the requested local/global mapping. `auto` selects local when configured, otherwise global; missing context, section, TLS, or authorization errors do not fall through to another library or to files. Listing/find return one bounded page; continue only when needed using the reported offset.

Store a context as a source object with ID `uuid5(UUID(library_id), "m-context:" + exact_name)`, title `context:<exact_name>`, and metadata `{"category":"context","name":"<exact_name>"}`. Use m-context's name validation and exact casing; `#section` remains a read selector. Deterministic identity avoids duplicate named contexts across devices; create collisions and updates still require normal CAS reconciliation. Agent saves/edits using the generic commit operation, reading existing content/revision first and preserving unrelated sections. Ordinary specs use their own durable IDs, not this naming convention.

The service has no field-level secret exclusion from generated text indexes. Existing credential-bearing contexts stay at their existing authority until the user explicitly accepts migration/storage/indexing scope; no automatic import.
