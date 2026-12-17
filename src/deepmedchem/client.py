from __future__ import annotations

import asyncio
import json
import os
import time
import warnings
from collections.abc import AsyncIterator, Iterator
from copy import deepcopy
from threading import Lock
from typing import Any

import httpx

from . import __version__
from .auto import auto_options, require_auto, routing_database, similarity_plan
from .config import (
    DEFAULT_API_URL,
    DEFAULT_PROFILES,
    CredentialSource,
    configured_on_prem_url,
    load_config,
    on_prem_origin,
    resolve_api_key,
    resolve_profile,
)
from .databases import resolve_database, retired_database_message
from .models import (
    Page,
    RunEvent,
    RunItem,
    RunResource,
    SampleResult,
    SearchResult,
    SelectionEstimate,
    SelectionResult,
    SelectionValidation,
    SubstructureResult,
    Usage,
)
from .query_schema import QueryNode, StructureQuery
from .selection import Run, Selection
from .subsets import sample_selection, search_filters, similarity_selection

USAGE_PATH = "/api/v2/usage"


def _calculation_payload(mode: str) -> dict[str, str]:
    if not isinstance(mode, str) or mode not in {"original", "deprotected"}:
        raise ValueError("calculation_mode must be 'original' or 'deprotected'")
    return {} if mode == "original" else {"calculation_mode": mode}


class DeepMedChemError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        code: str = "client_error",
        status_code: int | None = None,
        request_id: str | None = None,
        retryable: bool = False,
        field: str | None = None,
        details: Any = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.request_id = request_id
        self.retryable = retryable
        self.field = field
        self.details = details


class RetiredDatabaseError(DeepMedChemError, ValueError):
    """The platform API does not serve a database that classic CHEESE Search used to."""


class UnsupportedOnPremError(DeepMedChemError, ValueError):
    """The requested operation is unavailable on the selected on-prem deployment."""


class _SiteLibraries:
    """One snapshot of the installed site's V2 and optional clustered indexes."""

    def __init__(self, native, legacy, error):
        self.native = {row["database_id"].casefold() for row in native.get("libraries", [])}
        self.legacy = {
            row["database_id"].casefold(): row
            for row in legacy
            if row["database_id"].casefold() not in self.native
        }
        self.error = error

    def catalog(self, native):
        if self.error is not None:
            return {**native, "legacy_catalog_error": str(self.error)}
        if self.legacy:
            libraries = list(native.get("libraries", [])) + deepcopy(list(self.legacy.values()))
            return {**native, "libraries": libraries}
        return native

    def route(self, ids, path, body):
        for database in ids:
            key = database.casefold()
            if key in self.native:
                continue
            if self.error is not None:
                raise self.error
            if key in self.legacy:
                return _legacy_query(self.legacy[key], path, body)
        return None


def _legacy_query(row, path, body):
    database = row["database_id"]
    fields = {"query_smiles", "database_id", "limit", "scorer", "include_synthons"}
    if (
        path not in {"/api/v2/search", "/api/v2/search_cheese"}
        or body.get("include_synthons")
        or body.keys() - fields
    ):
        raise UnsupportedOnPremError(
            f"{database} supports only single-library, unfiltered similarity search.",
            code="capability_unavailable",
            field="database",
        )
    method = body.get("scorer", "morgan")
    limit = body["limit"]
    capabilities = row["capabilities"]
    supported = capabilities.get("search_cheese") or []
    if not ((method == "morgan" and capabilities.get("search") is True) or method in supported):
        raise UnsupportedOnPremError(
            f"{database} does not offer {method} legacy similarity search.",
            code="capability_unavailable",
            field="method",
        )
    maximum = row.get("limits", {}).get("sync_search_results", 200)
    if type(limit) is not int or not 1 <= limit <= maximum:
        raise ValueError(f"{database} accepts a legacy result limit from 1 to {maximum}.")
    return {
        "database_id": row["database_id"],
        "mode": method,
        "query_smiles": body["query_smiles"],
        "limit": limit,
    }


def _legacy_result(query, response):
    database = query["database_id"]
    return {
        **response,
        "database_id": database,
        "scorer": query["mode"],
        "metric": "Classic similarity",
        "results": [dict(row, database_id=database) for row in response["results"]],
    }


def _reject_durable_only(operation: str, **arguments: Any) -> None:
    given = [name for name, value in arguments.items() if value is not None]
    if given:
        raise UnsupportedOnPremError(
            f"{operation}: {', '.join(given)} only applies to hosted durable runs. An "
            "on_prem=True client searches each query with its own synchronous request, so "
            "there is no server-side run to save, poll or resume; drop the argument.",
            code="unsupported_on_prem",
            field=given[0],
        )


def _site(
    api_key: str | None,
    api_url: str | None,
    *,
    guest: bool,
    profile: str | None,
    credential_provider: CredentialSource | None,
    on_prem: bool,
) -> tuple[str, str | None, bool]:
    """Resolve the site, token and mode without reading hosted settings in on-prem mode."""

    site = configured_on_prem_url()
    if site is not None:
        if api_url is not None and api_url.rstrip("/") != site:
            raise ValueError("api_url conflicts with DEEPMEDCHEM_ON_PREM_URL")
        api_url = site
        on_prem = True
    elif (
        api_url is not None
        and api_key is None
        and not guest
        and profile is None
        and credential_provider is None
        and api_url.rstrip("/") not in {item.api_url for item in DEFAULT_PROFILES.values()}
    ):
        on_prem = True
    if not on_prem:
        config = load_config()
        selected_profile = resolve_profile(profile, config)
        selected = config.profile(selected_profile)
        url = api_url or selected.api_url or DEFAULT_API_URL
        token = _credentials(api_key, credential_provider, profile=selected_profile, guest=guest)
        return url, token, False
    if not api_url or not api_url.startswith(("http://", "https://")):
        raise ValueError("on_prem=True requires api_url, the on-prem site's http(s) URL")
    if guest or profile is not None or credential_provider is not None:
        raise ValueError(
            "on_prem=True cannot be combined with guest, profile or credential_provider"
        )
    return on_prem_origin(api_url, "on_prem=True api_url"), api_key or None, True


def _sent_database_ids(value: Any) -> Iterator[str]:
    """Yield every ``database_id`` in a request body (search, selection or run template)."""

    if isinstance(value, dict):
        for key, item in value.items():
            if key == "database_id" and isinstance(item, str):
                yield item
            elif key == "databases" and isinstance(item, list):
                yield from (database for database in item if isinstance(database, str))
            else:
                yield from _sent_database_ids(item)
    elif isinstance(value, list):
        for item in value:
            yield from _sent_database_ids(item)


def _retired_database_message(response: httpx.Response, code: str, field: Any) -> str | None:
    """Explain a "not served" answer about a retired classic CHEESE catalogue, else ``None``.

    "Not served" is ``unavailable_library``, or ``capability_unavailable`` on the database
    field (selections and runs, until they move to ``unavailable_library``). An operation
    that a served database does not support names another field and is never rewritten.
    """

    if code != "unavailable_library" and not (
        code == "capability_unavailable" and field == "database.database_id"
    ):
        return None
    try:
        sent = json.loads(response.request.content or b"null")
    except (RuntimeError, ValueError):
        return None
    for database_id in _sent_database_ids(sent):
        message = retired_database_message(database_id)
        if message:
            return message
    return None


