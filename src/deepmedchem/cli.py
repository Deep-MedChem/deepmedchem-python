"""Standard-library CLI for DeepMedChem: authentication, catalog, searches, usage, optimization."""

from __future__ import annotations

import argparse
import csv
import json
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Iterable, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import __version__
from .auth import LoginError, browser_login, can_open_browser
from .auto import routing_database, synthesis_days
from .chemistry import ExcludeStructure, RequireStructure
from .client import Client, DeepMedChemError
from .config import (
    FILE_STORE,
    CredentialError,
    config_path,
    configured_on_prem_url,
    credentials_path,
    delete_all_api_keys,
    delete_api_key,
    get_stored_api_key,
    load_config,
    resolve_profile,
    save_api_key,
)
from .databases import DATABASE_DETAILS, DATABASE_DISPLAY_ORDER, resolve_database
from .export import FORMATS, check_export_dependencies, infer_format, write_result
from .models import (
    Batch,
    OptimizationResource,
    OptimizationResult,
    SearchResult,
    SynthesisEstimate,
    Usage,
)
from .optimization import _constraints, _drive, _filename, _objectives, normalize_scores
from .ordering import open_order_drafts, prepare_order, procurement_contacts
from .subsets import (
    SUBSETS,
    Filters,
    Pattern,
    sample_selection,
    search_filters,
    similarity_selection,
)

SEARCH_METHODS = ("morgan", "shape", "esp")
BATCH_CONFIRM = 50  # batch runs above this many queries ask before starting


# --- Presentation helpers ----------------------------------------------------


def _format_table(
    headers: Sequence[str],
    rows: Iterable[Sequence[Any]],
    *,
    align_right: Sequence[bool] | None = None,
) -> str:
    """Render a plain, monospace table with a single header rule."""

    cells = [[("" if value is None else str(value)) for value in row] for row in rows]
    widths = [len(header) for header in headers]
    for row in cells:
        for index, value in enumerate(row):
            widths[index] = max(widths[index], len(value))
    right = list(align_right or [False] * len(headers))

    def render(row: Sequence[str]) -> str:
        parts = []
        for index, value in enumerate(row):
            width = widths[index]
            parts.append(value.rjust(width) if right[index] else value.ljust(width))
        return "  ".join(parts).rstrip()

    lines = [render(list(headers)), "  ".join("-" * width for width in widths)]
    lines.extend(render(row) for row in cells)
    return "\n".join(lines)


def _human_count(value: Any) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "-"
    for suffix, scale in (("T", 1e12), ("B", 1e9), ("M", 1e6), ("K", 1e3)):
        if number >= scale:
            return f"{number / scale:.1f}".rstrip("0").rstrip(".") + suffix
    return f"{int(number)}"


def _price(value: int | None) -> str:
    return f"${value}" if value is not None else "-"


def _score(value: float | None) -> str:
    return f"{value:.4f}" if value is not None else "-"


def _date(value: str | None) -> str:
    """Trim an ISO timestamp to its calendar date for compact display."""

    if value and len(value) >= 10 and value[4] == "-" and value[7] == "-":
        return value[:10]
    return value or "?"


def _duration(seconds: int | None) -> str:
    if seconds is None:
        return "?"
    hours, rest = divmod(max(int(seconds), 0), 3600)
    minutes = rest // 60
    return f"{hours}h {minutes:02d}m"


def _library_count(library: dict[str, Any]) -> str:
    size = _human_count(library.get("product_count"))
    if size != "-" and (library.get("population") or {}).get("count_is_estimate"):
        return f"~{size}"
    return size


def _print_database_table(catalog: dict[str, Any], *, detailed: bool = False) -> None:
    priority = {database_id: index for index, database_id in enumerate(DATABASE_DISPLAY_ORDER)}
    libraries = sorted(
        catalog.get("libraries") or [],
        key=lambda library: priority.get(str(library.get("database_id") or ""), len(priority)),
    )
    legacy = [library for library in libraries if library.get("kind") == "legacy_clustered"]
    libraries = [library for library in libraries if library.get("kind") != "legacy_clustered"]
    contacts = procurement_contacts()
    rows = []
    for library in libraries:
        database_id = str(library.get("database_id") or "")
        contact = contacts.get(database_id.casefold())
        pricing = library.get("pricing") or {}
        details = DATABASE_DETAILS.get(database_id, {})
        row = [
            details.get("abbreviation", database_id),
            _library_count(library),
            "yes" if pricing.get("available") else "-",
            contact.email if contact else "-",
        ]
        if detailed:
            row = [
                row[0],
                database_id,
                details.get("biosolveit", "-"),
                details.get("type", "-"),
                row[1],
                details.get("availability", "-"),
                details.get("success", "-"),
                row[2],
                row[3],
                details.get("url", "-"),
            ]
        rows.append(row)
    headers = ["abbreviation", "molecules", "prices", "orders"]
    if detailed:
        headers = [
            "abbreviation",
            "database_id",
            "biosolveit_mapping",
            "type",
            "molecules",
            "availability",
            "success",
            "prices",
            "orders",
            "link",
        ]
    print(_format_table(headers, rows, align_right=[h == "molecules" for h in headers]))
    print()
    if legacy:
        print("Legacy clustered libraries (similarity search only)")
        print(_format_table(["database_id", "molecules"], [
            [library["database_id"], _library_count(library)] for library in legacy
        ]))
        print()
    if catalog.get("legacy_catalog_error"):
        print(f"Legacy catalogue unavailable: {catalog['legacy_catalog_error']}", file=sys.stderr)
    print(f"{len(rows) + len(legacy)} databases. Lead times vary by database; see --detailed.")
    print("Order or request quotes by email, or run `dmc order results.csv`.")
    if detailed:
        print("Availability and success: provider estimates; releases may differ.")
        if any(row[1] == "vast-2026-h2" for row in rows):
            print("VAST H2 2026: average lead time 2-4 weeks; synthesis success 85%+ (XtalPi).")
        print("* No direct mapping: CHEMriya is a related Otava collection.")
        print("** No direct mapping: our Enamine version uses public Enamine building blocks.")
        print(
            "Only live API catalog entries are listed; other CHEESE UI databases are coming soon."
        )


def _catalog_entry(client: Client, database_id: str | None) -> dict[str, Any] | None:
    """Look up the catalog record of ``database_id`` (name, size); ``None`` when unavailable."""

    if not database_id:
        return None
    try:
        catalog = client.catalog()
    except DeepMedChemError:
        return None
    wanted = database_id.casefold()
    for library in catalog.get("libraries") or []:
        if str(library.get("database_id") or "").casefold() == wanted:
            return library
    return None


def _auto_catalog_entry(client: Client, result: SearchResult) -> dict[str, Any]:
    """Sum the catalogue populations of successfully searched database releases."""

    summary = {"name": "automatic search"}
    if result.all_sources_searched is False:
        summary["name"] += ", partial results"
    sources = {
        (source["database_id"], source.get("release_id"))
        for source in (result.routing or {}).get("sources", [])
        if source.get("status") == "succeeded"
    }
    if not sources:
        return summary
    try:
        catalog = client.catalog()
    except DeepMedChemError:
        return summary
    libraries = {
        (library["database_id"], library.get("release_id")): library
        for library in catalog.get("libraries", [])
    }
    matched = [libraries.get(source, {}) for source in sources]
    counts = [library.get("product_count") for library in matched]
    if any(type(count) is not int or count < 0 for count in counts):
        return summary
    summary["product_count"] = sum(counts)
    populations = [library["population"] for library in matched if library.get("population")]
    if populations:
        summary["population"] = {
            "count_is_estimate": any(p.get("count_is_estimate") for p in populations)
        }
    return summary


