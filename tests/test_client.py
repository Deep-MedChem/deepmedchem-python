import asyncio
import json
import re

import httpx
import pytest

from deepmedchem import AsyncClient, Client, Run, Selection, __version__
from deepmedchem.client import DeepMedChemError, RetiredDatabaseError
from deepmedchem.models import SampleResult, SearchResult, SubstructureResult


def test_usage_reads_the_platform_api_with_the_same_key() -> None:
    captured = []
    payload = {
        "object": "usage",
        "plan": "premium",
        "limit": 100,
        "used": 5,
        "remaining": 95,
        "unlimited": False,
        "usage_day": "2026-10-12",
        "reset_at": "2026-10-13T00:00:00Z",
        "seconds_to_reset": 60,
    }

    def handler(request: httpx.Request):
        captured.append(request)
        return httpx.Response(200, json=payload)

    with Client(
        api_key="scoped-token",
        api_url="https://api.example.test/",
        transport=httpx.MockTransport(handler),
    ) as client:
        usage = client.usage()

    async def scenario():
        async with AsyncClient(
            api_key="scoped-token",
            api_url="https://api.example.test",
            transport=httpx.MockTransport(handler),
        ) as client:
            return await client.usage()

    async_usage = asyncio.run(scenario())
    assert usage.tier == "premium"
    assert usage.remaining == async_usage.remaining == 95
    assert usage.reset_at == "2026-10-13T00:00:00Z"
    assert usage.raw["object"] == "usage"
    assert repr(usage) == "Usage(plan='premium', credits=95/100 remaining)"
    assert [(request.method, str(request.url)) for request in captured] == [
        ("GET", "https://api.example.test/api/v2/usage")
    ] * 2
    assert captured[0].headers["x-api-key"] == "scoped-token"


def test_usage_on_a_server_without_the_endpoint_raises_a_clear_error() -> None:
    def handler(request: httpx.Request):
        return httpx.Response(
            404,
            json={"error": {"code": "http_error", "message": "Not Found", "request_id": "r-1"}},
        )

    with Client(
        api_key="token", api_url="https://old.example.test", transport=httpx.MockTransport(handler)
    ) as client:
        with pytest.raises(DeepMedChemError) as sync_error:
            client.usage()

    async def scenario():
        async with AsyncClient(
            api_key="token",
            api_url="https://old.example.test",
            transport=httpx.MockTransport(handler),
        ) as client:
            await client.usage()

    with pytest.raises(DeepMedChemError) as async_error:
        asyncio.run(scenario())
    for error in (sync_error.value, async_error.value):
        assert error.code == "usage_unavailable"
        assert error.status_code == 404
        assert error.request_id == "r-1"
        assert "/api/v2/usage" in str(error)


def test_usage_keeps_other_errors_unchanged() -> None:
    def handler(request: httpx.Request):
        return httpx.Response(401, json={"error": {"code": "unauthorized", "message": "nope"}})

    with Client(
        api_key="token", api_url="https://api.example.test", transport=httpx.MockTransport(handler)
    ) as client:
        with pytest.raises(DeepMedChemError) as error:
            client.usage()
    assert error.value.code == "unauthorized"


def _run_resource(status="queued"):
    terminal = status in {"completed", "completed_with_errors", "failed", "cancelled"}
    return {
        "id": "run_123",
        "object": "run",
        "kind": "selection_batch",
        "status": status,
        "progress": {
            "total": 1,
            "pending": 0 if terminal else 1,
            "running": 0,
            "succeeded": 1 if status == "completed" else 0,
            "failed": 0,
            "cancelled": 0,
        },
        "last_event_sequence": 1,
        "links": {},
    }


def test_simple_methods_use_distinct_public_operations() -> None:
    captured = []

    def handler(request: httpx.Request):
        captured.append((request.method, request.url.path, json.loads(request.read() or b"{}")))
        return httpx.Response(200, json={"results": []})

    with Client(
        api_key="scoped-token",
        api_url="https://example.test",
        transport=httpx.MockTransport(handler),
    ) as client:
        client.search("CCO", database="enamine-real-v5a")
        client.search_cheese("CCO", database="enamine-real-v5a", scorer="shape")
        client.search_substructure("C(=O)N", query_format="smarts", database="enamine-real-v5a")
        client.sample(database="enamine-real-v5a", count=10, seed=42)

    assert [value[1] for value in captured] == [
        "/api/v2/search",
        "/api/v2/search_cheese",
        "/api/v2/search_substructure",
        "/api/v2/sample",
    ]
    assert "scorer" not in captured[0][2]
    assert captured[1][2]["scorer"] == "shape"
    assert captured[2][2]["query"] == {"format": "smarts", "value": "C(=O)N"}
    assert captured[3][2]["seed"] == 42