def _credentials(
    api_key: str | None,
    credential_provider: CredentialSource | None = None,
    *,
    profile: str = "default",
    guest: bool = False,
) -> str | None:
    if guest:
        if api_key is not None or credential_provider is not None:
            raise ValueError("guest=True cannot be combined with api_key or credential_provider")
        return None
    return resolve_api_key(api_key, credential_provider, profile=profile) or None


SIGNUP_URL = "https://cheese.deepmedchem.com/"


def _warn_guest_deprecated(guest: bool) -> None:
    if guest:
        warnings.warn(
            "guest=True is deprecated: the hosted DeepMedChem API no longer has a guest tier, "
            "so a client without an API key cannot send requests. Create a free account at "
            f"{SIGNUP_URL}, then run `dmc login` or set DEEPMEDCHEM_API_KEY.",
            DeprecationWarning,
            stacklevel=3,
        )


def _require_credentials(has_token: bool, is_on_prem: bool) -> None:
    """Fail before sending a keyless request to the hosted API, which would answer 401."""

    if not has_token and not is_on_prem:
        raise DeepMedChemError(
            "The DeepMedChem API requires an API key. Create a free account at "
            f"{SIGNUP_URL}, then run `dmc login` or set DEEPMEDCHEM_API_KEY "
            "(or pass api_key=...).",
            code="missing_api_key",
        )


def _should_retry(response: httpx.Response) -> bool:
    return response.status_code in {429, 503, 504}


# Errors raised before the request reached the service: re-sending cannot repeat work.
_NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
# Seconds the client waits beyond a search's own server-side budget (timeout_seconds).
SERVER_BUDGET_MARGIN = 15.0


def _resend_is_safe(method: str, kwargs: dict[str, Any]) -> bool:
    """Whether a request whose outcome is unknown may be sent again.

    A POST without an Idempotency-Key starts work on the service (a search occupies a
    worker until it ends, even after the client stopped waiting). Sending it again would
    run the same work twice, so only reads and keyed POSTs are re-sent after the service
    may have received them."""
    if method.upper() != "POST":
        return True
    headers = {key.lower() for key in (kwargs.get("headers") or {})}
    return "idempotency-key" in headers


def _should_resend(response: httpx.Response, method: str, kwargs: dict[str, Any]) -> bool:
    """429/503 mean the service did not admit the request; 504 means it may still run it."""
    if not _should_retry(response):
        return False
    return response.status_code != 504 or _resend_is_safe(method, kwargs)


def _with_server_budget(kwargs: dict[str, Any], default: httpx.Timeout) -> dict[str, Any]:
    """Wait longer than the search's own ``timeout_seconds``, so the client does not give up
    on (and then report as failed) a search the service is still allowed to finish."""
    body = kwargs.get("json")
    if not isinstance(body, dict) or "timeout" in kwargs:
        return kwargs
    budgets = [body.get("timeout_seconds")]
    if isinstance(body.get("substructure"), dict):
        budgets.append(body["substructure"].get("timeout_seconds"))
    budget = max((float(b) for b in budgets if isinstance(b, (int, float))), default=None)
    if budget is None or default.read is None or default.read >= budget + SERVER_BUDGET_MARGIN:
        return kwargs
    return {
        **kwargs,
        "timeout": httpx.Timeout(
            connect=default.connect,
            read=budget + SERVER_BUDGET_MARGIN,
            write=default.write,
            pool=default.pool,
        ),
    }


def _timed_out_unsent(timeout: float | None) -> DeepMedChemError:
    waited = f" within {timeout:g} s" if timeout else ""
    return DeepMedChemError(
        f"The service did not answer{waited}. The request was not sent again because the "
        "service may still be running it; retry later, or pass a larger timeout= to the client.",
        code="client_timeout",
        retryable=True,
    )


_EXCLUSION_REASONS = {
    "catalogues_not_requested": "catalogues were not requested",
    "outside_requested_databases": "not among the requested databases",
    "not_orderable": "not orderable (scope='orderable')",
    "availability_mismatch": "a different availability was requested",
    "synthesis_time_unknown": "synthesis time is unknown",
    "synthesis_time_exceeded": "synthesis takes longer than requested",
    "catalog_unavailable": "the catalogue is unavailable",
}


def _empty_selection_message(details: Any) -> str | None:
    """Say why automatic selection chose nothing, from the plan the service attached."""

    plan = details.get("routing") if isinstance(details, dict) else None
    rows = plan.get("excluded") if isinstance(plan, dict) else None
    if not isinstance(rows, list):
        return None
    by_reason: dict[str, list[str]] = {}
    for row in rows:
        if isinstance(row, dict) and row.get("database_id") and row.get("reason"):
            by_reason.setdefault(str(row["reason"]), []).append(str(row["database_id"]))
    if not by_reason:
        return None
    parts = []
    for reason, ids in by_reason.items():
        shown = ", ".join(ids[:5]) + (f" and {len(ids) - 5} more" if len(ids) > 5 else "")
        if reason == "catalogues_not_requested":
            noun = "catalogue was" if len(ids) == 1 else "catalogues were"
        else:
            noun = "database was" if len(ids) == 1 else "databases were"
        explained = _EXCLUSION_REASONS.get(reason, reason)
        parts.append(f"{len(ids)} {noun} left out because {explained} ({shown})")
    catalogues = by_reason.get("catalogues_not_requested")
    if catalogues:
        advice = (
            "Pass include_catalogues=True (CLI: --all) to search catalogues too, or name "
            f"one, e.g. database={catalogues[0]!r}."
        )
    else:
        advice = "Relax the request, or name a database, e.g. database=\"<id>\"."
    return f"Automatic database selection chose no database: {'; '.join(parts)}. {advice}"


def _raise_api_error(response: httpx.Response, *, on_prem: bool = False) -> None:
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    error = payload.get("error") or payload.get("detail") or payload.get("message") or {}
    if not isinstance(error, dict):
        error = {"message": str(error)}
    code = str(error.get("code") or "api_error")
    message = str(error.get("message") or f"API returned {response.status_code}")
    error_class = DeepMedChemError
    retired = None if on_prem else _retired_database_message(response, code, error.get("field"))
    if retired:
        error_class, code, message = RetiredDatabaseError, "retired_database", retired
    elif code == "no_eligible_databases":
        message = _empty_selection_message(error.get("details")) or message
    raise error_class(
        message,
        code=code,
        status_code=response.status_code,
        request_id=error.get("request_id") or response.headers.get("x-request-id"),
        retryable=bool(error.get("retryable", response.status_code in {429, 503, 504})),
        field=error.get("field"),
        details=error.get("details"),
    )


def _usage_unavailable(error: DeepMedChemError) -> DeepMedChemError:
    """Explain a 404 from a platform deployment that predates GET /api/v2/usage."""

    if error.status_code != 404:
        return error
    return DeepMedChemError(
        "This DeepMedChem API server does not provide account usage (GET "
        f"{USAGE_PATH} returned 404). It predates the usage endpoint; the CHEESE web app "
        "shows the daily credit balance.",
        code="usage_unavailable",
        status_code=404,
        request_id=error.request_id,
    )