def _result_summary(result: SearchResult, library: dict[str, Any] | None) -> list[str]:
    """Short, human sentences about what was searched and how the hits scored."""

    meta = result.meta
    name = (library or {}).get("name") or (
        "automatic search" if meta.database == "auto" else meta.database or "the database"
    )
    size = _library_count(library) if library else "-"
    unit = "source combinations" if (library or {}).get("population") else "molecules"
    space = f"{size} {unit} ({name})" if size != "-" else str(name)
    elapsed = f" in {meta.elapsed_ms:.0f} ms" if meta.elapsed_ms is not None else ""
    count = len(result)
    if meta.method == "sample":
        return [f"Random sample of {count} from {space}."]
    if meta.method == "substructure":
        return [f"Searched {space}{elapsed}.", f"{count} exact substructure matches returned."]
    lines = [f"Searched {space}{elapsed}."]
    scores = [score for score in result.scores if score is not None]
    if scores:
        metric = meta.metric or meta.method or "similarity"
        lines.append(f"Similarity range: {min(scores):.2f}-{max(scores):.2f} {metric}.")
    return lines


def _synthesis_label(hit, library=None) -> str:
    # An auto row's timing and price belong to its representative source, not an
    # arbitrary alternative in sources. Never mix offers when displaying a row.
    availability = hit.availability or (library or {}).get("availability")
    if availability == "in_stock":
        return "in stock"
    estimate = hit.synthesis
    if estimate is None and (library or {}).get("synthesis"):
        estimate = SynthesisEstimate.model_validate(library["synthesis"])
    return estimate.label if estimate else "unknown"


def _print_result_table(result: SearchResult, *, library: dict[str, Any] | None = None) -> None:
    method = result.meta.method
    auto = result.database_id == "auto"
    headers = ["rank"] + (["database"] if auto else [])
    right = [True] + ([False] if auto else [])
    if method != "sample":
        headers += ["match" if method == "substructure" else "score"]
        right += [method != "substructure"]
    headers += ["price", "synthesis", "smiles"]
    right += [True, False, False]
    rows = []
    for hit in result.hits:
        row = [hit.rank]
        if auto:
            database = hit.database_id or "unknown"
            row += [DATABASE_DETAILS.get(database, {}).get("abbreviation", database)]
        if method != "sample":
            row += ["exact" if method == "substructure" else _score(hit.score)]
        row += [_price(hit.price), _synthesis_label(hit, library), hit.smiles]
        rows.append(row)
    print(_format_table(headers, rows, align_right=right))
    print()
    for line in _result_summary(result, library):
        print(line)


# --- Argument parsing ----------------------------------------------------------


def _add_connection_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        # Deprecated: the hosted API has no guest tier. Accepted so old scripts get the
        # missing-key error instead of an argparse error.
        "--guest", action="store_true", help=argparse.SUPPRESS
    )
    parser.add_argument("--profile", help="Named profile (default: active profile)")
    parser.add_argument(
        "--on-prem", metavar="SITE_URL",
        help="Use an account-free local CHEESE V2 installation",
    )
    parser.add_argument("--api-url", help="Base URL of the CHEESE site")
    parser.add_argument("--json", action="store_true", help="Print the raw JSON response")


def _add_output_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "-o",
        "--output",
        metavar="FILE",
        help="Save results to FILE (.csv, .sdf, .smi, .json, or .html; inferred from the suffix)",
    )
    parser.add_argument(
        "--html-limit",
        type=int,
        default=100,
        metavar="N",
        help="Maximum number of structures drawn in HTML output (default: 100)",
    )
    parser.add_argument(
        "--format",
        choices=FORMATS,
        help="Output format when it cannot be inferred from --output",
    )
    parser.add_argument("--include-synthons", action="store_true", help=argparse.SUPPRESS)


def _count_range(text: str) -> tuple[int, int | None]:
    match = re.fullmatch(r"(\d+)(?:-(\d*))?", text.strip())
    if not match:
        raise ValueError(f"write a count as N, N-M or N- (at least N), got {text!r}")
    low = int(match.group(1))
    if match.group(2) is None:
        return low, low
    return low, int(match.group(2)) if match.group(2) else None


def _add_filter_options(parser: argparse.ArgumentParser, *, structures: bool = True) -> None:
    parser.add_argument("--query-file", metavar="FILE.json", help="Reusable native structure query")
    group = parser.add_argument_group(
        "filters",
        "restrict results; every returned molecule satisfies all filters (see `dmc subsets`)",
    )
    group.add_argument(
        "--subset",
        action="append",
        metavar="NAME",
        help="Named virtual subset, e.g. amino-acids, ro5, druglike (repeatable; also "
        "-d DATABASE:NAME)",
    )
    group.add_argument(
        "--where",
        action="append",
        metavar="EXPR",
        help="Property filter: mw, logp, hbd, hba, rotb, tpsa, fsp3, arom, e.g. 'mw<=450', "
        "'tpsa=40..90', '1<=hbd<=3' (repeatable)",
    )
    if structures:
        group.add_argument(
            "--require",
            action="append",
            metavar="SMARTS",
            help="Results must contain this SMARTS (repeatable)",
        )
        group.add_argument(
            "--require-count",
            action="append",
            nargs=2,
            metavar=("N[-M]", "SMARTS"),
            help="Results must contain SMARTS N times, N-M times, or N- (at least N) times",
        )
        group.add_argument(
            "--exclude",
            action="append",
            metavar="SMARTS",
            help="Results must not contain this SMARTS (repeatable)",
        )
    group.add_argument(
        "--max-price",
        metavar="USD",
        help="Maximum catalogue price per molecule in USD (1 mg, US delivery), e.g. 200; "
        "molecules without a price are dropped",
    )
    group.add_argument(
        "--keep-unpriced",
        action="store_true",
        help="With --max-price, also return molecules whose price is unknown",
    )
    group.add_argument(
        "--explain",
        action="store_true",
        help="Explain source routing or validate the selection without searching (no credit)",
    )