def test_client_attribution_is_configurable() -> None:
    def handler(request: httpx.Request):
        assert request.headers["x-dmc-client"] == "navigator-cli"
        assert request.headers["x-dmc-client-version"] == "0.4.0"
        assert request.headers["x-dmc-sdk-version"] == __version__
        assert request.headers["user-agent"].startswith("navigator-cli/0.4.0 ")
        assert f"deepmedchem/{__version__}" in request.headers["user-agent"]
        return httpx.Response(200, json={"spaces": []})

    with Client(
        api_key="token",
        api_url="https://example.test",
        application="navigator-cli",
        application_version="0.4.0",
        transport=httpx.MockTransport(handler),
    ) as client:
        client.catalog()


def test_safe_request_retries_transient_service_response() -> None:
    attempts = 0

    def handler(request: httpx.Request):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(503, json={"error": {"code": "overloaded"}})
        return httpx.Response(200, json={"libraries": []})

    with Client(
        api_key="token",
        api_url="https://example.test",
        max_retries=1,
        retry_backoff=0,
        transport=httpx.MockTransport(handler),
    ) as client:
        assert client.catalog() == {"libraries": []}
    assert attempts == 2


def test_selection_builder_is_copy_on_write_and_round_trips() -> None:
    base = Selection.from_database("enamine-real-v5a").ranked()
    aspirin = (
        base.reference("aspirin", smiles="CC(=O)Oc1ccccc1C(=O)O")
        .maximize_similarity("rdkit.ecfp4_tanimoto", reference="aspirin")
        .require_different_scaffold("rdkit.bemis_murcko", reference="aspirin")
        .require_pattern("alpha-amino-acid/v1", min_count=1)
        .where("rdkit.mol_wt", gt=250, units="Da")
        .limit(100)
        .max_per_scaffold(5)
        .include("properties", "constraint_evidence", "execution_plan")
    )
    assert base.to_dict()["references"] == []
    payload = aspirin.to_dict()
    assert payload["constraints"]["properties"][0]["operator"] == "gt"
    assert payload["constraints"]["relationships"][0]["operator"] == "different"
    assert "shortlist_multiplier" not in payload["execution"]
    assert Selection.model_validate(json.loads(aspirin.to_json())).to_dict() == payload
    loaded_yaml = __import__("yaml").safe_load(aspirin.to_yaml())
    assert Selection.model_validate(loaded_yaml).to_dict() == payload


def test_selection_combines_similarity_thresholds_with_ranking() -> None:
    base = (
        Selection.from_database("enamine-real-v5a")
        .ranked()
        .reference("query", smiles="CC(=O)Oc1ccccc1C(=O)O")
    )
    selection = (
        base.require_similarity("rdkit.ecfp4_tanimoto", reference="query", gte=0.4, lt=0.85)
        .require_similarity("cheese.shape", reference="query", gt=0.7)
        .maximize_similarity("cheese.shape", reference="query")
    )
    payload = selection.to_dict()
    assert payload["constraints"]["relationships"] == [
        {
            "type": "similarity_threshold",
            "reference_id": "query",
            "metric_id": metric,
            "operator": operator,
            "value": value,
        }
        for metric, operator, value in [
            ("rdkit.ecfp4_tanimoto", "gte", 0.4),
            ("rdkit.ecfp4_tanimoto", "lt", 0.85),
            ("cheese.shape", "gt", 0.7),
        ]
    ]
    assert payload["objectives"] == [
        {
            "type": "similarity",
            "reference_id": "query",
            "metric_id": "cheese.shape",
            "direction": "maximize",
        }
    ]
    # Ranking and thresholds live in separate lists, so call order does not matter.
    reordered = (
        base.maximize_similarity("cheese.shape", reference="query")
        .require_similarity("rdkit.ecfp4_tanimoto", reference="query", gte=0.4, lt=0.85)
        .require_similarity("cheese.shape", reference="query", gt=0.7)
    )
    assert reordered.to_dict() == payload
    assert Selection.model_validate(json.loads(selection.to_json())).to_dict() == payload
    assert "relationships" not in base.to_dict()["constraints"]