def _retry_delay(response: httpx.Response | None, attempt: int, backoff: float) -> float:
    if response is not None:
        retry_after = response.headers.get("retry-after")
        if retry_after:
            try:
                return min(30.0, max(0.0, float(retry_after)))
            except ValueError:
                pass
    return min(5.0, backoff * (2**attempt))


class _SyncSelections:
    def __init__(self, client: Client):
        self._client = client

    def validate(self, selection: Selection | dict[str, Any]) -> SelectionValidation:
        payload = Selection.model_validate(selection).to_dict()
        return SelectionValidation.model_validate(
            self._client._request("POST", "/api/v2/selections:validate", json=payload)
        )

    def estimate(self, selection: Selection | dict[str, Any]) -> SelectionEstimate:
        payload = Selection.model_validate(selection).to_dict()
        return SelectionEstimate.model_validate(
            self._client._request("POST", "/api/v2/selections:estimate", json=payload)
        )

    def create(self, selection: Selection | dict[str, Any]) -> SelectionResult:
        payload = Selection.model_validate(selection).to_dict()
        return SelectionResult.model_validate(
            self._client._request("POST", "/api/v2/selections", json=payload)
        )


class _SyncRuns:
    def __init__(self, client: Client):
        self._client = client

    def estimate(self, run: Run | dict[str, Any]) -> dict[str, Any]:
        return self._client._request(
            "POST", "/api/v2/runs:estimate", json=Run.model_validate(run).to_dict()
        )

    def create(self, run: Run | dict[str, Any], *, idempotency_key: str) -> RunResource:
        if not idempotency_key:
            raise ValueError("idempotency_key is required by the supported SDK")
        return RunResource.model_validate(
            self._client._request(
                "POST",
                "/api/v2/runs",
                json=Run.model_validate(run).to_dict(),
                headers={"Idempotency-Key": idempotency_key},
            )
        )

    def retrieve(self, run_id: str) -> RunResource:
        return RunResource.model_validate(self._client._request("GET", f"/api/v2/runs/{run_id}"))

    def iter_items(self, run_id: str, *, status: str | None = None) -> Iterator[RunItem]:
        cursor = None
        while True:
            params = {"cursor": cursor, "status_filter": status}
            page = Page.model_validate(
                self._client._request("GET", f"/api/v2/runs/{run_id}/items", params=params)
            )
            yield from (RunItem.model_validate(item) for item in page.data)
            if not page.next_cursor:
                return
            cursor = page.next_cursor

    def iter_results(self, run_id: str, *, order: str = "completion") -> Iterator[RunItem]:
        cursor = None
        while True:
            page = Page.model_validate(
                self._client._request(
                    "GET",
                    f"/api/v2/runs/{run_id}/results",
                    params={"cursor": cursor, "order": order},
                )
            )
            yield from (RunItem.model_validate(item) for item in page.data)
            if not page.next_cursor:
                return
            cursor = page.next_cursor

    def events(self, run_id: str, *, after: int = 0) -> list[RunEvent]:
        page = Page.model_validate(
            self._client._request("GET", f"/api/v2/runs/{run_id}/events", params={"after": after})
        )
        return [RunEvent.model_validate(item) for item in page.data]

    def watch(
        self,
        run_id: str,
        *,
        after: int = 0,
        poll_interval: float = 0.5,
    ) -> Iterator[RunEvent]:
        sequence = after
        while True:
            events = self.events(run_id, after=sequence)
            for event in events:
                sequence = max(sequence, event.sequence)
                yield event
            run = self.retrieve(run_id)
            if run.terminal and sequence >= run.last_event_sequence:
                return
            time.sleep(poll_interval)

    def wait(
        self, run_id: str, *, timeout: float | None = None, poll_interval: float = 0.5
    ) -> RunResource:
        started = time.monotonic()
        while True:
            run = self.retrieve(run_id)
            if run.terminal:
                return run
            if timeout is not None and time.monotonic() - started >= timeout:
                raise DeepMedChemError("Timed out waiting for run.", code="client_timeout")
            time.sleep(poll_interval)

    def cancel(self, run_id: str) -> RunResource:
        return RunResource.model_validate(
            self._client._request("POST", f"/api/v2/runs/{run_id}:cancel")
        )