def _print_usage(usage: Usage) -> None:
    print(f"plan:      {usage.plan or 'unknown'}")
    if usage.unlimited:
        print(f"credits:   unlimited ({usage.used:,} used today)")
        return
    remaining = "?" if usage.remaining is None else f"{usage.remaining:,}"
    limit = "?" if usage.limit is None else f"{usage.limit:,}"
    print(f"credits:   {remaining} of {limit} remaining today ({usage.used:,} used)")
    if usage.reset_at:
        print(f"resets:    {usage.reset_at} (in {_duration(usage.seconds_to_reset)})")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dmc",
        description="Search DeepMedChem chemical spaces from the terminal.",
    )
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)

    login = commands.add_parser("login", help="Save a CHEESE API key securely")
    login.add_argument("--profile")
    login.add_argument("--no-browser", action="store_true")
    login.add_argument("--token-stdin", action="store_true")
    login.add_argument("--timeout", type=int, default=600)

    status = commands.add_parser("status", help="Show profile and authentication status")
    status.add_argument("--profile")
    status.add_argument("--verify", action="store_true")
    status.add_argument("--json", action="store_true")

    logout = commands.add_parser("logout", help="Remove locally stored credentials")
    logout.add_argument("--profile")
    logout.add_argument("--all", action="store_true")

    databases = commands.add_parser(
        "databases", aliases=["catalog"], help="List searchable databases and their pricing"
    )
    _add_connection_options(databases)
    databases.add_argument(
        "--detailed", action="store_true", help="Show full IDs, mappings and provider details"
    )

    usage = commands.add_parser("usage", help="Show account plan and remaining daily credits")
    _add_connection_options(usage)

    search = commands.add_parser("search", help="Similarity search for a SMILES query")
    search.add_argument("smiles", nargs="?", help="Query molecule as SMILES")
    search.add_argument(
        "-d", "--database", help="Database abbreviation or full ID (default: auto, synthon spaces)"
    )
    search.add_argument(
        "-m", "--method", choices=SEARCH_METHODS, default="morgan", help="Similarity method"
    )
    search.add_argument(
        "-n", "--limit", type=int, default=20, help="Number of hits (per query with --input)"
    )
    search.add_argument(
        "--synthesis",
        type=synthesis_days,
        metavar="DAYS",
        help="Maximum vendor-declared synthesis time in business days, e.g. 7d",
    )
    search.add_argument(
        "--all",
        dest="include_catalogues",
        action="store_true",
        help="Also search orderable in-stock and enumerated catalogues",
    )
    search.add_argument(
        "--availability",
        choices=("in_stock", "make_on_demand"),
        help="Restrict vendor availability (use --all for in-stock catalogues)",
    )
    search.add_argument("--timeout-seconds", type=int, default=30, help="Auto search time budget")
    batch = search.add_argument_group(
        "batch search", "search many query molecules from a file, each separately"
    )
    batch.add_argument(
        "-i", "--input", metavar="FILE", help="Query molecules from .smi, .txt, .csv, .tsv or .sdf"
    )
    batch.add_argument("--smiles-column", help="SMILES column in a CSV/TSV input")
    batch.add_argument("--id-column", help="ID column in a CSV/TSV input (or SDF property)")
    batch.add_argument(
        "--yes", action="store_true", help=f"Skip the confirmation above {BATCH_CONFIRM} molecules"
    )
    batch.add_argument(
        "--state",
        metavar="FILE",
        help="Where to save the run state (default: <output>.run.json or "
        "./deepmedchem-batch-<run id>.json)",
    )
    batch.add_argument(
        "--resume", metavar="STATE_FILE", help="Reconnect to a saved batch run instead of a new one"
    )
    _add_filter_options(search)
    _add_output_options(search)
    _add_connection_options(search)

    substructure = commands.add_parser("substructure", help="Exact SMILES/SMARTS substructure")
    substructure.add_argument("query", nargs="?", help="Substructure query")
    substructure.add_argument(
        "--query-file", metavar="FILE.json", help="Reusable native structure query"
    )
    substructure.add_argument(
        "-d", "--database", default="auto", help="Database abbreviation or full ID (default: auto)"
    )
    substructure.add_argument(
        "-f",
        "--format-in",
        choices=("smiles", "smarts"),
        default="smarts",
        dest="query_format",
        help="Query language (default: smarts)",
    )
    substructure.add_argument("-n", "--limit", type=int, default=100, help="Number of hits")
    substructure.add_argument(
        "--timeout-seconds", type=int, default=30, help="Server-side search budget"
    )
    substructure.add_argument("--where", action="append", help="Descriptor bound, e.g. mw<=400")
    substructure.add_argument("--require", action="append", help="Required SMARTS (repeatable)")
    substructure.add_argument("--exclude", action="append", help="Excluded SMARTS (repeatable)")
    substructure.add_argument("--max-price", type=float, help="Maximum USD price")
    substructure.add_argument("--keep-unpriced", action="store_true")
    _add_output_options(substructure)
    _add_connection_options(substructure)

    sample = commands.add_parser("sample", help="Draw random molecules from a database")
    sample.add_argument("-d", "--database", required=True, help="Database abbreviation or full ID")
    sample.add_argument("-n", "--count", type=int, default=100, help="Number of molecules")
    sample.add_argument("--seed", type=int, help="Reproducible sampling seed")
    _add_filter_options(sample, structures=False)
    _add_output_options(sample)
    _add_connection_options(sample)

    subsets = commands.add_parser("subsets", help="List named virtual subsets usable with --subset")
    subsets.add_argument("--json", action="store_true", help="Print definitions as JSON")

    order = commands.add_parser(
        "order", help="Prepare vendor email drafts from a DeepMedChem results CSV"
    )
    order.add_argument("input", metavar="RESULTS.csv", help="Search results CSV")
    order.add_argument(
        "--get-quote",
        action="store_true",
        help="Ask vendors to confirm price and availability instead of initiating an order",
    )
    order.add_argument(
        "-d",
        "--database",
        help="Database ID when the input CSV has no database/database_id column",
    )
    order.add_argument("--output-dir", metavar="DIR", help="Directory for request artifacts")
    order.add_argument("--to", help="Override the vendor recipient (combines all rows)")
    order.add_argument("--cc", default="info@deepmedchem.com", help=argparse.SUPPRESS)
    order.add_argument("--amount-mg", type=float, help="Requested amount per molecule")
    order.add_argument("--name", help="Name used in the email closing")
    order.add_argument(
        "--no-open", action="store_true", help="Create files without opening an email client"
    )
    _add_optimize_parser(commands)
    return parser


def _add_optimize_parser(commands) -> None:
    optimize = commands.add_parser(
        "optimize",
        help="Optimize your own score over a chemical space with Navigator (ask/tell)",
        description=(
            "Navigator proposes molecules, your scorer scores them, the scores go back. "
            "`run` drives the whole loop with a shell command; `ask` and `tell` split it for "
            "HPC queues."
        ),
    )
    actions = optimize.add_subparsers(dest="optimize_command", required=True, metavar="COMMAND")

    run = actions.add_parser(
        "run",
        help="Run the loop with a scoring command until the budget is spent",
        description=(
            "Create (or resume) NAME with internal --objectives and/or an external --score-cmd. "
            "The command receives {input}, a CSV with id,smiles, and must write {output}, a CSV "
            "with id,score and optionally status, error and metric columns. Re-running the same "
            "command resumes."
        ),
    )
    run.add_argument("name", metavar="NAME", help="Optimization name; re-running it resumes")
    run.add_argument("-d", "--database", required=True, help="Database abbreviation or full ID")
    direction = run.add_mutually_exclusive_group(required=True)
    direction.add_argument(
        "--minimize",
        dest="direction",
        action="store_const",
        const="minimize",
        help="Lower scores are better (docking)",
    )
    direction.add_argument(
        "--maximize",
        dest="direction",
        action="store_const",
        const="maximize",
        help="Higher scores are better (predicted activity)",
    )
    run.add_argument("--budget", type=int, default=1000, help="Molecules to score in total")
    run.add_argument("--batch-size", type=int, default=100, help="Molecules per batch")
    run.add_argument(
        "--score-cmd",
        metavar="CMD",
        help="Shell command with {input} and {output} placeholders, "
        "e.g. './dock.sh {input} {output}'",
    )
    run.add_argument("--strategy", help="Navigator strategy (default: gamma_diversity_screening)")
    run.add_argument("--druglike", action="store_true", help="Apply the druglike filter")
    run.add_argument(
        "--property",
        action="append",
        default=[],
        metavar="NAME=MIN:MAX",
        help="Descriptor range, e.g. MolWt=:500 or TPSA=20:140 (repeatable)",
    )
    run.add_argument("--query-file", metavar="FILE.json", help="Reusable native structure query")
    run.add_argument(
        "--constraints",
        metavar="FILE.json",
        help="Typed descriptor/structure constraints checked before custom scoring",
    )
    for flag, metavar, help in (
        ("--require-pattern", "ID", "Require a registered structure pattern"),
        ("--exclude-pattern", "ID", "Exclude a registered structure pattern"),
        ("--require-smarts", "SMARTS", "Require an inline SMARTS pattern"),
        ("--exclude-smarts", "SMARTS", "Exclude an inline SMARTS pattern"),
    ):
        run.add_argument(
            flag,
            action="append",
            default=[],
            metavar=metavar,
            help=f"{help} (repeatable; combined with --constraints)",
        )
    run.add_argument(
        "--objectives", metavar="FILE.json", help="Built-in or mixed normalized objective terms"
    )
    run.add_argument("--seed", type=int, help="Engine seed (default 0)")
    run.add_argument(
        "--scorer", metavar="JSON", help='Scorer identity to pin, e.g. \'{"name": "glide"}\''
    )
    run.add_argument("--hit-threshold", type=float, help="Score threshold defining a hit")
    run.add_argument("--objective-name", help="Label of the score, e.g. docking_score")
    run.add_argument("--units", help="Units of the score, e.g. kcal/mol")
    run.add_argument(
        "--work-dir",
        metavar="DIR",
        help="Keep each batch's input and output CSV here (default: a temporary directory)",
    )
    run.add_argument("--quiet", action="store_true", help="Do not print per-round progress")
    _add_connection_options(run)

    transition = actions.add_parser("transition", help="Switch strategy after the pending batch")
    transition.add_argument("name")
    transition.add_argument("strategy")
    transition.add_argument("--idempotency-key", required=True)
    _add_connection_options(transition)
    seeds = actions.add_parser("seeds", help="Queue measured seeds from a JSON list")
    seeds.add_argument("name")
    seeds.add_argument("input")
    seeds.add_argument("--mode", choices=("external", "synthon"), required=True)
    seeds.add_argument("--scorer", metavar="JSON", help="Same scorer identity as the run")
    seeds.add_argument("--idempotency-key", required=True)
    _add_connection_options(seeds)

    ask = actions.add_parser(
        "ask",
        help="Write the pending batch to a CSV (id,smiles)",
        description=(
            "Exit codes: 0 batch written; 3 no batch ready within --wait; 4 the optimization "
            "has finished."
        ),
    )
    ask.add_argument("name", metavar="NAME", help="Optimization name or id")
    ask.add_argument("-o", "--output", metavar="FILE", help="CSV to write (default: BATCH_ID.csv)")
    ask.add_argument(
        "--wait",
        type=float,
        default=300.0,
        metavar="SECONDS",
        help="How long to wait for a batch (default: 300)",
    )
    _add_connection_options(ask)

    tell = actions.add_parser("tell", help="Submit a scores CSV (id,score[,status,error,...])")
    tell.add_argument("name", metavar="NAME", help="Optimization name or id")
    tell.add_argument("scores", metavar="SCORES.csv", help="CSV with id and score columns")
    tell.add_argument(
        "--batch", metavar="BATCH_ID", help="Batch the scores belong to (default: the pending one)"
    )
    tell.add_argument("--scorer", metavar="JSON", help="Scorer identity, checked against the pin")
    _add_connection_options(tell)

    status = actions.add_parser("status", help="Show one optimization, or list them all")
    status.add_argument("name", metavar="NAME", nargs="?", help="Optimization name or id")
    _add_connection_options(status)

    listing = actions.add_parser("list", help="List your optimizations")
    listing.add_argument("--status", dest="status_filter", help="Only this status")
    _add_connection_options(listing)

    results = actions.add_parser("results", help="Show or export the scored molecules")
    results.add_argument("name", metavar="NAME", help="Optimization name or id")
    results.add_argument("--top", type=int, metavar="N", help="Only the N best molecules")
    results.add_argument(
        "--order", choices=("best", "round"), default="best", help="Sort order (default: best)"
    )
    results.add_argument("-o", "--output", metavar="FILE", help="Write the rows to a CSV file")
    _add_connection_options(results)

    for action in ("cancel", "resume"):
        command = actions.add_parser(
            action,
            help="Cancel an optimization" if action == "cancel" else "Resume a paused optimization",
        )
        command.add_argument("name", metavar="NAME", help="Optimization name or id")
        _add_connection_options(command)


