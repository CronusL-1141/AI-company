# Usage and API-equivalent prices

[English](usage.md) · [简体中文](usage.zh-CN.md)

How usage is recorded, what the dollar amounts mean, and how to combine several computers.

## Plan Capacity and API-Equivalent Pricing

The window's **Reset calculation start** button explicitly replaces its statistics anchor with the latest saved observation. It preserves usage history and monitor settings, does not trigger a capture, and survives API restarts. The next allowance window starts from its own beginning.

An independent, versioned OpenAI price catalog supports per-request estimates through `aiteam pricing` and `/api/pricing`. It includes verified public rates, exact aliases, cache read/write prices and context/service-tier rules. Supplement a catalog and recompute the same inputs without retaining missing prices as zero. Results include price provenance, a content hash and request coverage; they are **not subscription charges**. See the [pricing guide](../src/aiteam/data/USAGE.pricing.md) and [price sources](../src/aiteam/data/README.pricing.md).

When you open Usage overview or check a plan estimate, the API checks for new Codex and Claude prices in the background. Both use one download from LiteLLM on the first read and after 24 hours, so prices are checked at most once a day. Missing prices, or a check that failed, can prompt a retry after six hours. When the prices have not changed, a check only moves their date and the price list keeps its version. Downloaded prices have not been manually verified. To prevent downloads for both providers, set `AITEAM_PRICING_CATALOG` to a valid local OpenAI price file.

The independent `/usage/accounts` Dashboard page shows the native **percentage used** and **estimated plan capacity in USD**, labeled **Local-sample estimate**. Identified responses use their actual model, input, cache read/write and output usage at the current catalog’s Standard API rates; when native `service_tier` is recorded, logged Fast/priority tiers use the catalog Fast rate (2× Standard). Each request is priced once, at the price list in use when it was made, and its amount then stays: a later price change applies to new requests only. Long-context bands use each request's full input, including cache, never the session total. The dollars and the percentage always cover the same interval, normally the whole allowance window. Accounts whose Codex homes link to one shared set of session logs are told apart by the allowance window each response states. This is an API-equivalent local workload sample, not a subscription charge, cash balance, complete cross-device ledger or official fixed capacity. No request-log import or billing access is required. Existing Token attribution and Claude configuration remain unchanged. See the [account guide](../src/aiteam/data/USAGE.account-usage.md).

Allowance readings start by default after the local Codex account is verified. Users can choose a 30-second to 30-minute interval or explicitly pause them; saved choices survive API restarts. The estimate divides the API-equivalent dollars used since the allowance window began by the percentage points used since then, and multiplies by 100. An amount appears only when the session logs of that interval have been read completely: until then the card says the data is incomplete and how much is left. Requests that match no known account, or more than one, are counted beside the amount instead of being assigned, and models without a price are named. Spark usage remains separate. This is not an AI-session heartbeat and never launches a model turn.

Usage recording is independent of these readings. An API-lifetime recorder incrementally saves available native usage events, including missing-model and unknown-provider observations, with persistent file cursors; sessions in use are read before older history. Pausing the readings or closing the page does not stop recording. Complete lines and cursors are committed together; partial tails and late records can be read later. Existing logs can be backfilled after restart, but deleted, never-recorded history and unobserved quota readings cannot be reconstructed. The recorder stores usage fields, not conversation text or credentials; retaining an event does not automatically attribute it to the current account. See the [account usage guide](../src/aiteam/data/USAGE.account-usage.md).

## Claude Code estimates

Usage overview calculates the API equivalent of each Claude Code request from the model, actual speed, full input length and cache write durations. Requests through gateways use the same [public rates](../src/aiteam/data/README.claude-pricing.md). Usage remains visible when a request ID or pricing detail is missing. The same goes for a newly released model until the public rates include it, when the missing amounts are filled in automatically. A rate change leaves settled amounts for unchanged usage intact.

Run `aiteam usage backfill` to preview how many requests can be priced and how many will still lack an amount. Review the preview before running `aiteam usage backfill --apply`. If a profile has moved, the command searches known Claude configuration folders on this machine for the original filename. A recovered file can supply a missing amount only when all four token counters and the request count match the recorded interval. Existing usage and registered paths stay intact.

## Combine usage from several computers

In **Usage overview** (`/usage/overview`), export the full history measured on each computer. Open the same page on the receiving computer and import the downloaded `.jsonl.gz` file. The **From other computers** list lets you rename the source, link unmatched projects to local projects, or remove an import. After an interruption, import the same file again.

The commands work without a running service after the new version has initialized the database once.

```sh
aiteam usage export --output desk.jsonl.gz
aiteam usage import desk.jsonl.gz --name Desk
aiteam usage imports
aiteam usage imports --remove Desk
```

The file includes computer and project names, host session IDs, model names, 15-minute usage and the original API-equivalent amounts. Keep it private. The export replaces local model paths with neutral labels. It reports how many requests were left out because their session IDs or source computers could not be verified. This can happen after leaving sync. Imported and synchronized usage stays out of the export. A session in a given quarter-hour counts only once. Local measurements and synchronized usage take precedence. Imports do not change plan capacity estimates.

**Before downgrading**, keep the files and remove imported computers. Import them again after upgrading. Older writers cannot distinguish imported rows from local measurements.