class Client:
    """Synchronous API client.

    The hosted API requires an API key: pass ``api_key``, run ``dmc login`` or set
    ``DEEPMEDCHEM_API_KEY`` (a free account at https://cheese.deepmedchem.com/ provides
    one). Without a key, the first request raises ``DeepMedChemError`` with
    ``code="missing_api_key"`` and nothing is sent. ``guest=True`` is deprecated: it emits a
    ``DeprecationWarning`` and leaves the client without credentials. ``is_guest`` is always
    ``False`` and kept only for backward compatibility.

    Pass a private site as ``api_url`` or set ``DEEPMEDCHEM_ON_PREM_URL``.
    On-prem clients talk only to the configured site: no profile, saved,
    environment or provider credentials are read, no API key is required, and
    :meth:`search_many` sends one synchronous search per query instead of a durable run.
    An explicit ``api_key`` is still sent if the site requires one.
    """

    def __init__(
        self,
        api_key: str | None = None,
        *,
        api_url: str | None = None,
        guest: bool = False,
        profile: str | None = None,
        timeout: float = 45.0,
        transport=None,
        credential_provider: CredentialSource | None = None,
        application: str = "deepmedchem-python",
        application_version: str | None = None,
        max_retries: int = 2,
        retry_backoff: float = 0.25,
        on_prem: bool = False,
    ) -> None:
        _warn_guest_deprecated(guest)
        if max_retries < 0:
            raise ValueError("max_retries must be non-negative")
        if retry_backoff < 0:
            raise ValueError("retry_backoff must be non-negative")
        configured_url, token, self.is_on_prem = _site(
            api_key,
            api_url,
            guest=guest,
            profile=profile,
            credential_provider=credential_provider,
            on_prem=on_prem,
        )
        self._site_libraries: _SiteLibraries | None = None
        self._discovery_lock = Lock()
        self._has_token = token is not None
        # Kept for backward compatibility; the hosted API has no guest tier any more.
        self.is_guest = False
        client_version = application_version or __version__
        self._client = httpx.Client(
            base_url=configured_url.rstrip("/"),
            headers={
                **({"x-api-key": token} if token is not None else {}),
                "x-dmc-client": application,
                "x-dmc-client-version": client_version,
                "x-dmc-sdk-version": __version__,
                "user-agent": f"{application}/{client_version} deepmedchem/{__version__}",
            },
            timeout=timeout,
            transport=transport,
        )
        self.selections = _SyncSelections(self)
        self.runs = _SyncRuns(self)
        # Imported here because the optimization module builds on this one.
        from .optimization import Optimizations

        self.optimizations = Optimizations(self)
        self._max_retries = max_retries
        self._retry_backoff = retry_backoff

    def __enter__(self) -> Client:
        return self

    def __exit__(self, *_args) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()

    def _request(self, method: str, path: str, **kwargs) -> dict[str, Any]:
        return self._request_with_response(method, path, **kwargs)[0]

    def _request_with_response(
        self, method: str, path: str, **kwargs
    ) -> tuple[Any, httpx.Response]:
        """Send one request with retries; return the decoded JSON and the final response."""

        _require_credentials(self._has_token, self.is_on_prem)
        legacy = None
        if self.is_on_prem and method == "POST" and path.startswith("/api/v2/"):
            body = kwargs.get("json")
            ids = [value for value in _sent_database_ids(body) if value != "auto"]
            if ids:
                if self._site_libraries is None:
                    with self._discovery_lock:
                        if self._site_libraries is None:
                            self.catalog()
                legacy = self._site_libraries.route(ids, path, body)
                if legacy is not None:
                    path = "/api/legacy/search"
                    kwargs["json"] = legacy
        kwargs = _with_server_budget(kwargs, self._client.timeout)
        for attempt in range(self._max_retries + 1):
            response = None
            try:
                response = self._client.request(method, path, **kwargs)
                if _should_resend(response, method, kwargs) and attempt < self._max_retries:
                    time.sleep(_retry_delay(response, attempt, self._retry_backoff))
                    continue
                if response.is_error:
                    _raise_api_error(response, on_prem=self.is_on_prem)
                payload = response.json()
                return (_legacy_result(legacy, payload) if legacy else payload), response
            except DeepMedChemError:
                raise
            except httpx.HTTPError as error:
                sent = not isinstance(error, _NOT_SENT)
                if sent and not _resend_is_safe(method, kwargs):
                    if isinstance(error, httpx.TimeoutException):
                        timeout = kwargs.get("timeout", self._client.timeout)
                        raise _timed_out_unsent(timeout.read) from error
                    raise DeepMedChemError(
                        f"Platform request failed: {type(error).__name__}",
                        code="transport_error",
                        retryable=True,
                    ) from error
                if attempt < self._max_retries:
                    time.sleep(_retry_delay(response, attempt, self._retry_backoff))
                    continue
                raise DeepMedChemError(
                    f"Platform request failed: {type(error).__name__}",
                    code="transport_error",
                    retryable=True,
                ) from error
            except ValueError as error:
                raise DeepMedChemError(
                    "Platform returned invalid JSON.", code="invalid_response"
                ) from error
        raise AssertionError("unreachable")

    def catalog(self) -> dict[str, Any]:
        """Refresh the site catalogue, including its enabled legacy clustered indexes."""
        native, response = self._request_with_response("GET", "/api/v2/catalog")
        if not self.is_on_prem:
            return native
        legacy = []
        error = None
        if response.headers.get("X-Cheese-Legacy-Catalog") == "enabled":
            try:
                payload = self._request("GET", "/api/legacy/catalog")
                legacy = payload["libraries"]
            except DeepMedChemError as exc:
                error = exc
        snapshot = _SiteLibraries(native, legacy, error)
        self._site_libraries = snapshot
        return snapshot.catalog(native)

    def usage(self) -> Usage:
        """Return the account plan and today's CHEESE Credit balance; costs no credits."""

        try:
            payload = self._request("GET", USAGE_PATH)
        except DeepMedChemError as error:
            raise _usage_unavailable(error) from error
        return Usage.model_validate(payload)

    def search(
        self,
        smiles: str,
        *,
        database: str = "auto",
        method: str = "morgan",
        limit: int = 20,
        include_synthons: bool = False,
        subset: str | list[str] | None = None,
        where=None,
        require=None,
        exclude=None,
        max_price: float | None = None,
        keep_unpriced: bool = False,
        synthesis: str | int | None = None,
        include_catalogues: bool = False,
        structure_query: StructureQuery | QueryNode | dict[str, Any] | None = None,
        availability: str | None = None,
        scope: str = "orderable",
        databases: list[str] | None = None,
        timeout_seconds: int = 30,
        calculation_mode: str = "original",
    ) -> SearchResult:
        """Rank molecules of ``database`` by similarity to ``smiles``.

        ``calculation_mode="deprotected"`` requires a server with approved PG
        parent assets. Similarity, scores, structure conditions (``require``,
        ``exclude``) and property ranges (``where``) judge the evaluated,
        deprotected structure: requiring a free amine can return a Boc-protected
        compound whose deprotected form has one. Result SMILES, product IDs, prices
        and availability are those of the compound sold. Each hit includes
        ``calculation_smiles``, the structure that was evaluated.

        ``subset`` (a name from ``deepmedchem.subsets.SUBSETS``, or ``database=
        "synple:amino-acids"``), ``where`` (``"mw<=450"``), ``require`` and ``exclude``
        (SMARTS) restrict the search. ``max_price`` keeps products priced at most that
        many USD (1 mg, US delivery); unpriced products are dropped unless
        ``keep_unpriced``. Filtered searches run as one selection: the server enforces
        every constraint on every returned molecule and returns a
        :class:`SelectionResult`.
        """

        if method not in {"morgan", "shape", "esp"}:
            raise ValueError("method must be one of: 'morgan', 'shape', 'esp'")
        calculation = _calculation_payload(calculation_mode)
        database, filters = search_filters(
            database,
            subset=subset,
            where=where,
            require=require,
            exclude=exclude,
            max_price=max_price,
            keep_unpriced=keep_unpriced,
            structure_query=structure_query,
        )
        database, databases, include_catalogues = routing_database(
            database,
            synthesis=synthesis,
            include_catalogues=include_catalogues,
            databases=databases,
        )
        require_auto(database, availability=availability, scope=scope, databases=databases)
        if database == "auto" and calculation:
            raise ValueError("calculation_mode='deprotected' requires a named database, not 'auto'")
        if database == "auto":
            selection = similarity_selection(
                smiles,
                database=database,
                filters=filters,
                method=method,
                limit=limit,
                include_synthons=include_synthons,
            )
            return SearchResult.model_validate(
                self._request(
                    "POST",
                    "/api/v2/search_auto",
                    json={
                        "selection": selection.to_dict(),
                        **auto_options(
                            synthesis=synthesis,
                            include_catalogues=include_catalogues,
                            availability=availability,
                            scope=scope,
                            databases=databases,
                            timeout_seconds=timeout_seconds,
                        ),
                    },
                )
            )
        if timeout_seconds != 30:
            raise ValueError("search timeout_seconds requires database='auto'")
        if filters:
            return self.selections.create(
                similarity_selection(
                    smiles,
                    database=database,
                    filters=filters,
                    method=method,
                    limit=limit,
                    include_synthons=include_synthons,
                    calculation_mode=calculation_mode,
                )
            )
        database_id = resolve_database(database)
        if method != "morgan":
            return self.search_cheese(
                smiles,
                database=database,
                scorer=method,
                limit=limit,
                include_synthons=include_synthons,
                calculation_mode=calculation_mode,
            )
        return SearchResult.model_validate(
            self._request(
                "POST",
                "/api/v2/search",
                json={
                    "query_smiles": smiles,
                    "database_id": database_id,
                    "limit": limit,
                    "include_synthons": include_synthons,
                    **calculation,
                },
            )
        )

    def validate_query(self, query: StructureQuery | QueryNode | dict[str, Any]) -> dict[str, Any]:
        """Compile a native query on the service without searching or charging credits."""
        from .query_schema import as_structure_query

        return self._request(
            "POST",
            "/api/v2/structure_queries:validate",
            json=as_structure_query(query).model_dump(mode="json"),
        )

    def plan_search(self, smiles: str, **kwargs) -> dict[str, Any]:
        """Preview automatic source selection and credit cost without searching."""
        return self._request(
            "POST", "/api/v2/search_auto:plan", json=similarity_plan(smiles, **kwargs)
        )

    def search_many(
        self,
        queries,
        *,
        database: str,
        method: str = "morgan",
        limit: int = 20,
        state_file: str | os.PathLike[str] | None = None,
        timeout: float | None = None,
        poll_interval: float | None = None,
        on_progress=None,
        max_concurrency: int | None = None,
    ):
        """Search each query molecule separately in one durable run and wait for the results.

        ``queries`` is a list of SMILES, a ``{query_id: smiles}`` mapping, ``(id, smiles)``
        pairs, or the output of ``deepmedchem.batch.read_queries(path)``. Every record is
        its own query (duplicates are kept); ``limit`` is the number of hits *per query*.
        Each successful query costs one credit; failed queries are refunded.

        Every call starts a new run. Pass ``state_file`` to save the idempotency key
        (before the run is created) and the run ID, then reconnect after an
        interruption with :meth:`resume_search_many` instead of searching (and
        paying) again. Without ``state_file``, an error raised after the request was
        sent carries ``error.state``; pass that to :meth:`resume_search_many`.
        Short network outages while waiting are retried automatically.
        Never prompts, so it is safe in scripts.

        On an ``on_prem=True`` client there is no run: each query is one synchronous
        search, at most ``max_concurrency`` (default 1) at a time, and the result keeps
        the same IDs, order and per-query errors with ``run_id=None``. ``timeout`` bounds
        the whole call; queries not sent in time are ``cancelled``. ``state_file`` and
        ``poll_interval`` raise :class:`UnsupportedOnPremError`.
        """

        from .batch import normalize_queries, search_locally, start_batch, wait_and_collect

        if self.is_on_prem:
            _reject_durable_only("search_many", state_file=state_file, poll_interval=poll_interval)
        elif max_concurrency is not None:
            raise ValueError("max_concurrency applies only to on_prem=True clients")
        database_id = resolve_database(database)
        query_list = normalize_queries(queries)
        if self.is_on_prem:
            return search_locally(
                self,
                query_list,
                database=database_id,
                method=method,
                limit=limit,
                timeout=timeout,
                on_progress=on_progress,
                max_concurrency=1 if max_concurrency is None else max_concurrency,
            )
        state = start_batch(
            self,
            query_list,
            database=database_id,
            method=method,
            limit=limit,
            state_file=state_file,
        )
        return wait_and_collect(
            self,
            state,
            timeout=timeout,
            poll_interval=1.0 if poll_interval is None else poll_interval,
            on_progress=on_progress,
            state_file=state_file,
        )

    def resume_search_many(
        self,
        state,
        *,
        timeout: float | None = None,
        poll_interval: float = 1.0,
        on_progress=None,
    ):
        """Reconnect to a batch run saved with ``state_file`` and return its results.

        ``state`` is the state file path, its loaded dictionary, or ``error.state`` from
        a failed :meth:`search_many`. If the run was never confirmed as created, the
        same request is sent again with the saved idempotency key, so the server
        returns the existing run (or creates it once). Nothing is charged twice.
        """

        from .batch import ensure_started, load_state, wait_and_collect

        if self.is_on_prem:
            raise UnsupportedOnPremError(
                "resume_search_many reconnects to a hosted durable run; on_prem=True "
                "search_many returns its results directly and leaves nothing to resume.",
                code="unsupported_on_prem",
            )
        state_file = None if isinstance(state, dict) else state
        loaded = state if isinstance(state, dict) else load_state(state)
        ensure_started(self, loaded, state_file)
        return wait_and_collect(
            self,
            loaded,
            timeout=timeout,
            poll_interval=poll_interval,
            on_progress=on_progress,
            state_file=state_file,
        )

    def search_cheese(
        self,
        smiles: str,
        *,
        database: str,
        scorer: str,
        limit: int = 20,
        include_synthons: bool = False,
        calculation_mode: str = "original",
    ) -> SearchResult:
        if database == "auto":
            return self.search(
                smiles,
                database=database,
                method=scorer,
                limit=limit,
                include_synthons=include_synthons,
                calculation_mode=calculation_mode,
            )
        database_id = resolve_database(database)
        return SearchResult.model_validate(
            self._request(
                "POST",
                "/api/v2/search_cheese",
                json={
                    "query_smiles": smiles,
                    "database_id": database_id,
                    "scorer": scorer,
                    "limit": limit,
                    "include_synthons": include_synthons,
                    **_calculation_payload(calculation_mode),
                },
            )
        )

    def search_substructure(
        self,
        query: str | StructureQuery | QueryNode | dict[str, Any],
        *,
        query_format: str = "smarts",
        where=None,
        require=None,
        exclude=None,
        max_price=None,
        keep_unpriced=False,
        database: str = "auto",
        limit: int = 100,
        timeout_seconds: int = 30,
        include_synthons: bool = False,
        synthesis: str | int | None = None,
        include_catalogues: bool = False,
        availability: str | None = None,
        scope: str = "orderable",
        databases: list[str] | None = None,
    ) -> SubstructureResult:
        query_payload = _substructure_query(
            query,
            query_format,
            where=where,
            require=require,
            exclude=exclude,
            max_price=max_price,
            keep_unpriced=keep_unpriced,
        )
        database_id = resolve_database(database)
        database_id, databases, include_catalogues = routing_database(
            database_id,
            synthesis=synthesis,
            include_catalogues=include_catalogues,
            databases=databases,
        )
        require_auto(database_id, availability=availability, scope=scope, databases=databases)
        if database_id == "auto":
            return SubstructureResult.model_validate(
                self._request(
                    "POST",
                    "/api/v2/search_auto",
                    json={
                        "substructure": {
                            **query_payload,
                            "database_id": "auto",
                            "limit": limit,
                            "timeout_seconds": timeout_seconds,
                            "include_synthons": include_synthons,
                        },
                        **auto_options(
                            synthesis=synthesis,
                            include_catalogues=include_catalogues,
                            availability=availability,
                            scope=scope,
                            databases=databases,
                            timeout_seconds=timeout_seconds,
                        ),
                    },
                )
            )
        return SubstructureResult.model_validate(
            self._request(
                "POST",
                "/api/v2/search_substructure",
                json={
                    **query_payload,
                    "database_id": database_id,
                    "limit": limit,
                    "timeout_seconds": timeout_seconds,
                    "include_synthons": include_synthons,
                },
            )
        )

    def sample(
        self,
        *,
        database: str,
        count: int = 100,
        seed: int | None = None,
        include_synthons: bool = False,
        subset: str | list[str] | None = None,
        where=None,
        max_price: float | None = None,
        keep_unpriced: bool = False,
        structure_query: StructureQuery | QueryNode | dict[str, Any] | None = None,
    ) -> SampleResult | SelectionResult:
        """Draw random molecules, optionally restricted to a property subset or price."""

        database, filters = search_filters(
            database,
            subset=subset,
            where=where,
            max_price=max_price,
            keep_unpriced=keep_unpriced,
            structure_query=structure_query,
        )
        if filters:
            return self.selections.create(
                sample_selection(
                    database=database,
                    filters=filters,
                    count=count,
                    seed=seed,
                    include_synthons=include_synthons,
                )
            )
        database_id = resolve_database(database)
        payload = {
            "database_id": database_id,
            "count": count,
            "include_synthons": include_synthons,
        }
        if seed is not None:
            payload["seed"] = seed
        return SampleResult.model_validate(self._request("POST", "/api/v2/sample", json=payload))