# --- Commands -----------------------------------------------------------------


def _profile(args, config) -> str:
    selected = resolve_profile(args.profile, config)
    config.profile(selected)
    return selected


def _open_client(args) -> Client:
    if getattr(args, "on_prem", None) is not None:
        if args.profile or args.guest or args.api_url:
            raise ValueError(
                "--on-prem supplies the site URL and cannot be combined with --profile, "
                "--guest or --api-url"
            )
        return Client(on_prem=True, api_url=args.on_prem)
    if getattr(args, "guest", False):
        print(
            "warning: --guest is deprecated; the hosted API now requires an API key. "
            "Create a free account at https://cheese.deepmedchem.com/ and run `dmc login`.",
            file=sys.stderr,
        )
    if args.api_url and not args.profile and not args.guest:
        return Client(api_url=args.api_url)
    config = load_config()
    profile = _profile(args, config)
    return Client(
        profile=profile,
        api_url=getattr(args, "api_url", None),
        **({"guest": True} if getattr(args, "guest", False) else {}),
    )


def _login(args) -> int:
    config = load_config()
    profile = _profile(args, config)
    if args.token_stdin:
        token = sys.stdin.read().strip()
        if not token:
            raise ValueError("stdin did not contain an API key")
    else:
        target = config.profile(profile)
        open_browser = not args.no_browser and can_open_browser()

        def started(code: str, url: str) -> None:
            print()
            print(f"  Approval code: {code}")
            print(f"  Approval URL:  {url}")
            print()
            if open_browser:
                print("If the browser did not open, paste the URL into any browser.")
            else:
                print(
                    "Open the URL in a browser on any device, sign in or create a CHEESE account,"
                )
                print("and approve the connection. The code above must match what the page shows.")
            print("Waiting for approval… (Ctrl+C to cancel)", flush=True)

        if open_browser:
            print(f"Opening {target.web_url} to approve this device…")
        elif args.no_browser:
            print(f"Starting login for {target.web_url} without opening a browser…")
        else:
            print(f"No display detected; starting login for {target.web_url} without a browser…")
        token, _, _ = browser_login(
            target.web_url,
            application="deepmedchem-python",
            open_browser=open_browser,
            timeout=args.timeout,
            on_started=started,
        )
    store = save_api_key(token, profile=profile)
    if store == FILE_STORE:
        print(
            f"Authenticated (profile: {profile}). No OS keyring is available here, so the "
            f"credential was saved to {credentials_path()} (mode 0600)."
        )
    else:
        print(f"Authenticated (profile: {profile}). Credential saved in the OS credential store.")
    return _verify_saved_key(profile)


def _verify_saved_key(profile: str) -> int:
    """Confirm the stored key is accepted by the API so a bad key surfaces at login time."""

    try:
        with Client(profile=profile) as client:
            client.catalog()
    except DeepMedChemError as error:
        if error.status_code == 401:
            print(
                "warning: the API rejected the approved key (it may be expired or revoked). "
                "Run `dmc login` again and choose 'Create a new key' or enable auto-renew "
                "on the approval page.",
                file=sys.stderr,
            )
            return 1
        print(f"warning: could not verify the key yet: {error}", file=sys.stderr)
    return 0


def _status(args) -> int:
    config = load_config()
    profile = _profile(args, config)
    target = config.profile(profile)
    authenticated = bool(get_stored_api_key(profile=profile))
    payload = {
        "profile": profile,
        "api_url": target.api_url,
        "web_url": target.web_url,
        "config_path": str(config_path()),
        "authenticated": authenticated,
    }
    if args.verify:
        if not authenticated:
            payload["verified"] = False
            payload["error"] = "no stored credential"
        else:
            try:
                with Client(profile=profile) as client:
                    client.catalog()
                payload["verified"] = True
            except DeepMedChemError as error:
                payload["verified"] = False
                payload["error"] = str(error)
    if args.json:
        print(json.dumps(payload, sort_keys=True))
    else:
        for key, value in payload.items():
            print(f"{key}: {value}")
    return 0 if payload.get("verified", True) else 1


def _logout(args) -> int:
    config = load_config()
    if args.all:
        delete_all_api_keys(config)
        print("All local DeepMedChem credentials removed.")
    else:
        profile = _profile(args, config)
        delete_api_key(profile=profile)
        print(f"Local credential removed (profile: {profile}).")
    return 0


def _usage(args) -> int:
    with _open_client(args) as client:
        usage = client.usage()
    if args.json:
        print(json.dumps(usage.raw, indent=2, sort_keys=True))
    else:
        _print_usage(usage)
    return 0


def _databases(args) -> int:
    with _open_client(args) as client:
        catalog = client.catalog()
    if args.json:
        print(json.dumps(catalog, indent=2, sort_keys=True))
    else:
        _print_database_table(catalog, detailed=args.detailed)
    return 0


def _check_output(args) -> None:
    """Fail before the request if the chosen output file cannot be written."""

    if getattr(args, "output", None):
        check_export_dependencies(args.format or infer_format(args.output))


