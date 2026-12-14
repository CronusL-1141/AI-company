"""A sample priced at a fetched catalog keeps the stored format older versions read.

Price samples are immutable, sync to the center and are read whole by older versions,
whose models reject a key they do not know. The automatic catalog refresh (task
79ba5f70) first marked fetched rates with a new key on each rate record; after a
downgrade that key made the account page answer 500 and the summary rebuild 503.
Rates are now told fetched by their notes, and nothing new is written.

The previous version reads a sample twice over here: through a JSON Schema exported
from its models (structure and enums, always available), and through its own models,
custom checks included, loaded from git history (outside CI skipped where the checkout
has none; in CI, which checks out the full history, a missing one fails).
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from datetime import timedelta
from importlib.resources import files
from pathlib import Path
from types import ModuleType

import jsonschema
import pytest
from pydantic import ValidationError

from aiteam.services import pricing_litellm as litellm
from aiteam.services.pricing import bundled_catalog, catalog_digest, parse_catalog, rate_verification
from aiteam.storage.account_usage import AccountUsageRepository
from aiteam.storage.connection import close_db
from aiteam.storage.repository import StorageRepository
from aiteam.sync import context as sync_context
from aiteam.sync.intake import Intake
from aiteam.types import SyncChange, SyncIntakeOutcome, SyncSessionBatch

from .._plan_pricing_fixtures import BASE, account, entry, price_snapshot, quota

REPO = Path(__file__).resolve().parents[3]
FIXTURES = REPO / "tests" / "fixtures"
TABLE = (FIXTURES / "litellm" / "model_prices_sample.json").read_bytes()
PREVIOUS = "03246003"
# How the previous version reads a stored sample: every object closed.
PREVIOUS_SCHEMA = jsonschema.Draft202012Validator(
    json.loads((FIXTURES / "pricing" / f"plan_price_snapshot_{PREVIOUS}.schema.json").read_text(encoding="utf-8")),
)
# A catalog the previous version bundled, frozen here so that updating the bundled catalog
# leaves it alone, and its digest as the previous version computes it.
PREVIOUS_BUNDLED = FIXTURES / "pricing" / "openai_pricing_openai-2026-12-09.2.json"
PREVIOUS_BUNDLED_DIGEST = "80100151a8df0b6da6f7c8bbdedd7c4d4905e57c921b5db95daf5d2d6112a0ae"
CENTER, EDGE = "mini-c0de", "air-ed9e"


def _rows(path: Path, query: str, *params) -> list[dict]:
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    try:
        rows = [dict(row) for row in con.execute(query, params)]
        con.commit()
        return rows
    finally:
        con.close()


def test_the_bundled_catalog_reads_back_byte_for_byte():
    """Nothing the model adds on output, and every bundled rate is a manually verified one."""
    raw = json.loads(files("aiteam").joinpath("data", "openai_pricing.json").read_text(encoding="utf-8"))
    catalog = bundled_catalog()
    assert catalog.model_dump(mode="json") == raw
    assert {rate_verification(record) for record in catalog.records} == {"manual"}


def test_a_previously_bundled_catalog_keeps_its_digest():
    """The digest stays the one the previous version computed for the same file."""
    content = PREVIOUS_BUNDLED.read_bytes()
    catalog = parse_catalog(content)
    assert catalog.model_dump(mode="json") == json.loads(content)
    assert catalog_digest(catalog) == PREVIOUS_BUNDLED_DIGEST


def _previous_source() -> str:
    """The previous version's types.py from git history. Outside CI, skip (saying why) where the
    checkout has none; in CI never skip: it checks out the full history, so a missing one fails."""
    try:
        shown = subprocess.run(["git", "show", f"{PREVIOUS}:src/aiteam/types.py"], cwd=REPO,
                               capture_output=True, text=True, timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        missing = type(exc).__name__
    else:
        if shown.returncode == 0:
            return shown.stdout
        missing = shown.stderr.strip()[:200]
    if os.environ.get("CI"):
        pytest.fail(f"CI checks out the full history, yet git cannot show {PREVIOUS}: {missing}")
    pytest.skip(f"not CI, and no git history of {PREVIOUS} here (a synced copy of the tree or a shallow "
                f"clone); the frozen schema still reads the sample: {missing}")


@pytest.fixture(scope="module")
def previous_types():
    """The previous version's own aiteam.types, loaded from git history."""
    source = _previous_source()
    module = ModuleType(f"_previous_types_{PREVIOUS}")
    sys.modules[module.__name__] = module  # where pydantic resolves the models' annotations
    try:
        exec(compile(source, f"{PREVIOUS}:src/aiteam/types.py", "exec"), module.__dict__)
        yield module
    finally:
        del sys.modules[module.__name__]