@pytest.mark.parametrize(
    ("bounds", "message"),
    [
        ({}, "at least one"),
        ({"gt": 0.1, "gte": 0.2}, "at most one lower"),
        ({"lt": 0.8, "lte": 0.9}, "at most one lower"),
        ({"gte": float("nan")}, "finite"),
        ({"lte": float("inf")}, "finite"),
        ({"gte": "0.5"}, "finite"),
        ({"gte": True}, "not True/False"),
        ({"lt": False}, "not True/False"),
        ({"gte": 0.4, "lte": 0.3}, "no score can pass"),
        ({"gt": 0.4, "lte": 0.4}, "no score can pass"),
        ({"gte": 0.4, "lt": 0.4}, "no score can pass"),
    ],
)
def test_require_similarity_rejects_invalid_bounds(bounds, message) -> None:
    selection = Selection.from_database("enamine-real-v5a").ranked()
    with pytest.raises(ValueError, match=message):
        selection.require_similarity("rdkit.ecfp4_tanimoto", reference="query", **bounds)


def test_require_similarity_accepts_a_single_point_interval() -> None:
    selection = Selection.from_database("enamine-real-v5a").ranked()
    payload = selection.require_similarity(
        "cheese.shape", reference="query", gte=0.5, lte=0.5
    ).to_dict()
    assert [r["operator"] for r in payload["constraints"]["relationships"]] == ["gte", "lte"]


def test_selection_accepts_normalized_unpinned_database_release() -> None:
    payload = Selection.from_database("enamine-real-v5a").sample(seed=42).to_dict()
    payload["database"]["release_id"] = None
    assert Selection.model_validate(payload).to_dict()["database"]["release_id"] is None


def _combined_selection() -> Selection:
    return (
        Selection.from_database("enamine-real-v5a")
        .reference("query", smiles="CCO")
        .maximize_similarity("rdkit.ecfp4_tanimoto", reference="query")
        .require_preset("lipinski-ro5/v1")
        .where("rdkit.mol_wt", lte=450, units="Da")
        .acquire_predicted_property(
            "openadmet-herg-pchembl",
            direction="minimize",
            keep_fraction=0.25,
        )
        .include("properties", "objective_components")
        .limit(100)
    )


def test_selection_builds_exact_predicted_property_range() -> None:
    selection = (
        Selection.from_database("enamine-real-v5a")
        .reference("query", smiles="CCO")
        .maximize_similarity("rdkit.ecfp4_tanimoto", reference="query")
        .where_predicted_property(
            "openadmet-herg-pchembl", units="pChEMBL", lte=5.0
        )
    )

    condition = selection.to_dict()["constraints"]["predicted_properties"][0]
    assert condition["required_fidelity"] == "pinned_assembled_product_teacher"
    assert condition["operator"] == "lte"
    assert condition["value"] == 5.0


def _selection_response(selection: Selection) -> dict:
    return {
        "id": "sel_1",
        "object": "selection",
        "status": "completed",
        "selection_hash": "abc",
        "normalized_selection": selection.to_dict(),
        "results": [
            {
                "rank": 1,
                "smiles": "CCO",
                "properties": {"MolWt": 46.07},
                "acquisition": {
                    "endpoint_id": "openadmet-herg-pchembl",
                    "approximate_value": 4.0,
                    "predicted_value": 4.2,
                    "applicable": True,
                },
            }
        ],
        "acquisition": {
            "endpoint_id": "openadmet-herg-pchembl",
            "approximate_model_version": "herg-cp16@abc123",
            "predicted_model_version": "herg-teacher@def456",
            "direction": "minimize",
            "units": "pChEMBL",
            "qualification": "experimental-acquisition-only",
            "candidates_before": 400,
            "candidates_after": 100,
        },
    }


def test_sync_selection_emits_combined_document_and_models_acquisition() -> None:
    selection = _combined_selection()

    def handler(request: httpx.Request):
        assert json.loads(request.content) == selection.to_dict()
        return httpx.Response(200, json=_selection_response(selection))

    with Client(
        api_key="token",
        api_url="https://example.test",
        transport=httpx.MockTransport(handler),
    ) as client:
        result = client.selections.create(selection)

    assert result.acquisition.qualification == "experimental-acquisition-only"
    assert result.hits[0].acquisition.predicted_value == 4.2
    assert result.hits[0].properties == {"MolWt": 46.07}