def _emit_result(args, result: SearchResult, client: Client | None = None) -> int:
    library = None
    if not args.json and client is not None:
        library = (
            _auto_catalog_entry(client, result)
            if result.database_id == "auto"
            else _catalog_entry(client, result.meta.database)
        )
    if args.output:
        selected = args.format or infer_format(args.output)
        written = write_result(result, args.output, format=selected, html_limit=args.html_limit)
        total = len(result)
        saved = f"{written} of {total}" if written < total and selected == "html" else written
        message = f"Saved {saved} molecules to {args.output} ({selected})."
        if written < total and selected == "html":
            message += " Use --html-limit to draw more."
        if not args.json:
            _print_result_table(result, library=library)
            print(message)
        else:
            print(json.dumps(result.raw, indent=2, sort_keys=True))
            print(message, file=sys.stderr)
        return 0
    if args.json:
        print(json.dumps(result.raw, indent=2, sort_keys=True))
    else:
        _print_result_table(result, library=library)
    return 0


def _search(args) -> int:
    given = [
        name
        for name, value in (
            ("SMILES", args.smiles),
            ("--input", args.input),
            ("--resume", args.resume),
        )
        if value
    ]
    if len(given) != 1:
        raise ValueError(
            "give exactly one of: a SMILES query, --input FILE, or --resume STATE_FILE"
        )
    database, filters = _cli_filters(args) if args.database else (args.database, Filters())
    if args.resume or args.input:
        if (
            filters
            or args.explain
            or args.synthesis is not None
            or args.include_catalogues
            or args.availability
            or args.timeout_seconds != 30
        ):
            raise ValueError(
                "routing options, filters and --explain apply to one query; "
                "batch search (--input) does not take them yet"
            )
        # Batch accepts only .csv/.json, so it needs no RDKit check and keeps its
        # own, clearer message for anything else.
        return _search_many(args)
    args.database = args.database or "auto"
    database, filters = _cli_filters(args)
    if (
        database == "auto"
        or args.synthesis is not None
        or args.include_catalogues
        or args.availability
    ):
        return _auto_search(args, database, filters)
    if args.timeout_seconds != 30:
        raise ValueError("--timeout-seconds requires automatic database selection")
    if filters or args.explain:
        selection = similarity_selection(
            args.smiles,
            database=database,
            filters=filters,
            method=args.method,
            limit=args.limit,
            include_synthons=args.include_synthons,
        )
        return _run_selection(args, selection, filters)
    # Before the request is made or charged: a missing RDKit must fail here, not
    # after the search has been paid for.
    _check_output(args)
    with _open_client(args) as client:
        result = client.search(
            args.smiles,
            database=args.database,
            method=args.method,
            limit=args.limit,
            include_synthons=args.include_synthons,
        )
        return _emit_result(args, result, client)


def _auto_search(args, database, filters) -> int:
    database, databases, include_catalogues = routing_database(
        database,
        synthesis=args.synthesis,
        include_catalogues=args.include_catalogues,
    )
    if database != "auto":
        raise ValueError("--availability requires automatic database selection")
    options = dict(
        method=args.method,
        limit=args.limit,
        include_synthons=args.include_synthons,
        subset=list(filters.subsets),
        where=filters.where,
        require=filters.require,
        exclude=filters.exclude,
        max_price=filters.max_price,
        keep_unpriced=filters.keep_unpriced,
        structure_query=filters.structure_query,
        synthesis=args.synthesis,
        include_catalogues=include_catalogues,
        availability=args.availability,
        databases=databases,
        timeout_seconds=args.timeout_seconds,
    )
    if not args.explain:
        _check_output(args)
    with _open_client(args) as client:
        if args.explain:
            plan = client.plan_search(args.smiles, **options)
            if args.json:
                print(json.dumps(plan, indent=2))
            else:
                rows = [[item["database_id"], "selected", ""] for item in plan["selected"]]
                rows += [
                    [item["database_id"], "excluded", item["reason"]] for item in plan["excluded"]
                ]
                print(_format_table(["database", "status", "reason"], rows))
                print("Nothing was run and no search credit was used.")
            return 0 if plan["selected"] else 1
        result = client.search(args.smiles, database="auto", **options)
        code = _emit_result(args, result, client)
        if not args.json:
            _print_filter_notes(result, filters, requested=args.limit)
        return code


def _cli_filters(args) -> tuple[str, Filters]:
    require = list(getattr(args, "require", None) or [])
    for count, smarts in getattr(args, "require_count", None) or []:
        low, high = _count_range(count)
        require.append(Pattern(smarts, low, high))
    return search_filters(
        args.database,
        structure_query=_query_file(args),
        subset=args.subset,
        where=args.where,
        require=require,
        exclude=getattr(args, "exclude", None),
        max_price=getattr(args, "max_price", None),
        keep_unpriced=getattr(args, "keep_unpriced", False),
    )


def _run_selection(args, selection, filters: Filters) -> int:
    """Run (or with --explain only describe) one filtered search or sample."""

    if args.explain:
        return _explain(args, selection)
    _check_output(args)
    with _open_client(args) as client:
        result = client.selections.create(selection)
        code = _emit_result(args, result, client)
    if not args.json:
        _print_filter_notes(result, filters, requested=selection.to_dict()["portfolio"]["limit"])
    return code