@pytest.fixture(params=["frozen-schema", "previous-models"])
def previous_reader(request):
    """Whether the previous version reads a stored sample payload (and, with its models, writes it back unchanged)."""
    if request.param == "frozen-schema":
        return PREVIOUS_SCHEMA.is_valid
    snapshot = request.getfixturevalue("previous_types").PricingPlanSnapshot

    def reads(payload: dict) -> bool:
        try:
            read = snapshot.model_validate(payload)
        except ValidationError:
            return False
        assert read.model_dump(mode="json") == payload
        return True

    return reads


def fetched_sample():
    """A sample priced at the catalog the real table slice makes, using a fetched rate."""
    base = bundled_catalog()
    fetched, _ = litellm.build_catalog(litellm.decode_table(TABLE), base=base, current=base,
                                       fetched_at=BASE - timedelta(days=1))
    sample = price_snapshot("fetched-sample", at=BASE + timedelta(minutes=1), price_catalog=fetched,
                            entries=[entry("luna", model="gpt-6-luna")])
    (item,) = sample.pricing.quotes[0].items
    assert rate_verification(item.rate_record) == "fetched"  # the sample does use a fetched rate
    return sample


def test_the_previous_models_run_their_own_checks(previous_types):
    """The previous version's models, not a schema of them: its rates' sources must be OpenAI HTTPS pages."""
    payload = fetched_sample().model_dump(mode="json")
    previous_types.PricingPlanSnapshot.model_validate(payload)
    record = payload["pricing"]["quotes"][0]["items"][0]["rate_record"]
    record["source_url"] = record["source_url"].replace("https://", "http://", 1)
    with pytest.raises(ValidationError, match="source_url"):
        previous_types.PricingPlanSnapshot.model_validate(payload)


@pytest.fixture
async def stores(tmp_path):
    edge = AccountUsageRepository(f"sqlite+aiosqlite:///{tmp_path / 'edge.db'}")
    await edge.init_db()
    center = StorageRepository(db_url=f"sqlite+aiosqlite:///{tmp_path / 'center.db'}")
    await center.init_db()
    _rows(tmp_path / "center.db", f"UPDATE sync_state SET capture = 1, node_id = '{CENTER}'")
    yield edge, Intake(center.db_url, CENTER), tmp_path
    sync_context.set_baseline_owner("")
    await close_db()


async def test_a_sample_priced_at_a_fetched_catalog_is_read_by_the_previous_version_and_its_center(
    stores, previous_reader,
):
    edge, center, folder = stores
    sample = fetched_sample()
    await edge.save_capture(account(), [quota(sample)], pricing_plan_snapshots=[sample])

    (row,) = _rows(folder / "edge.db", "SELECT * FROM account_plan_price_snapshots")
    assert previous_reader(json.loads(row["payload"]))
    # The reader is strict: the key the first version wrote is refused.
    marked = json.loads(row["payload"])
    marked["pricing"]["quotes"][0]["items"][0]["rate_record"]["verification"] = "fetched"
    assert not previous_reader(marked)

    synced = {**row, "origin_node": EDGE}
    ack = await center.apply(SyncSessionBatch(origin_node=EDGE, after=0, upto=1, snapshot=1, changes=[
        SyncChange(seq=1, table_name="account_plan_price_snapshots", pk=row["id"], row=synced),
    ]))
    assert (ack.outcome, ack.applied, ack.refused) == (SyncIntakeOutcome.APPLIED, 1, 0)
    (kept,) = _rows(folder / "center.db", "SELECT payload FROM account_plan_price_snapshots WHERE id = ?", row["id"])
    assert previous_reader(json.loads(kept["payload"]))
    assert json.loads(kept["payload"]) == json.loads(row["payload"])
