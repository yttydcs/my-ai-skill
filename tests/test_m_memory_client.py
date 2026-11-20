import importlib.util
import json
import os
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from uuid import UUID, uuid5

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = Path(os.environ.get("M_MEMORY_CLIENT_TEST_SCRIPT", ROOT / "skills/m-memory/scripts/memory_client.py"))
CONTEXT = ROOT / "skills/m-context/scripts/context_loader.py"
spec = importlib.util.spec_from_file_location("memory_client", SCRIPT)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
LIB = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
REV = "33333333-3333-4333-8333-333333333333"


@pytest.fixture
def service(tmp_path):
    calls = []
    state = {"status": 200, "body": {"ok": True}}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.respond()

        def do_POST(self):
            self.respond()

        def respond(self):
            data = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            calls.append((self.command, self.path, json.loads(data) if data else None))
            self.send_response(state["status"])
            self.send_header("Content-Type", "application/json")
            if state["status"] == 302:
                self.send_header(
                    "Location", f"http://127.0.0.1:{self.server.server_port}/redirected"
                )
            self.end_headers()
            self.wfile.write(json.dumps(state["body"], ensure_ascii=False).encode())

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    (tmp_path / "token").write_text("synthetic-client-test-token")
    path = tmp_path / "binding.json"
    config = {
        "version": 1,
        "backend": "agent-memory",
        "url": f"http://127.0.0.1:{server.server_port}",
        "token_file": "token",
        "read_libraries": [LIB],
        "write_library": LIB,
        "allowed_source_libraries": [LIB],
        "budget_bytes": 4096,
        "indexes": {LIB: {"id": OTHER, "revision": REV, "method": "bm25"}},
        "context_libraries": {"local": LIB},
    }
    path.write_text(json.dumps(config), encoding="utf-8")
    yield module.MemoryClient(path), state, calls, path, server
    server.shutdown()
    thread.join(5)
    server.server_close()