def _explain(args, selection) -> int:
    document = selection.to_dict()
    with _open_client(args) as client:
        validation = client.selections.validate(document)
        estimate = client.selections.estimate(document) if validation.valid else None
    if args.json:
        print(
            json.dumps(
                {
                    "selection": document,
                    "validation": validation.raw,
                    "estimate": estimate.raw if estimate else None,
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 0 if validation.valid else 1
    print(json.dumps(document, indent=2))
    print()
    print(f"valid: {validation.valid}")
    for item in validation.constraint_execution:
        message = f" - {item.get('message')}" if item.get("message") else ""
        print(f"  {item.get('path')}: {item.get('status')}{message}")
    for warning in validation.warnings:
        print(f"warning: {warning.get('message') or warning}")
    if estimate is not None:
        print(f"execution: {estimate.execution_tier}")
    print("Nothing was run and no credit was used.")
    return 0 if validation.valid else 1


def _print_filter_notes(result: SearchResult, filters: Filters, *, requested: int) -> None:
    if filters:
        print("Filters (checked by the server on every result):")
        for line in filters.describe():
            print(f"  {line}")
    anchored = result.counts.get("anchored_constraints")
    if anchored:
        print(f"Search restricted to synthons that can carry: {', '.join(anchored)}.")
    for warning in result.warnings:
        if warning.code == "partial_results" and len(result) < requested:
            print(
                f"Only {len(result)} of {requested} requested molecules satisfy the filters "
                "among the candidates the server examined.",
                file=sys.stderr,
            )
        else:
            print(f"warning: {warning.message or warning.code}", file=sys.stderr)


def _subsets(args) -> int:
    if args.json:
        payload = {
            name: {
                "version": subset.version,
                "description": subset.description,
                "definition": subset.definition(),
                "note": subset.note or None,
                "kind": "structure" if subset.structural else "property",
            }
            for name, subset in SUBSETS.items()
        }
        print(json.dumps(payload, indent=2))
        return 0
    rows = [
        [name, "structure" if subset.structural else "property", subset.description]
        for name, subset in SUBSETS.items()
    ]
    print(_format_table(["subset", "kind", "description"], rows))
    print()
    print("Use: dmc search SMILES -d DATABASE --subset NAME  (or -d DATABASE:NAME).")
    print("Definitions: dmc subsets --json")
    return 0


def _batch_progress():
    """Return a progress printer that only reports when done/failed counts change."""

    shown = []

    def report(progress) -> None:
        done = progress.succeeded + progress.failed + progress.cancelled
        line = f"{done}/{progress.total} queries done ({progress.failed} failed)"
        if shown and shown[-1] == line:
            return
        shown.append(line)
        if sys.stderr.isatty():
            print(f"\r{line}", end="", file=sys.stderr, flush=True)
        else:
            print(line, file=sys.stderr, flush=True)

    return report


def _search_many(args) -> int:
    def say(message: str = "") -> None:
        # With --json, stdout carries only the JSON document; status lines go to stderr.
        print(message, file=sys.stderr if args.json else sys.stdout, flush=True)

    if args.output and Path(args.output).suffix.lower() not in {".csv", ".json"}:
        raise ValueError("batch results can be saved as .csv or .json")
    with _open_client(args) as client:
        try:
            result = _run_batch(args, client, say)
        except _BatchStopped as stopped:
            return stopped.code
        except KeyboardInterrupt:
            if getattr(args, "on_prem", None):
                print("Local batch interrupted.", file=sys.stderr)
                return 130
            state_path = getattr(args, "_state_path", None)
            if state_path is None:
                print("\nInterrupted; nothing was submitted.", file=sys.stderr)
                return 130
            print(
                f"\nInterrupted. The run continues on the server; reconnect with:\n"
                f"  dmc search --resume {state_path}",
                file=sys.stderr,
            )
            return 130
        except DeepMedChemError:
            state_path = getattr(args, "_state_path", None)
            if state_path is not None:
                print(
                    f"Reconnect without paying again: dmc search --resume {state_path}",
                    file=sys.stderr,
                )
            raise
        if sys.stderr.isatty():
            print(file=sys.stderr)
    if args.json:
        print(json.dumps(result.to_dict(), indent=2, sort_keys=True))
    else:
        _print_batch_summary(result)
    if args.output:
        rows = result.to_file(args.output)
        unit = "rows" if args.output.lower().endswith(".csv") else "queries"
        say(f"Saved {rows} {unit} to {args.output}.")
    # 0 only if the run completed and every query succeeded; failed, cancelled or
    # never-run queries give exit code 3.
    return 0 if result.complete else 3


class _BatchStopped(Exception):
    def __init__(self, code: int) -> None:
        super().__init__(code)
        self.code = code


def _run_batch(args, client, say):
    """Start (or reconnect to) the batch run described by ``args`` and wait for it."""

    from .batch import (
        build_run,
        ensure_started,
        load_state,
        read_queries,
        start_batch,
        wait_and_collect,
    )

    if getattr(args, "on_prem", None) and (args.resume or args.state):
        raise ValueError("Local search batches run in this client. Remove --state or --resume.")
    if args.resume:
        state_path = Path(args.resume)
        args._state_path = state_path
        state = load_state(state_path)
        if state.get("run_id"):
            say(f"Reconnecting to run {state['run_id']} ({len(state['queries'])} queries).")
        else:
            say(
                f"The run was not confirmed as created; re-sending it with the saved "
                f"key ({len(state['queries'])} queries, no double charge)."
            )
        ensure_started(client, state, state_path)
    else:
        if not args.database:
            raise ValueError("the following argument is required: -d/--database")
        database_id = resolve_database(args.database)
        queries = read_queries(
            args.input, smiles_column=args.smiles_column, id_column=args.id_column
        )
        duplicates = len(queries) - len({query.smiles for query in queries})
        note = f" ({duplicates} repeat an earlier SMILES and are kept)" if duplicates else ""
        say(f"Read {len(queries)} query molecules from {args.input}{note}.")
        if getattr(args, "on_prem", None):
            return client.search_many(
                queries, database=database_id, method=args.method, limit=args.limit,
                on_progress=_batch_progress(),
            )
        run = build_run(queries, database=database_id, method=args.method, limit=args.limit)
        estimate = client.runs.estimate(run)
        items = (estimate.get("work") or {}).get("items", len(queries))
        say(
            f"Estimate: {items} queries x {args.limit} hits on {database_id}; "
            f"up to {items} credits (1 per successful query, failures refunded)."
        )
        if items > BATCH_CONFIRM and not args.yes:
            if not sys.stdin.isatty():
                raise ValueError(f"add --yes to run {items} queries without a prompt")
            if input("Start the run? [y/N] ").strip().lower() not in {"y", "yes"}:
                say("Cancelled; nothing was submitted.")
                raise _BatchStopped(1)
        if args.state:
            state_path = Path(args.state)
        elif args.output:
            state_path = Path(f"{args.output}.run.json")
        else:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            state_path = Path(f"deepmedchem-batch-{stamp}-{uuid.uuid4().hex[:6]}.json")
        # The state (with the idempotency key) is written before the run is created,
        # so an interrupted create can be resumed without starting a second run.
        args._state_path = state_path
        state = start_batch(
            client,
            queries,
            database=database_id,
            method=args.method,
            limit=args.limit,
            state_file=state_path,
            key_prefix="cli-batch",
        )
        say(f"Started run {state['run_id']}; state saved to {state_path}.")
    return wait_and_collect(client, state, on_progress=_batch_progress(), state_file=state_path)


def _print_batch_summary(result) -> None:
    rows = []
    for item in result.queries:
        scores = [hit.score for hit in item.hits if hit.score is not None]
        status = "no hits" if item.succeeded and not item.hits else item.status
        rows.append(
            [
                item.query.query_id,
                status,
                len(item.hits),
                f"{max(scores):.4f}" if scores else "-",
                item.error_message or "",
            ]
        )
    print(
        _format_table(
            ["query", "status", "hits", "best", "error"],
            rows,
            align_right=[False, False, True, True, False],
        )
    )
    completion = (
        f"Run {result.run_id}, status {result.status}."
        if result.run_id else f"Local batch {result.status}."
    )
    print(
        f"{len(result.succeeded)} succeeded ({len(result.empty)} without hits), "
        f"{len(result.failed)} failed. {completion}"
    )


def _substructure(args) -> int:
    query = _query_file(args)
    if (args.query is None) == (query is None):
        raise ValueError("give exactly one of a query or --query-file")
    _check_output(args)
    with _open_client(args) as client:
        result = client.search_substructure(
            query if query is not None else args.query,
            query_format=args.query_format,
            where=args.where,
            require=args.require,
            exclude=args.exclude,
            max_price=args.max_price,
            keep_unpriced=args.keep_unpriced,
            database=args.database,
            limit=args.limit,
            timeout_seconds=args.timeout_seconds,
            include_synthons=args.include_synthons,
        )
        return _emit_result(args, result, client)


def _sample(args) -> int:
    database, filters = _cli_filters(args)
    if filters or args.explain:
        selection = sample_selection(
            database=database,
            filters=filters,
            count=args.count,
            seed=args.seed,
            include_synthons=args.include_synthons,
        )
        return _run_selection(args, selection, filters)
    _check_output(args)
    with _open_client(args) as client:
        result = client.sample(
            database=args.database,
            count=args.count,
            seed=args.seed,
            include_synthons=args.include_synthons,
        )
        return _emit_result(args, result, client)


def _order(args) -> int:
    bundle = prepare_order(
        args.input,
        get_quote=args.get_quote,
        database=args.database,
        output_dir=args.output_dir,
        to=args.to,
        cc=args.cc,
        amount_mg=args.amount_mg,
        name=args.name,
    )
    print(
        f"Prepared {len(bundle.drafts)} vendor request(s) for {bundle.molecule_count} molecule(s) "
        f"in {bundle.directory}."
    )
    for draft in bundle.drafts:
        print(f"  {draft.vendor}: {len(draft.molecules)} molecules -> {draft.email}")

    if args.no_open:
        print("Email drafts were not opened (--no-open). Use each vendor's email.txt.")
        return 0
    if not can_open_browser():
        print("No graphical mail client detected. Use each vendor's email.txt and molecules.csv.")
        return 0
    opened = open_order_drafts(bundle)
    if opened == len(bundle.drafts):
        print(f"Requested opening {opened} email draft(s). Review them before sending.")
    else:
        print(
            f"Requested opening {opened} of {len(bundle.drafts)} email draft(s). "
            "Use email.txt for any draft that did not open."
        )
    return 0


# --- Optimization commands ------------------------------------------------------------

OPTIMIZE_NOT_READY = 3
OPTIMIZE_FINISHED = 4
_MISSING_SCORE = {"", "nan", "none", "null", "na", "n/a"}
_INTEGER = re.compile(r"^[+-]?\d+$")


class ScoreCommandError(RuntimeError):
    """The scoring command failed; nothing was submitted."""


def _json_option(value: str | None, flag: str) -> dict[str, Any] | None:
    if value is None:
        return None
    try:
        parsed = json.loads(value)
    except ValueError as error:
        raise ValueError(f"{flag} must be a JSON object: {error}") from error
    if not isinstance(parsed, dict):
        raise ValueError(f"{flag} must be a JSON object")
    return parsed


def _property_options(values: Sequence[str]) -> dict[str, dict[str, float]] | None:
    properties: dict[str, dict[str, float]] = {}
    for value in values:
        name, separator, bounds = value.partition("=")
        low, colon, high = bounds.partition(":")
        if not separator or not colon or not name.strip():
            raise ValueError(
                f"--property must look like NAME=MIN:MAX (either bound may be empty): {value}"
            )
        entry = {}
        for key, text in (("min", low.strip()), ("max", high.strip())):
            if text:
                try:
                    entry[key] = float(text)
                except ValueError as error:
                    raise ValueError(f"--property {value}: {text!r} is not a number") from error
        properties[name.strip()] = entry
    return properties or None


def _csv_value(text: str) -> Any:
    if _INTEGER.match(text):
        return int(text)
    try:
        return float(text)
    except ValueError:
        return text


def read_scores_csv(path: str | Path) -> dict[str, dict[str, Any]]:
    """Read ``id,score[,status,error,metric...]`` rows into a mapping for normalize_scores()."""

    rows: dict[str, dict[str, Any]] = {}
    with open(path, newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        columns = [str(name).strip() for name in reader.fieldnames or []]
        if "id" not in columns or "score" not in columns:
            raise ValueError(
                f"{path} must have 'id' and 'score' columns; found {columns or 'no header'}"
            )
        for line, record in enumerate(reader, start=2):
            cells = {
                str(key).strip(): (value or "").strip()
                for key, value in record.items()
                if key is not None and isinstance(value, (str, type(None)))
            }
            molecule_id = cells.pop("id", "")
            if not molecule_id:
                raise ValueError(f"{path}:{line}: empty id")
            if molecule_id in rows:
                raise ValueError(f"{path}:{line}: duplicate id {molecule_id!r}")
            raw = cells.pop("score", "")
            entry: dict[str, Any] = {"score": None}
            if raw.lower() not in _MISSING_SCORE:
                try:
                    entry["score"] = float(raw)
                except ValueError:
                    entry["error"] = f"unparseable score {raw[:50]!r}"
            status = cells.pop("status", "")
            if status:
                entry["status"] = status
            error = cells.pop("error", "")
            if error:
                entry["error"] = error
            cells.pop("smiles", None)
            for key, value in cells.items():
                if key and value:
                    entry[key] = _csv_value(value)
            rows[molecule_id] = entry
    return rows


def _substitute(template: str, input_path: Path, output_path: Path) -> str:
    return template.replace("{input}", shlex.quote(str(input_path))).replace(
        "{output}", shlex.quote(str(output_path))
    )


def _score_with_command(
    template: str, batch: Batch, *, work_dir: str | None, quiet: bool
) -> list[dict[str, Any]]:
    directory = Path(work_dir) if work_dir else Path(tempfile.mkdtemp(prefix="dmc-optimize-"))
    directory.mkdir(parents=True, exist_ok=True)
    stem = _filename(batch.id)
    input_path = directory / f"{stem}.input.csv"
    output_path = directory / f"{stem}.scores.csv"
    batch.to_csv(input_path)
    if output_path.exists():
        output_path.unlink()
    command = _substitute(template, input_path, output_path)
    if not quiet:
        print(f"Scoring batch {batch.id} ({len(batch)} molecules): {command}", file=sys.stderr)
    finished = subprocess.run(command, shell=True, check=False)
    if finished.returncode != 0:
        raise ScoreCommandError(
            f"The score command exited with status {finished.returncode}; nothing was "
            f"submitted and batch {batch.id} stays pending. Its input is {input_path}."
        )
    if not output_path.is_file():
        raise ScoreCommandError(
            f"The score command did not write {output_path}; nothing was submitted and batch "
            f"{batch.id} stays pending."
        )
    rows = normalize_scores(batch, read_scores_csv(output_path))
    if not work_dir:
        shutil.rmtree(directory, ignore_errors=True)
    return rows


def _status_line(resource: OptimizationResource) -> str:
    reason = f" ({resource.status_reason})" if resource.status_reason else ""
    return f"{resource.status}{reason}"


def _print_optimization(resource: OptimizationResource) -> None:
    spec = resource.specification
    objective = spec.get("objective") or {}
    progress = resource.progress
    best = resource.best
    print(f"name:       {resource.name or '-'}")
    print(f"id:         {resource.id}")
    print(f"status:     {_status_line(resource)}")
    print(f"database:   {spec.get('database', '-')}")
    print(f"objective:  {objective.get('direction', '-')} {objective.get('name') or ''}".rstrip())
    print(f"strategy:   {spec.get('strategy') or (resource.engine or {}).get('strategy') or '-'}")
    print(f"round:      {resource.round}")
    print(
        f"scored:     {progress.scored}/{progress.budget} "
        f"({progress.valid} valid, {progress.failed} failed)"
    )
    if resource.pending_batch_id:
        print(f"pending:    {resource.pending_batch_id}")
    if best is not None:
        print(f"best:       {_score(best.score)}  {best.smiles or ''}  ({best.id})")


def _print_optimization_table(resources: Sequence[OptimizationResource]) -> None:
    rows = [
        [
            resource.name or "-",
            resource.id,
            _status_line(resource),
            resource.round,
            f"{resource.progress.scored}/{resource.progress.budget}",
            _score(resource.best.score) if resource.best is not None else "-",
        ]
        for resource in resources
    ]
    headers = ["name", "id", "status", "round", "scored", "best"]
    print(_format_table(headers, rows, align_right=[False, False, False, True, True, True]))
    print()
    print(f"{len(rows)} optimizations.")


def _print_observations(result: OptimizationResult, *, shown: int) -> None:
    rows = [
        [index, _score(row.score), row.status, row.round, row.id, row.smiles or ""]
        for index, row in enumerate(list(result)[:shown], start=1)
    ]
    headers = ["rank", "score", "status", "round", "id", "smiles"]
    print(_format_table(headers, rows, align_right=[True, True, False, True, False, False]))


def _optimization_constraints(args) -> dict[str, Any] | None:
    data = (
        _constraints(
            json.loads(Path(args.constraints).read_text(encoding="utf-8"))
            if args.constraints
            else None
        )
        or {}
    )
    flags = [
        *(RequireStructure(value) for value in args.require_pattern),
        *(ExcludeStructure(value) for value in args.exclude_pattern),
        *(RequireStructure(smarts=value) for value in args.require_smarts),
        *(ExcludeStructure(smarts=value) for value in args.exclude_smarts),
    ]
    if flags:
        structures = data.setdefault("structures", {})
        for group, conditions in _constraints(flags)["structures"].items():
            structures.setdefault(group, []).extend(conditions)
    query = _query_file(args)
    if query is not None:
        from .query_schema import combine_queries

        structures = data.setdefault("structures", {})
        structures["query"] = combine_queries(structures.get("query"), query).model_dump(
            mode="json"
        )
    return _constraints(data)


def _query_file(args):
    path = getattr(args, "query_file", None)
    if not path:
        return None
    from .query_schema import StructureQuery

    return StructureQuery.model_validate_json(Path(path).read_text(encoding="utf-8"))


def _optimize_run(args) -> int:
    objectives = _objectives(
        json.loads(Path(args.objectives).read_text()) if args.objectives else None
    )
    constraints = _optimization_constraints(args)
    needs_external = not objectives or any(t.get("type") == "external" for t in objectives)
    if needs_external and not args.score_cmd:
        raise ValueError("--score-cmd is required for an external objective")
    if not needs_external and args.score_cmd:
        raise ValueError("--score-cmd requires an external term in --objectives")
    if args.score_cmd and ("{input}" not in args.score_cmd or "{output}" not in args.score_cmd):
        raise ValueError("--score-cmd must contain both {input} and {output}")
    scorer = _json_option(args.scorer, "--scorer")
    with _open_client(args) as client:
        optimization = client.optimizations.create(
            database=args.database,
            direction=args.direction,
            budget=args.budget,
            batch_size=args.batch_size,
            name=args.name,
            strategy=args.strategy,
            filters="druglike" if args.druglike else None,
            properties=_property_options(args.property),
            objectives=objectives,
            constraints=constraints,
            seed=args.seed,
            scorer=scorer,
            objective_name=args.objective_name,
            hit_threshold=args.hit_threshold,
            units=args.units,
        )
        try:
            result = _drive(
                optimization,
                lambda batch: _score_with_command(
                    args.score_cmd, batch, work_dir=args.work_dir, quiet=args.quiet
                ),
                scorer=scorer,
                progress=not args.quiet,
                named=True,
                resume_hint="re-run the same `dmc optimize run` command to resume",
            )
        except KeyboardInterrupt:
            return 130
    if args.json:
        print(json.dumps(result.optimization.raw if result.optimization else {}, indent=2))
    else:
        top = result.top(10)
        if top:
            _print_observations(OptimizationResult(observations=top), shown=10)
        print(f"Export everything with `dmc optimize results {args.name} -o results.csv`.")
    return 0


def _optimize_ask(args) -> int:
    with _open_client(args) as client:
        optimization = client.optimizations.get(args.name)
        try:
            batch = optimization.ask(timeout=max(0.0, args.wait))
        except DeepMedChemError as error:
            if error.code != "client_timeout":
                raise
            print(
                f"No batch is ready yet (status: {optimization.status}); ask again later.",
                file=sys.stderr,
            )
            return OPTIMIZE_NOT_READY
    if batch is None:
        print(
            f"Optimization {args.name} is {_status_line(optimization.resource)}; there is "
            "nothing left to score.",
            file=sys.stderr,
        )
        return OPTIMIZE_FINISHED
    path = args.output or f"{_filename(batch.id)}.csv"
    batch.to_csv(path)
    if args.json:
        payload = {
            "optimization_id": optimization.id,
            "batch_id": batch.id,
            "round": batch.round,
            "molecules": len(batch),
            "path": str(path),
        }
        print(json.dumps(payload, indent=2))
    else:
        print(f"Wrote batch {batch.id} (round {batch.round}, {len(batch)} molecules) to {path}.")
        print(f"Score it, then run: dmc optimize tell {args.name} SCORES.csv")
    return 0


def _optimize_tell(args) -> int:
    scores = read_scores_csv(args.scores)
    scorer = _json_option(args.scorer, "--scorer")
    with _open_client(args) as client:
        optimization = client.optimizations.get(args.name)
        resource, pending = client.optimizations.next_batch(optimization.id, wait=0)
        batch_id = args.batch or (pending.id if pending is not None else None)
        if batch_id is None:
            raise ValueError(
                f"Optimization {args.name} has no pending batch "
                f"(status: {_status_line(resource)}). Pass --batch BATCH_ID to re-send the "
                "scores of an earlier batch."
            )
        if pending is None or pending.id != batch_id:
            # An earlier batch: normalize against it so a re-send rebuilds the same rows.
            pending = client.optimizations.batch(optimization.id, batch_id)
        rows = normalize_scores(pending, scores)
        receipt = client.optimizations.submit(optimization.id, batch_id, rows, scorer=scorer)
    if args.json:
        print(json.dumps(receipt.raw, indent=2))
        return 0
    counts = ", ".join(
        f"{count} {status}"
        for status, count in sorted(receipt.counts.items())
        if status != "total" and count
    )
    if receipt.duplicate:
        print(f"Batch {batch_id} was already accepted with these scores; nothing changed.")
    else:
        print(f"Submitted {len(rows)} scores for batch {batch_id} ({counts}).")
    if receipt.optimization is not None:
        progress = receipt.optimization.progress
        # The receipt is issued before the engine ingests the batch, so the server's count
        # does not include it yet.
        scored = progress.scored + (0 if receipt.duplicate else len(rows))
        print(f"{scored}/{progress.budget} molecules scored.")
    return 0


def _optimize_status(args) -> int:
    with _open_client(args) as client:
        if getattr(args, "name", None):
            resource = client.optimizations.get(args.name).resource
            if args.json:
                print(json.dumps(resource.raw, indent=2, sort_keys=True))
            else:
                _print_optimization(resource)
            return 0
        resources = client.optimizations.list(status=getattr(args, "status_filter", None))
    if args.json:
        print(json.dumps([resource.raw for resource in resources], indent=2, sort_keys=True))
    else:
        _print_optimization_table(resources)
    return 0


def _optimize_results(args) -> int:
    if args.top is not None and args.top < 1:
        raise ValueError("--top must be a positive integer")
    with _open_client(args) as client:
        result = client.optimizations.get(args.name).results(order=args.order, limit=args.top)
    if args.output:
        written = result.to_csv(args.output)
    if args.json:
        print(json.dumps(result.to_records(), indent=2))
    else:
        shown = min(len(result), args.top or 20)
        _print_observations(result, shown=shown)
        if len(result) > shown:
            print(f"... {len(result) - shown} more; use --top N or -o FILE.")
    if args.output:
        print(f"Saved {written} rows to {args.output}.", file=sys.stderr if args.json else None)
    return 0


def _optimize_cancel_or_resume(args) -> int:
    with _open_client(args) as client:
        optimization = client.optimizations.get(args.name)
        if args.optimize_command == "cancel":
            optimization.cancel()
        else:
            optimization.resume()
    if args.json:
        print(json.dumps(optimization.resource.raw, indent=2, sort_keys=True))
    else:
        print(f"{optimization.name or optimization.id}: {_status_line(optimization.resource)}")
    return 0


def _optimize_control(args) -> int:
    with _open_client(args) as client:
        optimization = client.optimizations.get(args.name)
        if args.optimize_command == "transition":
            optimization.transition(args.strategy, idempotency_key=args.idempotency_key)
        else:
            rows = json.loads(Path(args.input).read_text())
            optimization.add_seeds(
                rows,
                mode=args.mode,
                scorer=_json_option(args.scorer, "--scorer"),
                idempotency_key=args.idempotency_key,
            )
    print(json.dumps(optimization.resource.raw, indent=2, sort_keys=True))
    return 0


_OPTIMIZE_COMMANDS = {
    "run": _optimize_run,
    "ask": _optimize_ask,
    "tell": _optimize_tell,
    "status": _optimize_status,
    "list": _optimize_status,
    "results": _optimize_results,
    "cancel": _optimize_cancel_or_resume,
    "resume": _optimize_cancel_or_resume,
    "seeds": _optimize_control,
    "transition": _optimize_control,
}


def _optimize(args) -> int:
    return _OPTIMIZE_COMMANDS[args.optimize_command](args)


_COMMANDS = {
    "login": _login,
    "status": _status,
    "logout": _logout,
    "databases": _databases,
    "catalog": _databases,
    "usage": _usage,
    "search": _search,
    "substructure": _substructure,
    "sample": _sample,
    "subsets": _subsets,
    "order": _order,
    "optimize": _optimize,
}


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        site = configured_on_prem_url()
        if site is not None:
            if args.command in {"login", "logout"}:
                raise ValueError("This on-prem environment uses keyless access.")
            if args.command == "status":
                if args.profile:
                    raise ValueError("An on-prem environment does not use hosted profiles.")
                status = {"api_url": site, "mode": "on_prem"}
                if args.verify:
                    with Client(on_prem=True, api_url=site) as client:
                        client.catalog()
                    status["verified"] = True
                print(json.dumps(status) if args.json else f"On-prem API: {site}")
                return 0
            if getattr(args, "on_prem", None) is None:
                args.on_prem = site
        return _COMMANDS[args.command](args)
    except (CredentialError, LoginError, ValueError, ImportError, OSError) as error:
        print(str(error), file=sys.stderr)
        return 1
    except ScoreCommandError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    except DeepMedChemError as error:
        suffix = f" [{error.code}]" if error.code else ""
        print(f"error: {error}{suffix}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
