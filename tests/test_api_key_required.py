"""The hosted API has no guest tier: keyless clients fail locally, before any request."""

import asyncio
import warnings

import httpx
import pytest

import deepmedchem as dmc
import deepmedchem.cli as cli
import deepmedchem.client as client_module


@pytest.fixture(autouse=True)
def no_credentials(monkeypatch):
    monkeypatch.setattr(client_module, "resolve_api_key", lambda *a, **kw: None)


def unexpected(request):
    raise AssertionError(f"keyless request sent: {request.method} {request.url.path}")


OPERATIONS = [
    lambda c: c.catalog(),
    lambda c: c.usage(),
    lambda c: c.search("CCO", database="enamine"),
    lambda c: c.search("CCO", database="enamine", method="shape"),
    lambda c: c.sample(database="enamine"),
    lambda c: c.search_substructure("C", database="enamine"),
    lambda c: c.optimizations.list(),
]


def _call(asynchronous, operation, **options):
    options.setdefault("transport", httpx.MockTransport(unexpected))
    if asynchronous:

        async def run():
            async with dmc.AsyncClient(**options) as client:
                assert not client.is_guest
                return await operation(client)

        return asyncio.run(run())
    with dmc.Client(**options) as client:
        assert not client.is_guest
        return operation(client)


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("operation", OPERATIONS)
def test_no_key_fails_before_network(asynchronous, operation):
    with pytest.raises(dmc.DeepMedChemError, match="requires an API key") as error:
        _call(asynchronous, operation)
    assert error.value.code == "missing_api_key"
    assert "https://cheese.deepmedchem.com/" in str(error.value)


@pytest.mark.parametrize("asynchronous", [False, True])
def test_no_key_facades_fail_before_network(asynchronous):
    options = {"transport": httpx.MockTransport(unexpected)}
    with pytest.raises(dmc.DeepMedChemError) as error:
        if asynchronous:
            asyncio.run(dmc.aio.search("CCO", database="enamine", **options))
        else:
            dmc.search("CCO", database="enamine", **options)
    assert error.value.code == "missing_api_key"


@pytest.mark.parametrize("client_class", [dmc.Client, dmc.AsyncClient])
def test_constructing_without_a_key_does_not_raise(client_class):
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        client = client_class(transport=httpx.MockTransport(unexpected))
    assert client.is_guest is False


@pytest.mark.parametrize("asynchronous", [False, True])
def test_guest_true_is_deprecated_and_ignores_saved_credentials(monkeypatch, asynchronous):
    def lookup(*args, **kwargs):
        raise AssertionError("guest=True must not look up any credentials")

    monkeypatch.setattr(client_module, "resolve_api_key", lookup)
    with pytest.warns(DeprecationWarning, match="guest=True is deprecated"):
        with pytest.raises(dmc.DeepMedChemError) as error:
            _call(asynchronous, lambda c: c.catalog(), guest=True)
    assert error.value.code == "missing_api_key"


@pytest.mark.parametrize("asynchronous", [False, True])
def test_guest_true_via_facade_is_deprecated(asynchronous):
    options = {"guest": True, "transport": httpx.MockTransport(unexpected)}
    with pytest.warns(DeprecationWarning):
        with pytest.raises(dmc.DeepMedChemError) as error:
            if asynchronous:
                asyncio.run(dmc.aio.catalog(**options))
            else:
                dmc.catalog(**options)
    assert error.value.code == "missing_api_key"


@pytest.mark.parametrize("client_class", [dmc.Client, dmc.AsyncClient])
@pytest.mark.parametrize(
    "credentials", [{"api_key": "explicit"}, {"credential_provider": lambda: "x"}]
)
def test_guest_still_rejects_conflicting_explicit_credentials(client_class, credentials):
    with pytest.warns(DeprecationWarning):
        with pytest.raises(ValueError, match="guest=True cannot be combined"):
            client_class(guest=True, **credentials)


@pytest.mark.parametrize("asynchronous", [False, True])
def test_configured_key_is_sent_and_401_is_not_retried(monkeypatch, asynchronous):
    monkeypatch.setattr(client_module, "resolve_api_key", lambda *a, **kw: "invalid-key")
    seen = []

    def handler(request):
        seen.append(request)
        assert request.headers["x-api-key"] == "invalid-key"
        return httpx.Response(
            401,
            json={"error": {"code": "unauthorized", "message": "A valid API key is required."}},
        )

    with pytest.raises(dmc.DeepMedChemError) as error:
        _call(asynchronous, lambda c: c.catalog(), transport=httpx.MockTransport(handler))
    assert len(seen) == 1
    assert error.value.code == "unauthorized"
    assert error.value.status_code == 401


def test_429_is_retried_like_any_rate_limit(monkeypatch):
    monkeypatch.setattr(client_module, "resolve_api_key", lambda *a, **kw: "key")
    monkeypatch.setattr(client_module.time, "sleep", lambda _seconds: None)
    seen = []

    def handler(request):
        seen.append(request)
        if len(seen) == 1:
            return httpx.Response(429, json={"error": {"code": "rate_limited"}})
        return httpx.Response(200, json={"databases": []})

    with dmc.Client(transport=httpx.MockTransport(handler), retry_backoff=0) as client:
        client.catalog()
    assert len(seen) == 2


def test_cli_guest_flag_is_deprecated_and_reports_missing_key(capsys):
    with pytest.warns(DeprecationWarning):
        assert cli.main(["search", "CCO", "-d", "enamine", "--guest"]) == 1
    captured = capsys.readouterr()
    assert "--guest is deprecated" in captured.err
    assert "missing_api_key" in captured.err


def test_cli_without_a_key_reports_missing_key(capsys):
    assert cli.main(["sample", "-d", "enamine"]) == 1
    captured = capsys.readouterr()
    assert "missing_api_key" in captured.err
    assert "https://cheese.deepmedchem.com/" in captured.err