def test_async_selection_emits_the_same_combined_document() -> None:
    async def scenario():
        selection = _combined_selection()

        async def handler(request: httpx.Request):
            assert json.loads(request.content) == selection.to_dict()
            return httpx.Response(200, json=_selection_response(selection))

        async with AsyncClient(
            api_key="token",
            api_url="https://example.test",
            transport=httpx.MockTransport(handler),
        ) as client:
            result = await client.selections.create(selection)
        assert result.acquisition.candidates_before == 400

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "arguments",
    [
        {"endpoint_id": "", "direction": "minimize", "keep_fraction": 0.25},
        {"endpoint_id": "herg", "direction": "lower", "keep_fraction": 0.25},
        {"endpoint_id": "herg", "direction": "minimize", "keep_fraction": 0},
        {"endpoint_id": "herg", "direction": "minimize", "keep_fraction": 1.1},
    ],
)
def test_acquisition_builder_validates_arguments_locally(arguments) -> None:
    selection = (
        Selection.from_database("db")
        .reference("query", smiles="CCO")
        .maximize_similarity("rdkit.ecfp4_tanimoto", reference="query")
    )
    with pytest.raises(ValueError):
        selection.acquire_predicted_property(**arguments)


def test_run_builder_creates_shared_template_and_unique_bindings() -> None:
    template = (
        Selection.from_database("enamine-real-v5a")
        .ranked()
        .maximize_similarity("rdkit.ecfp4_tanimoto", reference="query")
        .limit(10)
    )
    run = Run.selection_batch(
        template=template,
        items={"lead-001": {"query": "CCO"}, "lead-002": {"query": "CCN"}},
    )
    payload = run.to_dict()
    assert payload["schema_version"] == "run/1"
    assert payload["selection_template"]["references"] == []
    assert [item["id"] for item in payload["items"]] == ["lead-001", "lead-002"]


def test_runs_namespace_requires_idempotency_and_follows_result_cursors() -> None:
    paths = []

    def handler(request: httpx.Request):
        paths.append(str(request.url))
        if request.url.path == "/api/v2/runs":
            assert request.headers["idempotency-key"] == "campaign-1"
            return httpx.Response(202, json=_run_resource())
        if request.url.params.get("cursor") == "next":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "b",
                            "input_index": 1,
                            "status": "failed",
                            "error": {"code": "invalid_smiles"},
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "a",
                        "input_index": 0,
                        "status": "succeeded",
                        "result": {"results": []},
                    }
                ],
                "next_cursor": "next",
            },
        )

    selection = Selection.from_database("db").sample().limit(10)
    with Client(
        api_key="token",
        api_url="https://example.test",
        transport=httpx.MockTransport(handler),
    ) as client:
        run = client.runs.create(Run.selection(selection), idempotency_key="campaign-1")
        results = list(client.runs.iter_results(run.id))
    assert [item.id for item in results] == ["a", "b"]
    assert results[0].ok is True
    assert results[1].ok is False
    assert any("cursor=next" in value for value in paths)


def test_async_client_has_matching_simple_search() -> None:
    async def scenario():
        async def handler(request: httpx.Request):
            assert request.url.path == "/api/v2/search"
            return httpx.Response(200, json={"results": [], "request_id": "req_1"})

        async with AsyncClient(
            api_key="token",
            api_url="https://example.test",
            transport=httpx.MockTransport(handler),
        ) as client:
            result = await client.search("CCO", database="db")
            assert result.request_id == "req_1"

    asyncio.run(scenario())


def test_client_search_method_routes_without_changing_morgan_default() -> None:
    paths = []

    def handler(request: httpx.Request):
        paths.append((request.url.path, json.loads(request.content)))
        return httpx.Response(
            200,
            json={"results": [], "scorer": paths[-1][1].get("scorer", "morgan")},
        )

    with Client(
        api_key="token",
        api_url="https://example.test",
        transport=httpx.MockTransport(handler),
    ) as client:
        assert client.search("CCO", database="db").method == "morgan"
        assert client.search("CCO", database="db", method="shape").method == "shape"

    assert [path for path, _ in paths] == ["/api/v2/search", "/api/v2/search_cheese"]