class _AsyncSelections:
    def __init__(self, client: AsyncClient):
        self._client = client

    async def validate(self, selection) -> SelectionValidation:
        return SelectionValidation.model_validate(
            await self._client._request(
                "POST",
                "/api/v2/selections:validate",
                json=Selection.model_validate(selection).to_dict(),
            )
        )

    async def estimate(self, selection) -> SelectionEstimate:
        return SelectionEstimate.model_validate(
            await self._client._request(
                "POST",
                "/api/v2/selections:estimate",
                json=Selection.model_validate(selection).to_dict(),
            )
        )

    async def create(self, selection) -> SelectionResult:
        return SelectionResult.model_validate(
            await self._client._request(
                "POST",
                "/api/v2/selections",
                json=Selection.model_validate(selection).to_dict(),
            )
        )


class _AsyncRuns:
    def __init__(self, client: AsyncClient):
        self._client = client

    async def estimate(self, run) -> dict[str, Any]:
        return await self._client._request(
            "POST", "/api/v2/runs:estimate", json=Run.model_validate(run).to_dict()
        )

    async def create(self, run, *, idempotency_key: str) -> RunResource:
        if not idempotency_key:
            raise ValueError("idempotency_key is required by the supported SDK")
        return RunResource.model_validate(
            await self._client._request(
                "POST",
                "/api/v2/runs",
                json=Run.model_validate(run).to_dict(),
                headers={"Idempotency-Key": idempotency_key},
            )
        )

    async def retrieve(self, run_id: str) -> RunResource:
        return RunResource.model_validate(
            await self._client._request("GET", f"/api/v2/runs/{run_id}")
        )

    async def iter_items(self, run_id: str) -> AsyncIterator[RunItem]:
        cursor = None
        while True:
            page = Page.model_validate(
                await self._client._request(
                    "GET", f"/api/v2/runs/{run_id}/items", params={"cursor": cursor}
                )
            )
            for item in page.data:
                yield RunItem.model_validate(item)
            if not page.next_cursor:
                return
            cursor = page.next_cursor

    async def iter_results(
        self, run_id: str, *, order: str = "completion"
    ) -> AsyncIterator[RunItem]:
        cursor = None
        while True:
            page = Page.model_validate(
                await self._client._request(
                    "GET",
                    f"/api/v2/runs/{run_id}/results",
                    params={"cursor": cursor, "order": order},
                )
            )
            for item in page.data:
                yield RunItem.model_validate(item)
            if not page.next_cursor:
                return
            cursor = page.next_cursor

    async def events(self, run_id: str, *, after: int = 0) -> list[RunEvent]:
        page = Page.model_validate(
            await self._client._request(
                "GET", f"/api/v2/runs/{run_id}/events", params={"after": after}
            )
        )
        return [RunEvent.model_validate(item) for item in page.data]

    async def watch(
        self, run_id: str, *, after: int = 0, poll_interval: float = 0.5
    ) -> AsyncIterator[RunEvent]:
        sequence = after
        while True:
            for event in await self.events(run_id, after=sequence):
                sequence = max(sequence, event.sequence)
                yield event
            run = await self.retrieve(run_id)
            if run.terminal and sequence >= run.last_event_sequence:
                return
            await asyncio.sleep(poll_interval)

    async def wait(
        self, run_id: str, *, timeout: float | None = None, poll_interval: float = 0.5
    ) -> RunResource:
        started = time.monotonic()
        while True:
            run = await self.retrieve(run_id)
            if run.terminal:
                return run
            if timeout is not None and time.monotonic() - started >= timeout:
                raise DeepMedChemError("Timed out waiting for run.", code="client_timeout")
            await asyncio.sleep(poll_interval)

    async def cancel(self, run_id: str) -> RunResource:
        return RunResource.model_validate(
            await self._client._request("POST", f"/api/v2/runs/{run_id}:cancel")
        )


