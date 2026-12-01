"""One installation URL discovers and routes the libraries in this customer's kit."""

import asyncio
import json

import httpx
import pytest

from deepmedchem import AsyncClient, Client, DeepMedChemError, UnsupportedOnPremError

SITE = "https://customer.internal"
CURRENT = {"database_id": "local-stock", "kind": "enumerated"}
OPTIONAL = {
    "database_id": "PRIVATE-INDEX",
    "kind": "legacy_clustered",
    "product_count": 123,
    "capabilities": {"search": True, "search_cheese": ["shape"]},
    "limits": {"sync_search_results": 3},
}


class Site:
    def __init__(self):
        self.catalogues = [OPTIONAL]
        self.enabled = True
        self.unavailable = False
        self.requests = []

    def __call__(self, request):
        path = request.url.path
        body = json.loads(request.content or b"null")
        self.requests.append((path, body))
        assert request.url.host == "customer.internal"
        assert "x-api-key" not in request.headers
        if path == "/api/v2/catalog":
            return httpx.Response(
                200,
                json={"libraries": [CURRENT], "deployment": "customer"},
                headers={"X-Cheese-Legacy-Catalog": "enabled"} if self.enabled else {},
            )
        if path == "/api/legacy/catalog":
            assert self.enabled
            if self.unavailable:
                return httpx.Response(503, json={"message": "clustered engine unavailable"})
            return httpx.Response(200, json={"libraries": self.catalogues})
        if path == "/api/legacy/search":
            assert self.enabled and not self.unavailable
            assert body == {
                "database_id": OPTIONAL["database_id"],
                "query_smiles": "CCO",
                "limit": 1,
                "mode": body["mode"],
            }
            return httpx.Response(
                200,
                json={"results": [{"rank": 1, "smiles": "CCO", "catalog_id": "abc", "score": 1}]},
            )
        if path == "/api/v2/search" and body["database_id"] == CURRENT["database_id"]:
            return httpx.Response(200, json={"results": [], "database_id": CURRENT["database_id"]})
        return httpx.Response(
            404,
            json={
                "error": {
                    "code": "unavailable_library",
                    "message": "Library is absent from this site",
                }
            },
        )


@pytest.fixture
def site(monkeypatch):
    import deepmedchem.client as client_module

    monkeypatch.delenv("DEEPMEDCHEM_ON_PREM_URL", raising=False)
    monkeypatch.setenv("DEEPMEDCHEM_API_KEY", "hosted-secret")

    def forbidden(*args, **kwargs):
        pytest.fail("the explicit customer site must never consult cloud settings")

    monkeypatch.setattr(client_module, "load_config", forbidden)
    return Site()


def test_customer_url_discovers_refreshes_and_routes_only_installed_indexes(site):
    with Client(api_url=SITE, transport=httpx.MockTransport(site)) as client:
        assert client.is_on_prem and not client.is_guest
        result = client.search("CCO", database="private-index", limit=1)
        assert result.database_id == OPTIONAL["database_id"] == result.hits[0].database_id
        assert list(result.scores) == [1.0]
        assert [path for path, _ in site.requests] == [
            "/api/v2/catalog",
            "/api/legacy/catalog",
            "/api/legacy/search",
        ]
        catalog = client.catalog()
        assert catalog == {"deployment": "customer", "libraries": [CURRENT, OPTIONAL]}
        assert client.search("CCO", database="local-stock").database_id == "local-stock"
        site.catalogues = []
        assert client.catalog()["libraries"] == [CURRENT]
        with pytest.raises(DeepMedChemError, match="absent from this site"):
            client.search("CCO", database="private-index", limit=1)
        site.enabled = False
        assert client.catalog()["libraries"] == [CURRENT]
        assert site.requests[-1][0] == "/api/v2/catalog"


def test_reject_unsupported_clustered_operations_before_search(site):
    with Client(api_url=SITE, transport=httpx.MockTransport(site)) as client:
        client.catalog()
        requests = len(site.requests)
        for args in ({"where": "mw<400"}, {"method": "esp"}, {"include_synthons": True}):
            with pytest.raises(UnsupportedOnPremError) as caught:
                client.search("CCO", database="PRIVATE-INDEX", limit=1, **args)
            assert caught.value.code == "capability_unavailable"
        with pytest.raises(ValueError, match="1 to 3"):
            client.search("CCO", database="PRIVATE-INDEX", limit=4)
        with pytest.raises(UnsupportedOnPremError):
            client.search_substructure("CO", database="PRIVATE-INDEX")
        with pytest.raises(UnsupportedOnPremError):
            client.sample(database="PRIVATE-INDEX", count=1)
        with pytest.raises(UnsupportedOnPremError):
            client.search("CCO", database="auto", databases=["PRIVATE-INDEX"])
        assert len(site.requests) == requests


def test_unavailable_optional_service_preserves_native_and_reports_error(site):
    site.unavailable = True
    with Client(api_url=SITE, transport=httpx.MockTransport(site), max_retries=0) as client:
        catalog = client.catalog()
        assert catalog["libraries"] == [CURRENT]
        assert catalog["legacy_catalog_error"] == "clustered engine unavailable"
        assert client.search("CCO", database="local-stock").database_id == "local-stock"
        with pytest.raises(DeepMedChemError, match="clustered engine unavailable"):
            client.search("CCO", database="PRIVATE-INDEX")
        site.unavailable = False
        assert client.catalog()["libraries"] == [CURRENT, OPTIONAL]


def test_async_customer_url_routes_without_prior_discovery(site):
    async def check():
        async with AsyncClient(api_url=SITE, transport=httpx.MockTransport(site)) as client:
            results = await asyncio.gather(
                *[
                    client.search("CCO", database="PRIVATE-INDEX", method="shape", limit=1)
                    for _ in range(2)
                ]
            )
            assert all(hit.scorer == "shape" for hit in results)
            assert [path for path, _ in site.requests].count("/api/legacy/catalog") == 1
            with pytest.raises(UnsupportedOnPremError):
                await client.search_substructure("C", database="PRIVATE-INDEX")
            site.enabled = False
            assert (await client.catalog())["libraries"] == [CURRENT]

    asyncio.run(check())


def test_cli_lists_and_searches_with_customer_url(site, monkeypatch, capsys):
    import deepmedchem.cli as cli

    monkeypatch.setattr(
        cli, "Client", lambda **kw: Client(transport=httpx.MockTransport(site), **kw)
    )
    assert cli.main(["databases", "--api-url", SITE, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["libraries"] == [CURRENT, OPTIONAL]
    assert (
        cli.main(["search", "CCO", "-d", "PRIVATE-INDEX", "-n", "1", "--on-prem", SITE, "--json"])
        == 0
    )
    assert json.loads(capsys.readouterr().out)["database_id"] == "PRIVATE-INDEX"