def test_lightweight_result_is_an_aligned_molecule_sequence() -> None:
    result = SearchResult.model_validate(
        {
            "request_id": "req_1",
            "database_id": "db",
            "database_release": "2026.09",
            "scorer": "shape",
            "metric": "CHEESE shape cosine",
            "counts": {"returned": 2},
            "timing_ms": {"total": 12.5},
            "new_server_field": {"kept": True},
            "results": [
                {
                    "rank": 1,
                    "smiles": "CCO",
                    "score": 0.9,
                    "product_id": "p1",
                    "price": 163,
                },
                {"rank": 2, "smiles": "CCN", "score": None, "new_hit_field": 7},
            ],
        }
    )

    assert list(result) == result.smiles == ["CCO", "CCN"]
    assert result[0] == "CCO"
    assert result[:] == ["CCO", "CCN"]
    assert result.scores == [0.9, None]
    assert result.prices == [163, None]
    assert result.hits[0].price == 163
    assert result.ids == ["p1", None]
    assert result.hits[1].extra == {"new_hit_field": 7}
    assert result.meta.release == "2026.09"
    assert result.meta.elapsed_ms == 12.5
    assert result.raw["new_server_field"] == {"kept": True}
    assert result.results[0]["smiles"] == "CCO"
    assert repr(result) == "SearchResult(2 molecules, method='shape', database='db')"


def test_exact_results_keep_aligned_none_scores() -> None:
    payload = {"database_id": "db", "results": [{"index": 0, "smiles": "CCO"}]}
    sample = SampleResult.model_validate(payload)
    substructure = SubstructureResult.model_validate(payload)
    assert sample.scores == [None]
    assert substructure.scores == [None]
    assert sample.method == "sample"
    assert substructure.method == "substructure"


def test_error_does_not_expose_api_key() -> None:
    def handler(_request: httpx.Request):
        return httpx.Response(
            401,
            json={
                "error": {
                    "code": "unauthorized",
                    "message": "A valid API key is required.",
                    "request_id": "req_1",
                }
            },
        )

    client = Client(
        api_key="super-secret",
        api_url="https://example.test",
        transport=httpx.MockTransport(handler),
    )
    try:
        try:
            client.catalog()
        except DeepMedChemError as error:
            assert error.code == "unauthorized"
            assert error.request_id == "req_1"
            assert "super-secret" not in str(error)
        else:
            raise AssertionError("expected DeepMedChemError")
    finally:
        client.close()


# --- Retired classic CHEESE catalogues: the platform API decides ------------------


_SYNC_PATHS = {"/api/v2/search", "/api/v2/search_cheese", "/api/v2/search_substructure"}


def _platform(served=("enamine-real-v5a",), error=None):
    """A fake platform API that answers like v2 for databases it does not serve."""

    seen = []

    def handler(request: httpx.Request):
        body = json.loads(request.read() or b"null")
        path = request.url.path
        sent = re.search(r'"database(?:_id)?": "([^"]*)"', json.dumps(body))
        database_id = sent.group(1) if sent else None
        seen.append((path, database_id))
        if error is not None:
            return httpx.Response(400, json={"error": error})
        if database_id not in served:
            if path in _SYNC_PATHS | {"/api/v2/sample"}:
                return httpx.Response(
                    400,
                    json={
                        "error": {
                            "code": "unavailable_library",
                            "message": f"library not loaded: {database_id}",
                        }
                    },
                )
            return httpx.Response(
                400,
                json={
                    "error": {
                        "code": "capability_unavailable",
                        "message": "The selected database is not available.",
                        "field": "database.database_id",
                    }
                },
            )
        return httpx.Response(200, json={"results": [{"smiles": "CCO", "score": 1.0}]})

    return seen, httpx.MockTransport(handler)


def _client(transport) -> Client:
    return Client(api_key="ck_test", api_url="https://api.example.test", transport=transport)