class AsyncClient:
    """Async counterpart of :class:`Client`, including ``on_prem=True``."""

    def __init__(
        self,
        api_key: str | None = None,
        *,
        api_url: str | None = None,
        guest: bool = False,
        profile: str | None = None,
        timeout: float = 45.0,
        transport=None,
        credential_provider: CredentialSource | None = None,
        application: str = "deepmedchem-python",
        application_version: str | None = None,
        max_retries: int = 2,
        retry_backoff: float = 0.25,
        on_prem: bool = False,
    ) -> None:
        _warn_guest_deprecated(guest)
        if max_retries < 0:
            raise ValueError("max_retries must be non-negative")
        if retry_backoff < 0:
            raise ValueError("retry_backoff must be non-negative")
        configured_url, token, self.is_on_prem = _site(
            api_key,
            api_url,
            guest=guest,
            profile=profile,
            credential_provider=credential_provider,
            on_prem=on_prem,
        )
        self._site_libraries: _SiteLibraries | None = None
        self._discovery_lock: asyncio.Lock | None = None
        self._has_token = token is not None
        # Kept for backward compatibility; the hosted API has no guest tier any more.
        self.is_guest = False
        client_version = application_version or __version__
        self._client = httpx.AsyncClient(
            base_url=configured_url.rstrip("/"),
            headers={
                **({"x-api-key": token} if token is not None else {}),
                "x-dmc-client": application,
                "x-dmc-client-version": client_version,
                "x-dmc-sdk-version": __version__,
                "user-agent": f"{application}/{client_version} deepmedchem/{__version__}",
            },
            timeout=timeout,
            transport=transport,
        )
        self.selections = _AsyncSelections(self)
        self.runs = _AsyncRuns(self)
        from .optimization import AsyncOptimizations

        self.optimizations = AsyncOptimizations(self)
        self._max_retries = max_retries
        self._retry_backoff = retry_backoff

    async def __aenter__(self) -> AsyncClient:
        return self

    async def __aexit__(self, *_args) -> None:
        await self.close()

    async def close(self) -> None:
        await self._client.aclose()

    async def _request(self, method: str, path: str, **kwargs) -> dict[str, Any]:
        return (await self._request_with_response(method, path, **kwargs))[0]

    async def _request_with_response(
        self, method: str, path: str, **kwargs
    ) -> tuple[Any, httpx.Response]:
        """Send one request with retries; return the decoded JSON and the final response."""

        _require_credentials(self._has_token, self.is_on_prem)
        legacy = None
        if self.is_on_prem and method == "POST" and path.startswith("/api/v2/"):
            body = kwargs.get("json")
            ids = [value for value in _sent_database_ids(body) if value != "auto"]
            if ids:
                if self._site_libraries is None:
                    if self._discovery_lock is None:
                        self._discovery_lock = asyncio.Lock()
                    async with self._discovery_lock:
                        if self._site_libraries is None:
                            await self.catalog()
                legacy = self._site_libraries.route(ids, path, body)
                if legacy is not None:
                    path = "/api/legacy/search"
                    kwargs["json"] = legacy
        kwargs = _with_server_budget(kwargs, self._client.timeout)
        for attempt in range(self._max_retries + 1):
            response = None
            try:
                response = await self._client.request(method, path, **kwargs)
                if _should_resend(response, method, kwargs) and attempt < self._max_retries:
                    await asyncio.sleep(_retry_delay(response, attempt, self._retry_backoff))
                    continue
                if response.is_error:
                    _raise_api_error(response, on_prem=self.is_on_prem)
                payload = response.json()
                return (_legacy_result(legacy, payload) if legacy else payload), response
            except DeepMedChemError:
                raise
            except httpx.HTTPError as error:
                sent = not isinstance(error, _NOT_SENT)
                if sent and not _resend_is_safe(method, kwargs):
                    if isinstance(error, httpx.TimeoutException):
                        timeout = kwargs.get("timeout", self._client.timeout)
                        raise _timed_out_unsent(timeout.read) from error
                    raise DeepMedChemError(
                        f"Platform request failed: {type(error).__name__}",
                        code="transport_error",
                        retryable=True,
                    ) from error
                if attempt < self._max_retries:
                    await asyncio.sleep(_retry_delay(response, attempt, self._retry_backoff))
                    continue
                raise DeepMedChemError(
                    f"Platform request failed: {type(error).__name__}",
                    code="transport_error",
                    retryable=True,
                ) from error
            except ValueError as error:
                raise DeepMedChemError(
                    "Platform returned invalid JSON.", code="invalid_response"
                ) from error
        raise AssertionError("unreachable")

    async def catalog(self) -> dict[str, Any]:
        """Refresh the site catalogue, including its enabled legacy clustered indexes."""
        native, response = await self._request_with_response("GET", "/api/v2/catalog")
        if not self.is_on_prem:
            return native
        legacy = []
        error = None
        if response.headers.get("X-Cheese-Legacy-Catalog") == "enabled":
            try:
                payload = await self._request("GET", "/api/legacy/catalog")
                legacy = payload["libraries"]
            except DeepMedChemError as exc:
                error = exc
        snapshot = _SiteLibraries(native, legacy, error)
        self._site_libraries = snapshot
        return snapshot.catalog(native)

    async def usage(self) -> Usage:
        """Return the account plan and today's CHEESE Credit balance; costs no credits."""

        try:
            payload = await self._request("GET", USAGE_PATH)
        except DeepMedChemError as error:
            raise _usage_unavailable(error) from error
        return Usage.model_validate(payload)

    async def search(self, smiles: str, **kwargs) -> SearchResult:
        method = kwargs.pop("method", "morgan")
        calculation_mode = kwargs.pop("calculation_mode", "original")
        calculation = _calculation_payload(calculation_mode)
        if method not in {"morgan", "shape", "esp"}:
            raise ValueError("method must be one of: 'morgan', 'shape', 'esp'")
        database, filters = search_filters(
            kwargs.pop("database", "auto"),
            subset=kwargs.pop("subset", None),
            where=kwargs.pop("where", None),
            require=kwargs.pop("require", None),
            exclude=kwargs.pop("exclude", None),
            max_price=kwargs.pop("max_price", None),
            keep_unpriced=kwargs.pop("keep_unpriced", False),
            structure_query=kwargs.pop("structure_query", None),
        )
        synthesis = kwargs.pop("synthesis", None)
        include_catalogues = kwargs.pop("include_catalogues", False)
        availability = kwargs.pop("availability", None)
        scope = kwargs.pop("scope", "orderable")
        databases = kwargs.pop("databases", None)
        timeout_seconds = kwargs.pop("timeout_seconds", 30)
        database, databases, include_catalogues = routing_database(
            database,
            synthesis=synthesis,
            include_catalogues=include_catalogues,
            databases=databases,
        )
        require_auto(database, availability=availability, scope=scope, databases=databases)
        if database == "auto" and calculation:
            raise ValueError("calculation_mode='deprotected' requires a named database, not 'auto'")
        if database == "auto":
            selection = similarity_selection(
                smiles,
                database=database,
                filters=filters,
                method=method,
                limit=kwargs.pop("limit", 20),
                include_synthons=kwargs.pop("include_synthons", False),
            )
            if kwargs:
                raise TypeError(f"unexpected search arguments: {sorted(kwargs)}")
            return SearchResult.model_validate(
                await self._request(
                    "POST",
                    "/api/v2/search_auto",
                    json={
                        "selection": selection.to_dict(),
                        **auto_options(
                            synthesis=synthesis,
                            include_catalogues=include_catalogues,
                            availability=availability,
                            scope=scope,
                            databases=databases,
                            timeout_seconds=timeout_seconds,
                        ),
                    },
                )
            )
        if timeout_seconds != 30:
            raise ValueError("search timeout_seconds requires database='auto'")
        if filters:
            selection = similarity_selection(
                smiles,
                database=database,
                filters=filters,
                method=method,
                limit=kwargs.pop("limit", 20),
                include_synthons=kwargs.pop("include_synthons", False),
                calculation_mode=calculation_mode,
            )
            if kwargs:
                raise TypeError(f"unexpected search arguments: {sorted(kwargs)}")
            return await self.selections.create(selection)
        database_id = resolve_database(database)
        if method != "morgan":
            return await self.search_cheese(
                smiles, database=database_id, scorer=method,
                calculation_mode=calculation_mode, **kwargs,
            )
        payload = {
            "query_smiles": smiles,
            "database_id": database_id,
            "limit": kwargs.pop("limit", 20),
            "include_synthons": kwargs.pop("include_synthons", False),
            **calculation,
        }
        if kwargs:
            raise TypeError(f"unexpected search arguments: {sorted(kwargs)}")
        return SearchResult.model_validate(
            await self._request("POST", "/api/v2/search", json=payload)
        )

    async def validate_query(
        self, query: StructureQuery | QueryNode | dict[str, Any]
    ) -> dict[str, Any]:
        """Compile a native query on the service without searching or charging credits."""
        from .query_schema import as_structure_query

        return await self._request(
            "POST",
            "/api/v2/structure_queries:validate",
            json=as_structure_query(query).model_dump(mode="json"),
        )

    async def plan_search(self, smiles: str, **kwargs) -> dict[str, Any]:
        """Preview automatic source selection and credit cost without searching."""
        return await self._request(
            "POST", "/api/v2/search_auto:plan", json=similarity_plan(smiles, **kwargs)
        )

    async def search_cheese(self, smiles: str, **kwargs) -> SearchResult:
        if kwargs.get("database") == "auto":
            return await self.search(smiles, method=kwargs.pop("scorer"), **kwargs)
        database_id = resolve_database(kwargs.pop("database"))
        scorer = kwargs.pop("scorer")
        payload = {
            "query_smiles": smiles,
            "database_id": database_id,
            "scorer": scorer,
            "limit": kwargs.pop("limit", 20),
            "include_synthons": kwargs.pop("include_synthons", False),
            **_calculation_payload(kwargs.pop("calculation_mode", "original")),
        }
        if kwargs:
            raise TypeError(f"unexpected search arguments: {sorted(kwargs)}")
        return SearchResult.model_validate(
            await self._request("POST", "/api/v2/search_cheese", json=payload)
        )

    async def search_substructure(
        self, query: str | StructureQuery | QueryNode | dict[str, Any], **kwargs
    ) -> SubstructureResult:
        database_id = resolve_database(kwargs.pop("database", "auto"))
        synthesis = kwargs.pop("synthesis", None)
        include_catalogues = kwargs.pop("include_catalogues", False)
        availability = kwargs.pop("availability", None)
        scope = kwargs.pop("scope", "orderable")
        databases = kwargs.pop("databases", None)
        database_id, databases, include_catalogues = routing_database(
            database_id,
            synthesis=synthesis,
            include_catalogues=include_catalogues,
            databases=databases,
        )
        require_auto(database_id, availability=availability, scope=scope, databases=databases)
        payload = {
            **_substructure_query(
                query,
                kwargs.pop("query_format", "smarts"),
                **{
                    key: kwargs.pop(key, None)
                    for key in ("where", "require", "exclude", "max_price", "keep_unpriced")
                },
            ),
            "database_id": database_id,
            "limit": kwargs.pop("limit", 100),
            "timeout_seconds": kwargs.pop("timeout_seconds", 30),
            "include_synthons": kwargs.pop("include_synthons", False),
        }
        if kwargs:
            raise TypeError(f"unexpected substructure arguments: {sorted(kwargs)}")
        if database_id == "auto":
            return SubstructureResult.model_validate(
                await self._request(
                    "POST",
                    "/api/v2/search_auto",
                    json={
                        "substructure": payload,
                        **auto_options(
                            synthesis=synthesis,
                            include_catalogues=include_catalogues,
                            availability=availability,
                            scope=scope,
                            databases=databases,
                            timeout_seconds=payload["timeout_seconds"],
                        ),
                    },
                )
            )
        return SubstructureResult.model_validate(
            await self._request("POST", "/api/v2/search_substructure", json=payload)
        )

    async def sample(self, **kwargs) -> SampleResult | SelectionResult:
        database, filters = search_filters(
            kwargs.pop("database"),
            subset=kwargs.pop("subset", None),
            where=kwargs.pop("where", None),
            max_price=kwargs.pop("max_price", None),
            keep_unpriced=kwargs.pop("keep_unpriced", False),
            structure_query=kwargs.pop("structure_query", None),
        )
        if filters:
            selection = sample_selection(
                database=database,
                filters=filters,
                count=kwargs.pop("count", 100),
                seed=kwargs.pop("seed", None),
                include_synthons=kwargs.pop("include_synthons", False),
            )
            if kwargs:
                raise TypeError(f"unexpected sample arguments: {sorted(kwargs)}")
            return await self.selections.create(selection)
        database_id = resolve_database(database)
        payload = {
            "database_id": database_id,
            "count": kwargs.pop("count", 100),
            "include_synthons": kwargs.pop("include_synthons", False),
        }
        seed = kwargs.pop("seed", None)
        if seed is not None:
            payload["seed"] = seed
        if kwargs:
            raise TypeError(f"unexpected sample arguments: {sorted(kwargs)}")
        return SampleResult.model_validate(
            await self._request("POST", "/api/v2/sample", json=payload)
        )