def run_context(path, *args):
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    env.pop("M_MEMORY_BINDING", None)
    return subprocess.run(
        [sys.executable, str(CONTEXT), *args, "--memory-binding", str(path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=15,
        check=False,
    )


def test_search_carries_selected_scope_and_index_without_writes(service):
    client, _, calls, _, _ = service
    client.search("导出", category="requirements")
    method, path, body = calls[0]
    assert method == "POST" and path.endswith("/document-search")
    assert body == {
        "method": "bm25",
        "expected_index_revision": REV,
        "query": "导出",
        "target": "both",
        "metadata_filter": {"category": "requirements"},
        "budget_bytes": 4096,
        "allowed_source_libraries": [LIB],
    }
    assert len(calls) == 1


def test_capabilities_fixed_read_only_endpoint_without_library_discovery(service):
    client, state, calls, path, _ = service
    config = json.loads(path.read_text())
    config.update(read_libraries=[LIB, OTHER], write_library=None)
    path.write_text(json.dumps(config), encoding="utf-8")
    client = module.MemoryClient(path)
    state["body"] = {"document_search": {"object_revisions": {"response_echo": True}}}
    original = path.read_bytes()
    result = client.capabilities()
    assert result == state["body"]
    assert calls == [("GET", "/v1/capabilities", None)]
    assert path.read_bytes() == original


@pytest.mark.parametrize("status,body", [
    (302, {"redirect": True}), (403, {"detail": "forbidden"}),
    (200, {"oversized": "x" * 5000}),
])
def test_capabilities_preserves_budget_no_redirect_and_no_retry(service, status, body):
    client, state, calls, _, _ = service
    state.update(status=status, body=body)
    with pytest.raises(module.MemoryError):
        client.capabilities()
    assert calls == [("GET", "/v1/capabilities", None)]


def test_cli_capabilities_uses_bound_endpoint(service):
    _, state, calls, path, _ = service
    state["body"] = {"section_search": {"methods": ["fts"]}}
    p = subprocess.run(
        [sys.executable, str(SCRIPT), "--binding", str(path), "capabilities"],
        capture_output=True, text=True, encoding="utf-8", timeout=15,
    )
    assert p.returncode == 0, p.stderr
    assert json.loads(p.stdout) == state["body"]
    assert calls == [("GET", "/v1/capabilities", None)]


@pytest.mark.parametrize(
    "method,endpoint",
    [("fts", "search"), ("bm25", "document-search"),
     ("vector_exact", "search"), ("hybrid", "search"),
     ("bm25_vector", "document-search")],
)
def test_explicit_method_keeps_binding_scope_revision_and_budget(service, method, endpoint):
    client, _, calls, path, _ = service
    original = path.read_bytes()
    extra = {"metadata_filter": {"lifecycle": "current"}, "object_revisions": {OTHER: REV}}
    if method in {"vector_exact", "hybrid", "bm25_vector"}:
        extra.update(model_id="caller-selected", preprocessing_id="fixture-v1", query_vector=[1, 0])
    client.search("boundary", category="specs", method=method, limit=3, extra=extra)
    _, url, body = calls[0]
    assert url == f"/v1/libraries/{LIB}/section-indexes/{OTHER}/{endpoint}"
    assert body["method"] == method and body["expected_index_revision"] == REV
    assert body["limit"] == 3 and body["budget_bytes"] == 4096
    assert body["allowed_source_libraries"] == [LIB]
    assert body["metadata_filter"] == {"lifecycle": "current", "category": "specs"}
    assert body["object_revisions"] == {OTHER: REV}
    assert ("query" in body) == (method != "vector_exact")
    assert len(calls) == 1 and path.read_bytes() == original
    assert client.config["indexes"][LIB]["method"] == "bm25"


@pytest.mark.parametrize("options", [
    {"method": "auto"}, {"method": ""}, {"method": []},
    {"limit": 0}, {"limit": 51}, {"limit": True}, {"limit": "3"},
    {"limit": 3, "extra": {"limit": 10}},
    {"method": "fts", "extra": {"method": "bm25"}},
    {"method": "fts", "extra": {"budget_bytes": 9000}},
    {"method": "fts", "extra": {"allowed_source_libraries": [OTHER]}},
])
def test_explicit_search_rejects_invalid_or_conflicting_options_before_network(service, options):
    client, _, calls, _, _ = service
    with pytest.raises(module.MemoryError):
        client.search("boundary", **options)
    assert not calls


def test_selected_method_failure_never_retries_binding_default(service):
    client, state, calls, _, _ = service
    state.update(status=422, body={"detail": "unsupported_profile"})
    with pytest.raises(module.MemoryError) as caught:
        client.search("boundary", method="fts", limit=3)
    assert caught.value.status == 422
    assert len(calls) == 1 and calls[0][2]["method"] == "fts"


def test_cli_explicit_method_and_limit_with_selected_object(service):
    _, _, calls, path, _ = service
    p = subprocess.run(
        [sys.executable, str(SCRIPT), "--binding", str(path), "search", "身份 scope",
         "--method", "fts", "--limit", "3", "--category", "specs", "--body-stdin"],
        input=json.dumps({"object_revisions": {OTHER: REV}, "limit": 3}),
        capture_output=True, text=True, encoding="utf-8", timeout=15,
    )
    assert p.returncode == 0, p.stderr
    assert len(calls) == 1
    assert calls[0][2]["query"] == "身份 scope" and calls[0][2]["method"] == "fts"
    assert calls[0][2]["limit"] == 3 and calls[0][2]["object_revisions"] == {OTHER: REV}


@pytest.mark.parametrize(
    "path",
    [
        "../devices",
        "%2e%2e/devices",
        "objects?library=other",
        "//elsewhere",
        "objects\\..",
        "objects/#fragment",
    ],
)
def test_traversal_rejected_before_network(service, path):
    client, _, calls, _, _ = service
    with pytest.raises(module.MemoryError):
        client.request("GET", path)
    assert calls == []


def test_scope_budget_and_unguarded_archive_rejected(service):
    client, _, calls, _, _ = service
    for action in [
        lambda: client.read(REV, library=OTHER),
        lambda: client.search("x", extra={"allowed_source_libraries": [OTHER]}),
        lambda: client.request("GET", "objects", params={"libraries": [OTHER]}),
        lambda: client.search("x", extra={"budget_bytes": 9000}),
        lambda: client.search("x", extra={"method": "fts"}),
        lambda: client.commit(
            {"idempotency_key": "test-key", "operations": [{"action": "create"}]},
            archive=True,
        ),
        lambda: client.commit(
            {
                "idempotency_key": "test-key",
                "operations": [{"references": [{"target_library_id": OTHER}]}],
            }
        ),
    ]:
        with pytest.raises(module.MemoryError):
            action()
    assert not calls


def test_cas_and_lease_are_forwarded_unchanged(service):
    client, _, calls, _, _ = service
    body = {
        "idempotency_key": "one-logical-write",
        "operations": [
            {
                "action": "patch",
                "object_id": OTHER,
                "expected_revision": REV,
                "content": "保留人工摘要",
            }
        ],
        "lease_guard": {
            "name": "archive",
            "token": "synthetic-lease-token",
            "fence": 42,
        },
    }
    client.commit(body, archive=True)
    assert calls[0][2] == body


@pytest.mark.parametrize("status", [302, 403, 409, 503])
def test_errors_no_redirect_or_retry_and_no_cache(service, status):
    client, state, calls, path, _ = service
    state.update(status=status, body={"detail": "fixture_error"})
    before = set(path.parent.iterdir())
    with pytest.raises(module.MemoryError) as caught:
        client.read(OTHER)
    assert caught.value.status == status and len(calls) == 1
    assert set(path.parent.iterdir()) == before
    assert "synthetic-client-test-token" not in str(caught.value)


def test_oversized_response_and_revision_mismatch_fail(service):
    client, state, _, _, _ = service
    state["body"] = {"content": "x" * 5000}
    with pytest.raises(module.MemoryError, match="budget"):
        client.read(OTHER)
    state["body"] = {"revision": OTHER}
    with pytest.raises(module.MemoryError, match="revision changed"):
        client.read(OTHER, revision=REV)


def test_context_section_identity_and_no_local_fallback(service, tmp_path):
    _, state, calls, path, _ = service
    name = "部署偏好"
    state["body"] = {
        "kind": "source",
        "title": "context:" + name,
        "metadata": {"category": "context", "name": name},
        "revision": REV,
        "content": "# 部署\n只走私网\n## 端口\n8443\n# 其他\n不加载本节\n",
    }
    result = run_context(path, "load", name, "--section", "端口")
    assert result.returncode == 0, result.stderr
    assert "8443" in result.stdout and "其他" not in result.stdout
    assert str(uuid5(UUID(LIB), "m-context:" + name)) in calls[-1][1]
    assert REV in result.stderr and "local:" in result.stderr
    state.update(status=404, body={"detail": "object_not_found"})
    failed = run_context(path, "load", name)
    assert failed.returncode != 0 and failed.stdout == ""
    # Supplying file authority together with memory must fail before any request.
    count = len(calls)
    conflict = run_context(path, "load", name, "--docs-root", str(tmp_path))
    assert conflict.returncode != 0 and len(calls) == count


def test_context_discovery_reports_partial_page_and_scope(service):
    _, state, _, path, _ = service
    state["body"] = {
        "results": [
            {"kind": "source", "title": "context:部署偏好"},
            {"kind": "source", "title": "specs"},
        ],
        "truncated": True,
        "next_offset": 2,
    }
    result = run_context(path, "find", "部署")
    assert result.returncode == 0 and result.stdout.strip() == "local:部署偏好"
    assert "--offset 2" in result.stderr
    failed = run_context(path, "list", "--scope", "global")
    assert failed.returncode != 0 and not failed.stdout


def test_offline_context_does_not_use_local_files(service):
    _, _, _, path, server = service
    server.shutdown()
    server.server_close()
    result = run_context(path, "load", "missing")
    assert result.returncode != 0 and not result.stdout
    assert "no local fallback" in result.stderr


def test_read_only_and_multiple_libraries_require_explicit_choices(service):
    client, _, calls, path, _ = service
    config = client.config.copy()
    config.update(write_library=None, read_libraries=[LIB, OTHER])
    path.write_text(json.dumps(config), encoding="utf-8")
    selected = module.MemoryClient(path)
    with pytest.raises(module.MemoryError, match="read-only"):
        selected.commit(
            {"idempotency_key": "fixture-key", "operations": [{"action": "create"}]}
        )
    with pytest.raises(module.MemoryError, match="explicitly"):
        selected.search("x")
    assert not calls


@pytest.mark.parametrize(
    "url",
    [
        "http://192.0.2.1:8765",
        "https://user:secret@example.test",
        "https://example.test/path",
        "https://example.test?key=secret",
    ],
)
def test_unsafe_origin_rejected_before_reading_credentials(service, url):
    client, _, calls, path, _ = service
    config = {**client.config, "url": url, "token_file": "absent-token"}
    path.write_text(json.dumps(config), encoding="utf-8")
    with pytest.raises(module.MemoryError, match="HTTPS origin"):
        module.MemoryClient(path)
    assert not calls


@pytest.mark.parametrize(
    "value", [[], None, {"version": 1, "backend": "agent-memory", "url": 42}]
)
def test_malformed_binding_is_an_explicit_error(tmp_path, value):
    path = tmp_path / "binding.json"
    path.write_text(json.dumps(value), encoding="utf-8")
    with pytest.raises(module.MemoryError, match="invalid or unreadable"):
        module.MemoryClient(path)


def test_title_lookup_is_fixed_read_only_scoped_and_revision_bound(service):
    client, _, calls, path, _ = service
    path.write_text(json.dumps({**client.config, "write_library": None}), encoding="utf-8")
    readonly = module.MemoryClient(path)
    readonly.lookup_title("rules/export.md", target="source", index_revision=REV)
    method, endpoint, body = calls[0]
    assert (method, endpoint) == ("POST", "/v1/search")
    assert body == {"method":"exact", "query":"rules/export.md", "target":"source",
                    "index_config_revisions":{LIB:REV}, "read_libraries":[LIB],
                    "allowed_source_libraries":[LIB], "budget_bytes":4096, "limit":3}
    for kwargs in ({"library":OTHER}, {"index_revision":"invalid"}, {"target":"all"}):
        params={"target":"source", "index_revision":REV, **kwargs}
        with pytest.raises(module.MemoryError):readonly.lookup_title("rules/export.md", **params)
    assert len(calls)==1


@pytest.mark.parametrize('method,suffix',[('bm25','document-search'),('fts','search')])
def test_metadata_union_uses_distinct_read_only_endpoint_and_checks_echo(service,method,suffix):
    client,state,calls,path,_=service
    path.write_text(json.dumps({**client.config,'write_library':None}),encoding='utf-8')
    client=module.MemoryClient(path)
    selected=[{'category':'alpha'},{'category':'beta'}]
    state['body']={'results':[],'metadata_any':selected}
    client.search('needle',method=method,target='source',extra={'metadata_any':selected})
    assert calls[0][0]=='POST' and calls[0][1].endswith('/scoped/'+suffix)
    assert calls[0][2]['metadata_any']==selected and calls[0][2]['expected_index_revision']==REV
    state['body']={'results':[]}
    with pytest.raises(module.MemoryError,match='scope echo'):client.search('needle',extra={'metadata_any':selected})
    state['status']=404
    with pytest.raises(module.MemoryError):client.search('needle',extra={'metadata_any':selected})
    assert len(calls)==3  # no legacy-route or broader-query fallback


@pytest.mark.parametrize('conditions',[None,[],[{}],[{'a':1}]*17,{'a':1}])
def test_invalid_metadata_alternatives_never_make_a_request(service,conditions):
    client,_,calls,_,_=service
    with pytest.raises(module.MemoryError,match='metadata_any'):client.search('needle',extra={'metadata_any':conditions})
    assert not calls


def test_explicit_title_ranking_uses_ranked_route_and_requires_matching_policy(service):
    client,state,calls,_,_=service
    state['body']={'results':[],'rerank':'title-coverage-v1'}
    client.search('orchid irrigation',extra={'rerank':'title-coverage-v1'})
    assert calls[0][1].endswith('/ranked/document-search')
    state['body']={'results':[]}
    with pytest.raises(module.MemoryError,match='policy echo'):client.search('orchid irrigation',extra={'rerank':'title-coverage-v1'})
    with pytest.raises(module.MemoryError,match='document-ranking'):client.search('orchid',method='fts',extra={'rerank':'title-coverage-v1'})
    assert len(calls)==2


def test_source_first_search_is_explicit_scoped_read_only_and_never_falls_back(service):
    client,state,calls,path,_=service
    path.write_text(json.dumps({**client.config,'write_library':None}),encoding='utf-8')
    client=module.MemoryClient(path)
    conditions=[{'category':'rules'}]
    options={'representation':'source-first-v1','rerank':'title-coverage-v1','metadata_any':conditions}
    state['body']={'results':[],'representation':'source-first-v1','rerank':'title-coverage-v1','metadata_any':conditions}
    client.search('orchid',target='source',extra=options)
    assert calls[0][1].endswith('/source/document-search') and calls[0][2]['expected_index_revision']==REV
    state['body'].pop('representation')
    with pytest.raises(module.MemoryError,match='representation echo'):client.search('orchid',extra=options)
    with pytest.raises(module.MemoryError,match='document ranking'):client.search('orchid',method='fts',extra={'representation':'source-first-v1'})
    state['status']=404
    with pytest.raises(module.MemoryError):client.search('orchid',extra=options)
    assert len(calls)==3


def test_source_first_title_lookup_preserves_exact_revision_and_duplicate_handling(service):
    client,state,calls,_,_=service
    state['body']={'method':'exact','representation':'source-first-v1','source_read':'ambiguous','results':[]}
    client.lookup_title('rules/export.md',target='source',index_revision=REV,source_first=True)
    assert calls[0][1]=='/v1/source/search'
    assert calls[0][2]['index_config_revisions']=={LIB:REV} and calls[0][2]['representation']=='source-first-v1'
    state['body'].pop('representation')
    with pytest.raises(module.MemoryError,match='representation echo'):client.lookup_title('rules/export.md',target='source',index_revision=REV,source_first=True)
    with pytest.raises(module.MemoryError):client.lookup_title('rules/export.md',target='source',index_revision=REV,source_first='yes')
    assert len(calls)==2