@pytest.mark.parametrize("database", ["mcule-in-stock", "MOLPORT", "enamine-real", "ZINC15"])
def test_unserved_retired_databases_are_explained_after_the_platform_answers(database) -> None:
    seen, transport = _platform()
    selection = Selection.from_database(database).sample(seed=1).limit(1)
    calls = (
        lambda: client.search("CCO", database=database),
        lambda: client.search("CCO", database=database, method="shape"),
        lambda: client.search_cheese("CCO", database=database, scorer="esp"),
        lambda: client.search_substructure("C(=O)N", database=database),
        lambda: client.sample(database=database),
        lambda: client.selections.validate(selection),
        lambda: client.selections.create(selection),
        lambda: client.runs.estimate(Run.selection(selection)),
        lambda: client.runs.create(Run.selection(selection), idempotency_key="k"),
        lambda: client.search_many(["CCO"], database=database),
    )
    with _client(transport) as client:
        for call in calls:
            with pytest.raises(RetiredDatabaseError) as error:
                call()
            assert isinstance(error.value, ValueError)
            assert error.value.code == "retired_database"
            assert error.value.status_code == 400
            assert str(error.value).startswith(
                f"{database.upper()} was a classic CHEESE Search catalogue"
            )
            assert "dmc databases" in str(error.value)
    # Every call reached the platform once, with the ID it would serve the catalogue under.
    assert [database_id for _, database_id in seen] == [database.casefold()] * len(calls)


def test_async_unserved_retired_databases_are_explained() -> None:
    seen, transport = _platform()

    async def run():
        async with AsyncClient(
            api_key="ck_test", api_url="https://api.example.test", transport=transport
        ) as client:
            for call in (
                lambda: client.search("CCO", database="MOLPORT"),
                lambda: client.search_cheese("CCO", database="molport", scorer="shape"),
                lambda: client.search_substructure("C(=O)N", database="molport"),
                lambda: client.sample(database="molport"),
                lambda: client.selections.create(Selection.from_database("molport").sample()),
            ):
                with pytest.raises(RetiredDatabaseError, match="MOLPORT was a classic CHEESE"):
                    await call()

    asyncio.run(run())
    assert {database_id for _, database_id in seen} == {"molport"}


def test_retired_database_works_once_the_platform_serves_it() -> None:
    seen, transport = _platform(served=("molport",))
    with _client(transport) as client:
        assert client.search("CCO", database="MOLPORT").smiles == ["CCO"]
        assert len(client.sample(database="Molport")) == 1
    assert [database_id for _, database_id in seen] == ["molport", "molport"]


@pytest.mark.parametrize(
    "error",
    [
        # A served database that lacks one capability names the request field, not the database.
        {
            "code": "capability_unavailable",
            "message": "shape search is not available for molport",
            "field": "scorer",
            "details": {"capability": "search_cheese"},
        },
        {"code": "unsupported_capability", "message": "sampling is not supported"},
        {"code": "invalid_schema", "message": "limit must be at most 200", "field": "limit"},
    ],
)
def test_other_errors_about_retired_databases_are_not_rewritten(error) -> None:
    _, transport = _platform(error=error)
    with _client(transport) as client:
        with pytest.raises(DeepMedChemError) as caught:
            client.search("CCO", database="molport", method="shape")
    assert not isinstance(caught.value, RetiredDatabaseError)
    assert (caught.value.code, str(caught.value)) == (error["code"], error["message"])


def test_optimization_refusal_for_a_retired_database_is_not_rewritten() -> None:
    error = {
        "code": "capability_unavailable",
        "message": "molport is not offered for optimizations",
        "field": "database",
    }
    _, transport = _platform(error=error)
    with _client(transport) as client:
        with pytest.raises(DeepMedChemError) as caught:
            client.optimizations.create(
                database="molport", direction="maximize", budget=10, batch_size=5
            )
    assert not isinstance(caught.value, RetiredDatabaseError)
    assert str(caught.value) == "molport is not offered for optimizations"


def test_unserved_private_database_keeps_the_platform_message() -> None:
    _, transport = _platform()
    with _client(transport) as client:
        with pytest.raises(DeepMedChemError) as caught:
            client.search("CCO", database="Private-Space")
    assert not isinstance(caught.value, RetiredDatabaseError)
    assert caught.value.code == "unavailable_library"
    assert str(caught.value) == "library not loaded: Private-Space"


def test_unknown_and_private_databases_pass_through_to_the_platform_api() -> None:
    seen = []

    def handler(request: httpx.Request):
        seen.append(request)
        return httpx.Response(200, json={"results": []})

    with Client(
        api_key="ck_test",
        api_url="https://api.example.test",
        transport=httpx.MockTransport(handler),
    ) as client:
        client.search("CCO", database="My-Private-DB")
        client.search("CCO", database="enamine", method="shape")
    assert [(r.url.host, r.url.path) for r in seen] == [
        ("api.example.test", "/api/v2/search"),
        ("api.example.test", "/api/v2/search_cheese"),
    ]
    assert json.loads(seen[0].read())["database_id"] == "My-Private-DB"
    assert json.loads(seen[1].read())["database_id"] == "enamine-real-v5a"