# Explicit compatibility aliases make migration from the pre-split Navigator SDK mechanical.
DMCClient = Client
AsyncDMCClient = AsyncClient
DMCError = DeepMedChemError


def _substructure_query(
    query,
    query_format,
    *,
    where=None,
    require=None,
    exclude=None,
    max_price=None,
    keep_unpriced=False,
):
    from .chemistry import RequireStructure
    from .query_schema import Contains, Not, as_structure_query, combine_queries
    from .subsets import Filters, Pattern

    filters = Filters.build(
        where=where,
        require=require,
        exclude=exclude,
        max_price=max_price,
        keep_unpriced=keep_unpriced,
    )
    if isinstance(query, str):
        payload = {"query": {"format": query_format, "value": query}}
        native = None
    else:
        native = as_structure_query(query)
        payload = {}
    for excluded, patterns in ((False, filters.require), (True, filters.exclude)):
        for pattern in patterns:
            if isinstance(pattern, Pattern):
                node = Contains(
                    **{pattern.format: pattern.smarts},
                    min_count=pattern.min_count,
                    max_count=pattern.max_count,
                )
            elif isinstance(pattern, RequireStructure):
                node = Contains(**pattern.model_dump(exclude_none=True))
            else:
                raise TypeError("unsupported substructure condition")
            native = combine_queries(native, Not(condition=node) if excluded else node)
    if native is not None:
        payload["structure_query"] = native.model_dump(mode="json", exclude_none=True)
    names = {
        "rdkit.mol_wt": "MolWt",
        "rdkit.crippen_logp": "MolLogP",
        "rdkit.hbd": "NumHDonors",
        "rdkit.hba": "NumHAcceptors",
        "rdkit.rotatable_bonds": "NumRotatableBonds",
        "rdkit.tpsa": "TPSA",
        "rdkit.fraction_csp3": "FractionCSP3",
        "rdkit.aromatic_rings": "NumAromaticRings",
    }
    bounds = {}
    for condition in filters.where:
        name = names.get(condition.property_id)
        if name is None:
            raise ValueError("substructure property filters require a built-in RDKit descriptor")
        entry = bounds.setdefault(name, {})
        op, value = condition.operator, condition.value
        updates = (
            {"min": (value[0], True), "max": (value[1], True)}
            if op == "range"
            else {"min": (value, True), "max": (value, True)}
            if op == "eq"
            else {"min" if op in {"gt", "gte"} else "max": (value, op in {"gte", "lte"})}
        )
        for side, (number, inclusive) in updates.items():
            previous = entry.get(side)
            tighter = previous is None or (
                number > previous if side == "min" else number < previous
            )
            if tighter:
                entry[side], entry[side + "_inclusive"] = number, inclusive
            elif number == previous:
                entry[side + "_inclusive"] = entry[side + "_inclusive"] and inclusive
        low, high = entry.get("min"), entry.get("max")
        if (
            low is not None
            and high is not None
            and (
                low > high
                or (
                    low == high
                    and not (entry.get("min_inclusive", True) and entry.get("max_inclusive", True))
                )
            )
        ):
            raise ValueError("contradictory substructure property bounds")
    if bounds:
        payload["property_constraints"] = bounds
    if filters.max_price is not None:
        payload["price"] = {
            "max": filters.max_price,
            "missing": "keep" if filters.keep_unpriced else "reject",
        }
    return payload
