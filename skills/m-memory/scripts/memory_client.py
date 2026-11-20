"""Bound, cache-free Agent Memory client. Requires only Python's standard library."""

from __future__ import annotations

import argparse
import json
import os
import ssl
import sys
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import (
    HTTPRedirectHandler,
    HTTPSHandler,
    ProxyHandler,
    Request,
    build_opener,
)
from uuid import UUID


class MemoryError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def uuid(value):
    try:
        return str(UUID(value))
    except (ValueError, TypeError, AttributeError):
        raise MemoryError("binding or request contains an invalid UUID") from None


class MemoryClient:
    def __init__(self, binding):
        self.path = Path(binding).expanduser().resolve()
        try:
            self.config = json.loads(self.path.read_text(encoding="utf-8-sig"))
            c = self.config
            if c.get("version") != 1 or c.get("backend") != "agent-memory":
                raise MemoryError("binding requires version=1 and backend=agent-memory")
            self.url = c["url"].rstrip("/")
            endpoint = urlsplit(self.url)
            if (
                endpoint.scheme not in {"http", "https"}
                or not endpoint.hostname
                or endpoint.username
                or endpoint.password
                or endpoint.query
                or endpoint.fragment
                or endpoint.path
                or (
                    endpoint.scheme == "http"
                    and endpoint.hostname not in {"127.0.0.1", "localhost", "::1"}
                )
            ):
                raise MemoryError(
                    "binding requires an HTTPS origin (HTTP only on loopback)"
                )
            self.read_libraries = [uuid(x) for x in c["read_libraries"]]
            self.write_library = (
                uuid(c["write_library"]) if c.get("write_library") else None
            )
            self.sources = [uuid(x) for x in c["allowed_source_libraries"]]
            if not self.read_libraries or not set(self.sources) <= set(
                self.read_libraries
            ):
                raise MemoryError(
                    "source libraries must be explicitly selected read libraries"
                )
            self.budget = c["budget_bytes"]
            if type(self.budget) is not int or not 256 <= self.budget <= 65536:
                raise MemoryError("budget_bytes must be between 256 and 65536")
            self.token_path = self.resolve_file(c["token_file"])
            self.ca_path = self.resolve_file(c["ca_file"]) if c.get("ca_file") else None
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            raise MemoryError(
                "invalid or unreadable memory binding; no local fallback"
            ) from None

    def resolve_file(self, value):
        path = Path(value).expanduser()
        return path if path.is_absolute() else self.path.parent / path

    def library(self, selected=None, *, write=False):
        if write and self.write_library is None:
            raise MemoryError(
                "binding is read-only; select an authorized write target explicitly"
            )
        if selected is None:
            if write:
                selected = self.write_library
            elif len(self.read_libraries) == 1:
                selected = self.read_libraries[0]
            else:
                raise MemoryError(
                    "select --library explicitly when reading multiple libraries"
                )
        selected = uuid(selected)
        if (write and selected != self.write_library) or (
            not write and selected not in self.read_libraries
        ):
            raise MemoryError("library is outside the selected binding scope")
        return selected

    def _scope(self, value):
        if isinstance(value, dict):
            for key, item in value.items():
                if (
                    key in {"source_library_id", "target_library_id"}
                    and uuid(item) not in self.sources
                ):
                    raise MemoryError(
                        "dependency/reference library is outside selected sources"
                    )
                if key in {"read_libraries", "allowed_source_libraries", "libraries"}:
                    values = item if isinstance(item, list) else [item]
                    if not {uuid(x) for x in values} <= set(self.sources):
                        raise MemoryError(
                            "request expands the configured library scope"
                        )
                if key == "budget_bytes" and (
                    type(item) is not int or not 256 <= item <= self.budget
                ):
                    raise MemoryError("request exceeds the configured byte budget")
                self._scope(item)
        elif isinstance(value, list):
            for item in value:
                self._scope(item)

    def request(self, method, suffix, *, library=None, body=None, params=None):
        # Only library-relative API paths; no origin overrides or encoded traversal.
        pieces = suffix.split("/")
        if (
            not suffix
            or suffix.startswith("/")
            or any(p in {"", ".", ".."} for p in pieces)
            or any(c in suffix for c in "%?#\\")
            or any(ord(c) < 32 for c in suffix)
        ):
            raise MemoryError("request path must be a library-relative API path")
        search = method == "POST" and pieces[-1] in {"search", "document-search"}
        selected = self.library(library, write=method != "GET" and not search)
        query = dict(params or {})
        self._scope(query)
        self._scope(body)
        if method == "GET":
            query.setdefault("allowed_source_libraries", self.sources)
            query.setdefault("budget_bytes", self.budget)
            if pieces[-1] == "references":
                query.setdefault("libraries", self.sources)
        if search:
            body = dict(body or {})
            body.setdefault("allowed_source_libraries", self.sources)
            body.setdefault("budget_bytes", self.budget)
        return self._send(
            method, f"/v1/libraries/{selected}/{suffix}", body=body, params=query
        )

    def capabilities(self):
        # Fixed read-only endpoint: no arbitrary root paths or library discovery.
        return self._send("GET", "/v1/capabilities")

    def lookup_title(self, title, *, library=None, target, index_revision, source_first=False):
        """Explicit title equality; no guessed endpoint, scope or query fallback."""
        selected = self.library(library)
        if not isinstance(title, str) or not title.strip() or len(title) > 300:
            raise MemoryError("title must contain 1..300 characters")
        if target not in {"source", "derived", "both"}:
            raise MemoryError("explicit source/derived target required")
        if type(source_first) is not bool:raise MemoryError("source_first must be explicit boolean")
        body = {"method": "exact", "query": title, "read_libraries": [selected],
                "allowed_source_libraries": self.sources, "target": target,
                "index_config_revisions": {selected: uuid(index_revision)},
                "limit": 3, "budget_bytes": self.budget}
        self._scope(body)
        if source_first:body['representation']='source-first-v1'
        result=self._send("POST", "/v1/source/search" if source_first else "/v1/search", body=body)
        if source_first and (not isinstance(result,dict) or result.get('representation')!='source-first-v1'):
            raise MemoryError('source representation echo mismatch; no excerpt substituted')
        return result

    def _send(self, method, path, *, body=None, params=None):
        try:
            token = self.token_path.read_text(encoding="utf-8").strip()
            if not token:
                raise MemoryError("empty device token")
            context = ssl.create_default_context(
                cafile=str(self.ca_path) if self.ca_path else None
            )
            opener = build_opener(
                ProxyHandler({}), HTTPSHandler(context=context), NoRedirect()
            )
            url = f"{self.url}{path}"
            if params:
                url += "?" + urlencode(params, doseq=True)
            data = (
                None
                if body is None
                else json.dumps(body, ensure_ascii=False).encode("utf-8")
            )
            req = Request(
                url,
                data=data,
                method=method,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                },
            )
            with opener.open(req, timeout=30) as response:
                raw = response.read(self.budget + 1)
            if len(raw) > self.budget:
                raise MemoryError(
                    "response exceeds binding budget; narrow the read or explicitly adjust budget; a write may have committed, reconcile before retrying"
                )
            return json.loads(raw) if raw else None
        except HTTPError as exc:
            # Keep structured service errors, but never echo URLs or credential headers.
            raw = exc.read(self.budget)
            try:
                detail = json.loads(raw)
            except (ValueError, UnicodeError):
                detail = "non-JSON service error"
            raise MemoryError(
                f"HTTP {exc.code}: {json.dumps(detail, ensure_ascii=False)}", exc.code
            ) from None
        except (URLError, OSError, ValueError) as exc:
            raise MemoryError(
                f"memory operation unavailable ({type(exc).__name__}); no local fallback; a write may have committed, reconcile before retrying"
            ) from None

    def search(
        self, query, *, library=None, target="both", category=None,
        method=None, limit=None, extra=None,
    ):
        selected = self.library(library)
        index = self.config.get("indexes", {}).get(selected)
        if not index:
            raise MemoryError("selected library has no configured search index")
        method = index["method"] if method is None else method
        if method not in ("bm25", "fts", "vector_exact", "hybrid", "bm25_vector"):
            raise MemoryError("select a supported search method explicitly")
        if limit is not None and (type(limit) is not int or not 1 <= limit <= 50):
            raise MemoryError("search limit must be an integer between 1 and 50")
        endpoint = "document-search" if method in {"bm25", "bm25_vector"} else "search"
        body = dict(extra or {})
        alternatives = body.get("metadata_any")
        if "metadata_any" in body:
            if not isinstance(alternatives,list) or not 1<=len(alternatives)<=16 or any(not isinstance(item,dict) or not item for item in alternatives):
                raise MemoryError("metadata_any requires 1..16 nonempty conditions")
            # A distinct read-only route fails on older servers instead of
            # silently ignoring an unknown filter field and widening the read.
            endpoint = "scoped/" + endpoint
        rerank=body.get("rerank","none")
        if rerank not in ("none","title-coverage-v1"):
            raise MemoryError("unsupported explicit reranking policy")
        if rerank != "none":
            if method not in ("bm25","bm25_vector"):raise MemoryError("title reranking requires a document-ranking method")
            endpoint = "ranked/document-search"
        representation=body.get('representation','snippets')
        if representation not in ('snippets','source-first-v1'):raise MemoryError('unsupported source representation')
        if representation!='snippets':
            if method not in ('bm25','bm25_vector'):raise MemoryError('source-first representation requires document ranking')
            endpoint='source/document-search'
        # Explicit options may add vectors/filters, but cannot replace binding identity.
        reserved = {"method", "expected_index_revision", "query", "target"}
        if reserved & body.keys():
            raise MemoryError(
                "search options cannot override method, index revision, query or target"
            )
        if limit is not None:
            if "limit" in body and body["limit"] != limit:
                raise MemoryError("search limit conflicts with extra options")
            body["limit"] = limit
        body.update(
            method=method,
            expected_index_revision=uuid(index["revision"]),
            target=target,
        )
        if method != "vector_exact":
            body["query"] = query
        if category:
            body["metadata_filter"] = {
                **body.get("metadata_filter", {}),
                "category": category,
            }
        result = self.request(
            "POST",
            f"section-indexes/{uuid(index['id'])}/{endpoint}",
            library=selected,
            body=body,
        )
        if alternatives is not None and (not isinstance(result,dict) or
            json.dumps(result.get("metadata_any"),sort_keys=True)!=json.dumps(alternatives,sort_keys=True)):
            raise MemoryError("metadata scope echo mismatch; no wider result accepted")
        if rerank != "none" and (not isinstance(result,dict) or result.get("rerank")!=rerank):
            raise MemoryError("reranking policy echo mismatch; no alternative accepted")
        if representation!='snippets' and (not isinstance(result,dict) or result.get('representation')!=representation):
            raise MemoryError('source representation echo mismatch; no excerpt substituted')
        return result

    def read(self, object_id, *, library=None, revision=None):
        result = self.request("GET", f"objects/{uuid(object_id)}", library=library)
        if revision and result["revision"] != uuid(revision):
            raise MemoryError("object revision changed; reread and reconcile", 409)
        return result

    def commit(self, body, *, library=None, archive=False):
        if (
            not isinstance(body, dict)
            or not body.get("idempotency_key")
            or not body.get("operations")
        ):
            raise MemoryError(
                "commit requires caller-selected idempotency_key and nonempty operations"
            )
        if archive and not body.get("lease_guard"):
            raise MemoryError("archive commit requires lease_guard")
        return self.request("POST", "commits", library=library, body=body)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binding", default=os.environ.get("M_MEMORY_BINDING"))
    parser.add_argument("--library")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser(
        "capabilities", help="Read protocol capabilities from the bound origin"
    )
    commands.add_parser(
        "check", help="Verify selected library access; prints no credentials"
    )
    search = commands.add_parser("search")
    search.add_argument("query")
    search.add_argument(
        "--target", choices=["source", "derived", "both"], default="both"
    )
    search.add_argument("--category")
    search.add_argument(
        "--method", choices=["bm25", "fts", "vector_exact", "hybrid", "bm25_vector"],
        help="Explicit method for this request; otherwise use the binding default",
    )
    search.add_argument("--limit", type=int, help="Maximum candidate objects (1..50)")
    search.add_argument(
        "--body-stdin",
        action="store_true",
        help="Extra search options, including caller-generated vectors",
    )
    read = commands.add_parser("read")
    read.add_argument("object_id")
    read.add_argument("--revision")
    commit = commands.add_parser(
        "commit", help="Read the complete CAS bundle from stdin"
    )
    commit.add_argument("--archive", action="store_true")
    request = commands.add_parser(
        "request", help="Library-relative JSON API, including leases and provenance"
    )
    request.add_argument("method", choices=["GET", "POST", "PUT", "PATCH", "DELETE"])
    request.add_argument("path")
    request.add_argument("--body-stdin", action="store_true")
    request.add_argument("--query", action="append", default=[])
    args = parser.parse_args(argv)
    try:
        if not args.binding:
            raise MemoryError(
                "select --binding or project M_MEMORY_BINDING; no implicit library"
            )
        client = MemoryClient(args.binding)
        if args.command == "capabilities":
            result = client.capabilities()
        elif args.command == "check":
            # Metadata only; this does not load all documents or build any index.
            result = client.request("GET", "section-indexes", library=args.library)
        elif args.command == "search":
            result = client.search(
                args.query,
                library=args.library,
                target=args.target,
                category=args.category,
                method=args.method,
                limit=args.limit,
                extra=json.load(sys.stdin) if args.body_stdin else None,
            )
        elif args.command == "read":
            result = client.read(
                args.object_id, library=args.library, revision=args.revision
            )
        elif args.command == "commit":
            result = client.commit(
                json.load(sys.stdin), library=args.library, archive=args.archive
            )
        else:
            params = {}
            for item in args.query:
                key, sep, value = item.partition("=")
                if not sep or not key:
                    raise MemoryError("query requires KEY=VALUE")
                params.setdefault(key, []).append(
                    int(value) if key == "budget_bytes" else value
                )
            if "budget_bytes" in params:
                if len(params["budget_bytes"]) != 1:
                    raise MemoryError("provide budget_bytes once")
                params["budget_bytes"] = params["budget_bytes"][0]
            result = client.request(
                args.method,
                args.path,
                library=args.library,
                params=params,
                body=json.load(sys.stdin) if args.body_stdin else None,
            )
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except (MemoryError, OSError, ValueError, KeyError, TypeError) as exc:
        message = (
            str(exc)
            if isinstance(exc, MemoryError)
            else f"invalid input ({type(exc).__name__})"
        )
        print(f"m-memory: {message}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8")
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    raise SystemExit(main())