def test_catalog_returns_the_platform_catalog_only() -> None:
    seen = []
    platform = {"libraries": [{"database_id": "enamine-real-v5a"}]}

    def handler(request: httpx.Request):
        seen.append(request)
        return httpx.Response(200, json=platform)

    transport = httpx.MockTransport(handler)
    with Client(api_key="ck_test", api_url="https://api.example.test", transport=transport) as c:
        catalog = c.catalog()

    async def run():
        async with AsyncClient(
            api_key="ck_test", api_url="https://api.example.test", transport=transport
        ) as client:
            return await client.catalog()

    assert catalog == asyncio.run(run()) == platform
    assert [str(request.url) for request in seen] == [
        "https://api.example.test/api/v2/catalog"
    ] * 2



def _search_client(handler, **kw):
    return Client(
        api_key="token",
        api_url="https://example.test",
        retry_backoff=0,
        transport=httpx.MockTransport(handler),
        **kw,
    )


def test_a_search_that_timed_out_is_not_sent_again() -> None:
    # The service may still be running it: a re-send would run the same search twice.
    attempts = []

    def handler(request: httpx.Request):
        attempts.append(request.url.path)
        raise httpx.ReadTimeout("no answer", request=request)

    with _search_client(handler, max_retries=2) as client:
        with pytest.raises(DeepMedChemError) as caught:
            client.search("CCO", database="chembl")
    assert attempts == ["/api/v2/search"]
    assert caught.value.code == "client_timeout"
    assert "not sent again" in str(caught.value)


def test_a_search_that_never_reached_the_service_is_sent_again() -> None:
    attempts = 0

    def handler(request: httpx.Request):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(200, json={"results": [{"smiles": "CCO", "rank": 1}]})

    with _search_client(handler, max_retries=1) as client:
        assert client.search("CCO", database="chembl").smiles == ["CCO"]
    assert attempts == 2


@pytest.mark.parametrize(("status", "resent"), [(503, True), (429, True), (504, False)])
def test_a_search_is_sent_again_only_when_the_service_did_not_admit_it(status, resent) -> None:
    attempts = 0

    def handler(request: httpx.Request):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(status, json={"error": {"code": "busy", "message": "busy"}})
        return httpx.Response(200, json={"results": []})

    with _search_client(handler, max_retries=1) as client:
        if resent:
            client.search("CCO", database="chembl")
        else:
            with pytest.raises(DeepMedChemError):
                client.search("CCO", database="chembl")
    assert attempts == (2 if resent else 1)


def test_reads_are_still_sent_again_after_a_timeout() -> None:
    attempts = 0

    def handler(request: httpx.Request):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.ReadTimeout("slow", request=request)
        return httpx.Response(200, json={"libraries": []})

    with _search_client(handler, max_retries=1) as client:
        assert client.catalog() == {"libraries": []}
    assert attempts == 2


def test_the_client_waits_longer_than_the_search_budget() -> None:
    seen = []

    def handler(request: httpx.Request):
        seen.append(request.extensions["timeout"]["read"])
        return httpx.Response(200, json={"results": []})

    with _search_client(handler, timeout=45.0) as client:
        client.search_substructure("c1ccccc1", database="chembl", timeout_seconds=60)
        client.search("CCO", database="chembl")
    assert seen == [75.0, 45.0]


def test_async_search_that_timed_out_is_not_sent_again() -> None:
    attempts = []

    def handler(request: httpx.Request):
        attempts.append(request.url.path)
        raise httpx.ReadTimeout("no answer", request=request)

    async def scenario():
        async with AsyncClient(
            api_key="token",
            api_url="https://example.test",
            retry_backoff=0,
            max_retries=2,
            transport=httpx.MockTransport(handler),
        ) as client:
            await client.search("CCO", database="chembl")

    with pytest.raises(DeepMedChemError) as caught:
        asyncio.run(scenario())
    assert attempts == ["/api/v2/search"]
    assert caught.value.code == "client_timeout"
