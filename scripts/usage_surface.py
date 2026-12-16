#!/usr/bin/env python3
"""用量呈现面注册表 —— I12（量纲白名单）与 I13（覆盖率同屏红线）共用的真相源。

为什么要有一张手写的注册表，而不是让机检自己去猜"哪些是呈现面"：

* 猜不准。``tokens`` 这个词在 ingest、parser、repository 里到处都是，那些是**计算面**，
  与"给人看的数字"是两回事。把计算面也扫进来，机检就会变成一个天天误报的东西，而
  天天误报的机检等于没有机检。
* 更重要的是，**注册表本身就是那道闸**。四类量纲的白名单只有在"没有未申报的呈现面"
  这个前提下才是封闭的（§4.4：白名单只需确认四个合法值，新增量纲必须显式过审）。
  所以两个检查都强制双向比对：漏申报 = 红，申报了却不存在 = 也红。

规格：docs/token-attribution-v1-design.md §4.4 / §1.1 / §2.5。
本模块只有数据，没有副作用，供 check_usage_dimensions.py 与 check_usage_coverage.py 导入。
"""

from __future__ import annotations

from dataclasses import dataclass, field

# ---------------------------------------------------------------------------
# 量纲白名单 —— 封闭集合，新增必须显式过审（P1）
# ---------------------------------------------------------------------------
# 旧用量呈现只以 token 用量表达，不做任何跨量纲换算（不换算成金额、不换算成人力工时、
# 不换算成"相当于多少次会议"）。合法量纲穷举如下，共四类：
ALLOWED_DIMENSIONS: dict[str, str] = {
    "token": "token 数（四层分列：input / output / cache_creation / cache_read）",
    "count": "次数（派工数、工具调用数、agent 数……）",
    "duration_ms": "时长毫秒",
    "percent": "百分比",
}

# 非用量的数值字段（序号、字节游标、信任分……）不适用四类量纲，必须**逐个具名豁免**
# 并写明理由——豁免是显式的，不存在"看着不像用量所以自动跳过"这条路。
NON_USAGE = ""

# ---------------------------------------------------------------------------
# 第五类量纲的安全网（次要机制，不是白名单本身）
# ---------------------------------------------------------------------------
# 白名单的封闭性由"注册表必须完整"保证；下面这张词表只是额外一道网，用来在
# 一个**尚未登记**的文件里抓住金额/工时这类换算量纲。它是网，不是判据——判据永远
# 是上面那四个值。独立 Pricing 契约仅按具名注册表与 AST 字段边界放行，不扩展旧词表。
#
# 匹配按**标识符切词**而非子串：``isPending`` 里藏着 "spend"、``statusDone`` 里藏着
# "usd"，子串匹配一跑就是几十条假阳性，而天天误报的机检等于没有机检。
FORBIDDEN_UNIT_WORDS: frozenset[str] = frozenset({
    "cost", "price", "usd", "cny", "rmb", "dollar", "yuan", "fee",
    "billing", "spend", "spent", "budget", "quota", "money", "credit",
    "manhour", "workday", "manday", "fte",
})


@dataclass(frozen=True)
class FieldSpec:
    """一个数值字段的量纲与口径申报。

    ``dimension`` 为 :data:`NON_USAGE` 时表示"申报为非用量字段"，此时 ``note`` 必填。
    ``metric`` 只对 token 量纲有意义且必填——token 数脱离口径没有意义（§0.2）。
    """

    dimension: str
    metric: str = ""
    note: str = ""


# Pricing contracts have an independent, closed vocabulary. They do not extend
# the token presentation vocabulary or grant any frontend exemption.
PRICING_DIMENSIONS = frozenset({"token", "count", "money_usd", "usd_per_million", "percent", "duration_ms", "ratio"})
PRICING_NON_NUMERIC = "non_numeric"


@dataclass(frozen=True)
class PricingSurface:
    """An independent pricing schema with every field explicitly registered."""

    model: str
    fields: dict[str, FieldSpec]


PRICING_SURFACES: tuple[PricingSurface, ...] = (
    PricingSurface("PricingRates", {
        "input": FieldSpec("usd_per_million"),
        "cached_input": FieldSpec("usd_per_million"),
        "cache_write": FieldSpec("usd_per_million"),
        "output": FieldSpec("usd_per_million"),
    }),
    PricingSurface("PricingRateRecord", {
        "model": FieldSpec(PRICING_NON_NUMERIC, note="Exact canonical model identity"),
        "tier": FieldSpec(PRICING_NON_NUMERIC, note="API service tier"),
        "min_input_tokens": FieldSpec("token", metric="usage_sum", note="Per-request interval start"),
        "max_input_tokens": FieldSpec("token", metric="usage_sum", note="Per-request interval end"),
        "rates": FieldSpec(PRICING_NON_NUMERIC, note="Registered PricingRates contract"),
        "source_url": FieldSpec(PRICING_NON_NUMERIC, note="Public pricing source"),
        "verified_at": FieldSpec(PRICING_NON_NUMERIC, note="Source verification timestamp"),
        "effective_from": FieldSpec(PRICING_NON_NUMERIC, note="Published start, unknown stays null"),
        "effective_until": FieldSpec(PRICING_NON_NUMERIC, note="Published end, unknown stays null"),
        "notes": FieldSpec(PRICING_NON_NUMERIC, note="Source and applicability limitations; marks fetched rates"),
    }),
    PricingSurface("PricingUnpricedModel", {
        "model": FieldSpec(PRICING_NON_NUMERIC, note="Exact unpriced model identity"),
        "reason": FieldSpec(PRICING_NON_NUMERIC, note="Why no price is available"),
        "source_url": FieldSpec(PRICING_NON_NUMERIC, note="Source for the stated limitation"),
    }),
    PricingSurface("PricingSpeedMode", {
        "service_tier": FieldSpec(PRICING_NON_NUMERIC, note="Subscription speed mode identity"),
        "models": FieldSpec(PRICING_NON_NUMERIC, note="Exact applicable model identities"),
        "included_usage_multiplier": FieldSpec("ratio", note="Relative included usage versus same-model Standard"),
        "purchased_credits_multiplier": FieldSpec("ratio", note="Relative paid credits versus same-model Standard"),
        "source_url": FieldSpec(PRICING_NON_NUMERIC, note="Official subscription rule source"),
        "verified_at": FieldSpec(PRICING_NON_NUMERIC, note="Rule verification timestamp"),
        "effective_from": FieldSpec(PRICING_NON_NUMERIC, note="Published start, unknown stays null"),
        "effective_until": FieldSpec(PRICING_NON_NUMERIC, note="Published end, unknown stays null"),
    }),
    PricingSurface("PricingCatalog", {
        "schema_version": FieldSpec(PRICING_NON_NUMERIC, note="Literal schema version, not a count"),
        "version": FieldSpec(PRICING_NON_NUMERIC, note="Price catalog version"),
        "currency": FieldSpec(PRICING_NON_NUMERIC, note="Currency identity"),
        "verified_at": FieldSpec(PRICING_NON_NUMERIC, note="Catalog verification timestamp"),
        "records": FieldSpec(PRICING_NON_NUMERIC, note="Registered PricingRateRecord contracts"),
        "aliases": FieldSpec(PRICING_NON_NUMERIC, note="Exact source-supported model aliases"),
        "unpriced_models": FieldSpec(PRICING_NON_NUMERIC, note="Registered PricingUnpricedModel contracts"),
        "speed_modes": FieldSpec(PRICING_NON_NUMERIC, note="Registered PricingSpeedMode rules, not observed usage"),
    }),
    PricingSurface("PricingCatalogChoice", {
        "catalog": FieldSpec(PRICING_NON_NUMERIC, note="Registered PricingCatalog in use"),
        "origin": FieldSpec(PRICING_NON_NUMERIC, note="Explicit path, configuration, local refresh or bundled"),
        "local_problem": FieldSpec(PRICING_NON_NUMERIC, note="Why a local catalog file present was not used"),
    }),
    PricingSurface("PricingRefreshDiagnostics", {
        "outcome": FieldSpec(PRICING_NON_NUMERIC, note="How the refresh ended; null while it has not"),
        "error": FieldSpec(PRICING_NON_NUMERIC, note="Why it failed, as a code"),
        "error_model": FieldSpec(PRICING_NON_NUMERIC, note="Model a failed check named, model-name characters only"),
        "error_status": FieldSpec(PRICING_NON_NUMERIC, note="HTTP status label of an http_status failure"),
        "skipped": FieldSpec("count", note="Table models left out, counted by reason"),
    }),
    PricingSurface("PricingRefreshAttempt", {
        "started_at": FieldSpec(PRICING_NON_NUMERIC, note="When the refresh attempt started"),
        "outcome": FieldSpec(PRICING_NON_NUMERIC, note="PricingRefreshDiagnostics field, recorded flat"),
        "error": FieldSpec(PRICING_NON_NUMERIC, note="PricingRefreshDiagnostics field, recorded flat"),
        "error_model": FieldSpec(PRICING_NON_NUMERIC, note="PricingRefreshDiagnostics field, recorded flat"),
        "error_status": FieldSpec(PRICING_NON_NUMERIC, note="PricingRefreshDiagnostics field, recorded flat"),
        "skipped": FieldSpec("count", note="PricingRefreshDiagnostics count, recorded flat"),
    }),
    PricingSurface("PricingAutoUpdate", {
        "enabled": FieldSpec(PRICING_NON_NUMERIC, note="User switch for the automatic catalog refresh"),
        "last_attempt": FieldSpec(PRICING_NON_NUMERIC, note="Registered PricingRefreshAttempt, recorded whole"),
        "last_success_at": FieldSpec(PRICING_NON_NUMERIC, note="Last refresh whose table passed every check"),
    }),
    PricingSurface("PricingAutoUpdateSwitch", {
        "enabled": FieldSpec(PRICING_NON_NUMERIC, note="Strict boolean switch, the only field of the body"),
    }),
    PricingSurface("PricingCatalogInUse", {
        "version": FieldSpec(PRICING_NON_NUMERIC, note="Version of the catalog in use at the read"),
        "catalog_sha256": FieldSpec(PRICING_NON_NUMERIC, note="Content hash of that catalog"),
        "verified_at": FieldSpec(PRICING_NON_NUMERIC, note="Verification or fetch timestamp of the catalog"),
        "origin": FieldSpec(PRICING_NON_NUMERIC, note="Bundled, refreshed locally or configured"),
        "verification": FieldSpec(PRICING_NON_NUMERIC, note="Verified by a person or fetched unreviewed"),
        "local_problem": FieldSpec(PRICING_NON_NUMERIC, note="Why a local catalog file present was not used"),
    }),
    PricingSurface("PricingRequestLine", {
        "request_id": FieldSpec(PRICING_NON_NUMERIC, note="Distinct request identity"),
        "model": FieldSpec(PRICING_NON_NUMERIC, note="Requested model identity"),
        "service_tier": FieldSpec(PRICING_NON_NUMERIC, note="Requested API service tier"),
        "input_tokens": FieldSpec("token", metric="usage_sum"),
        "output_tokens": FieldSpec("token", metric="usage_sum"),
        "cached_input_tokens": FieldSpec("token", metric="usage_sum"),
        "cache_write_input_tokens": FieldSpec("token", metric="usage_sum"),
    }),
    PricingSurface("PricingQuoteRequest", {
        "requests": FieldSpec(PRICING_NON_NUMERIC, note="Individual PricingRequestLine usage records"),
    }),
    PricingSurface("PricingQuoteItem", {
        "request_id": FieldSpec(PRICING_NON_NUMERIC, note="Request being priced"),
        "model": FieldSpec(PRICING_NON_NUMERIC, note="Original model identity"),
        "canonical_model": FieldSpec(PRICING_NON_NUMERIC, note="Resolved exact model, null if unknown"),
        "service_tier": FieldSpec(PRICING_NON_NUMERIC, note="Requested API service tier"),
        "status": FieldSpec(PRICING_NON_NUMERIC, note="Priced or unpriced state"),
        "reason": FieldSpec(PRICING_NON_NUMERIC, note="Missing-price explanation"),
        "amount_usd": FieldSpec("money_usd"),
        "rate_record": FieldSpec(PRICING_NON_NUMERIC, note="Exact PricingRateRecord applied"),
    }),
    PricingSurface("PricingVerificationSignal", {
        "model": FieldSpec(PRICING_NON_NUMERIC, note="Model of requests actually in the estimate"),
        "canonical_model": FieldSpec(PRICING_NON_NUMERIC, note="Exact catalog alias resolution"),
        "status": FieldSpec(PRICING_NON_NUMERIC, note="Applied-rate verification age state"),
        "verified_at": FieldSpec(PRICING_NON_NUMERIC, note="Oldest usable applied-rate verification timestamp"),
        "verification": FieldSpec(PRICING_NON_NUMERIC, note="Fetched when any applied rate was fetched unreviewed"),
        "missing_price": FieldSpec(PRICING_NON_NUMERIC, note="Independent incomplete-price signal"),
    }),
    PricingSurface("PricingQuoteResponse", {
        "basis": FieldSpec(PRICING_NON_NUMERIC, note="API-equivalent pricing basis"),
        "currency": FieldSpec(PRICING_NON_NUMERIC, note="Currency identity"),
        "catalog_version": FieldSpec(PRICING_NON_NUMERIC, note="Catalog version used"),
        "catalog_sha256": FieldSpec(PRICING_NON_NUMERIC, note="Exact catalog content identity"),
        "verified_at": FieldSpec(PRICING_NON_NUMERIC, note="Catalog verification timestamp"),
        "request_count": FieldSpec("count"),
        "priced_request_count": FieldSpec("count"),
        "unpriced_request_count": FieldSpec("count"),
        "complete": FieldSpec(PRICING_NON_NUMERIC, note="Whether every request has a price"),
        "total_usd": FieldSpec("money_usd", note="Null when the quote is incomplete"),
        "priced_subtotal_usd": FieldSpec("money_usd", note="Only requests with a known price"),
        "items": FieldSpec(PRICING_NON_NUMERIC, note="Registered PricingQuoteItem contracts"),
        "missing_models": FieldSpec(PRICING_NON_NUMERIC, note="Model identities still lacking a price"),
    }),
    PricingSurface("PricingAccount", {
        "account_key": FieldSpec(PRICING_NON_NUMERIC, note="One-way account identity digest"),
        "label": FieldSpec(PRICING_NON_NUMERIC, note="Local account display label"),
        "created_at": FieldSpec(PRICING_NON_NUMERIC, note="Account registration timestamp"),
    }),
    PricingSurface("PricingQuotaSnapshot", {
        "snapshot_id": FieldSpec(PRICING_NON_NUMERIC, note="Immutable snapshot identity"),
        "account_key": FieldSpec(PRICING_NON_NUMERIC, note="Account identity digest"),
        "limit_id": FieldSpec(PRICING_NON_NUMERIC, note="Native usage bucket identity"),
        "used_percent": FieldSpec("percent"),
        "window_duration_ms": FieldSpec("duration_ms"),
        "resets_at": FieldSpec(PRICING_NON_NUMERIC, note="Usage window reset timestamp"),
        "observed_at": FieldSpec(PRICING_NON_NUMERIC, note="Snapshot observation timestamp"),
        "source": FieldSpec(PRICING_NON_NUMERIC, note="Snapshot source identity"),
    }),
    PricingSurface("PricingUsageEntry", {
        "launch_id": FieldSpec(PRICING_NON_NUMERIC, note="Exact launch-requested pricing provenance reference"),
        "model_source": FieldSpec(PRICING_NON_NUMERIC, note="Observed model provenance, absent in legacy entries"),
        "service_tier_source": FieldSpec(
            PRICING_NON_NUMERIC, note="Observed tier provenance or explicit standard assumption",
        ),
        "occurred_at": FieldSpec(PRICING_NON_NUMERIC, note="Individual request usage timestamp"),
        "request": FieldSpec(PRICING_NON_NUMERIC, note="Registered PricingRequestLine contract"),
    }),
    PricingSurface("PricingUsageBatch", {
        "batch_id": FieldSpec(PRICING_NON_NUMERIC, note="Immutable request batch identity"),
        "account_key": FieldSpec(PRICING_NON_NUMERIC, note="Account identity digest"),
        "start_snapshot_id": FieldSpec(PRICING_NON_NUMERIC, note="Interval start snapshot identity"),
        "end_snapshot_id": FieldSpec(PRICING_NON_NUMERIC, note="Interval end snapshot identity"),
        "coverage": FieldSpec(PRICING_NON_NUMERIC, note="Local sample or user-confirmed account coverage"),
        "coverage_statement": FieldSpec(PRICING_NON_NUMERIC, note="User confirmation evidence"),
        "coverage_confirmed_at": FieldSpec(PRICING_NON_NUMERIC, note="Explicit coverage confirmation timestamp"),
        "entries": FieldSpec(PRICING_NON_NUMERIC, note="Registered PricingUsageEntry records"),
    }),
    PricingSurface("PricingAccountEstimate", {
        "batch_id": FieldSpec(PRICING_NON_NUMERIC, note="Immutable priced batch identity"),
        "account_key": FieldSpec(PRICING_NON_NUMERIC, note="Account identity digest"),
        "start_snapshot_id": FieldSpec(PRICING_NON_NUMERIC, note="Interval start snapshot identity"),
        "end_snapshot_id": FieldSpec(PRICING_NON_NUMERIC, note="Interval end snapshot identity"),
        "coverage": FieldSpec(PRICING_NON_NUMERIC, note="Coverage confirmation status"),
        "coverage_statement": FieldSpec(PRICING_NON_NUMERIC, note="Coverage confirmation evidence"),
        "coverage_confirmed_at": FieldSpec(PRICING_NON_NUMERIC, note="Coverage confirmation timestamp"),
        "interval_start": FieldSpec(PRICING_NON_NUMERIC, note="Sample interval start"),
        "interval_end": FieldSpec(PRICING_NON_NUMERIC, note="Sample interval end"),
        "delta_used_percent": FieldSpec("percent"),
        "quote": FieldSpec(PRICING_NON_NUMERIC, note="Registered PricingQuoteResponse contract"),
        "estimated_full_week_usd": FieldSpec("money_usd", note="Conditional equivalent, null when ineligible"),
        "status": FieldSpec(PRICING_NON_NUMERIC, note="Conditional estimate eligibility"),
        "reason": FieldSpec(PRICING_NON_NUMERIC, note="Reason an estimate is unavailable"),
    }),
    PricingSurface("PricingMonitorSettings", {
        "enabled": FieldSpec(PRICING_NON_NUMERIC, note="Saved choice; verified new accounts start prediction"),
        "interval_ms": FieldSpec("duration_ms", note="User-selected capture interval in milliseconds"),
    }),
    PricingSurface("PricingMonitorState", {
        "account_key": FieldSpec(PRICING_NON_NUMERIC, note="Monitored account identity digest"),
        "settings": FieldSpec(PRICING_NON_NUMERIC, note="Registered PricingMonitorSettings contract"),
        "revision": FieldSpec("count", note="Configuration revision used to reject stale collectors"),
        "status": FieldSpec(PRICING_NON_NUMERIC, note="Monitor lifecycle status"),
        "runtime_running": FieldSpec(PRICING_NON_NUMERIC, note="Live runner state, independent of enabled settings"),
        "last_started_at": FieldSpec(PRICING_NON_NUMERIC, note="Latest capture start timestamp"),
        "last_finished_at": FieldSpec(PRICING_NON_NUMERIC, note="Latest capture completion timestamp"),
        "next_run_at": FieldSpec(PRICING_NON_NUMERIC, note="Next due timestamp, unknown remains null"),
        "last_error": FieldSpec(PRICING_NON_NUMERIC, note="Curated capture error or pause reason"),
        "last_skipped_at": FieldSpec(PRICING_NON_NUMERIC, note="Latest due round skipped for no local Codex activity"),
    }),
    PricingSurface("PricingPlanAnchorReset", {
        "limit_id": FieldSpec(PRICING_NON_NUMERIC, note="Explicitly selected main quota bucket"),
        "window_duration_ms": FieldSpec("duration_ms"),
    }),
    PricingSurface("PricingPlanAnchor", {
        "account_key": FieldSpec(PRICING_NON_NUMERIC, note="Verified account digest"),
        "limit_id": FieldSpec(PRICING_NON_NUMERIC, note="Selected quota bucket"),
        "window_duration_ms": FieldSpec("duration_ms"),
        "snapshot_id": FieldSpec(PRICING_NON_NUMERIC, note="Server-selected latest saved observation"),
        "observed_at": FieldSpec(PRICING_NON_NUMERIC, note="Saved observation time, not reset action time"),
        "used_percent": FieldSpec("percent"),
        "resets_at": FieldSpec(PRICING_NON_NUMERIC, note="Official allowance cycle boundary"),
        "reset_at": FieldSpec(PRICING_NON_NUMERIC, note="Explicit manual action time"),
        "revision": FieldSpec("count", note="Idempotent persisted anchor revision"),
    }),
    PricingSurface("PricingCatalogPeriod", {
        "in_use_from": FieldSpec(PRICING_NON_NUMERIC, note="Moment this catalog came into use here"),
        "catalog": FieldSpec(PRICING_NON_NUMERIC, note="Registered PricingCatalog contract, kept whole"),
    }),
    PricingSurface("PricingUsageCharge", {
        "response_id": FieldSpec(PRICING_NON_NUMERIC, note="Recorded response being priced"),
        "source_id": FieldSpec(PRICING_NON_NUMERIC, note="Thread it counts under, null if its record names none"),
        "status": FieldSpec(PRICING_NON_NUMERIC, note="Priced for good, provisionally or not at all"),
        "catalog_from": FieldSpec(PRICING_NON_NUMERIC, note="PricingCatalogPeriod priced at, or last tried"),
        "model": FieldSpec(PRICING_NON_NUMERIC, note="Original model identity"),
        "canonical_model": FieldSpec(PRICING_NON_NUMERIC, note="Resolved exact model, null if unknown"),
        "service_tier": FieldSpec(PRICING_NON_NUMERIC, note="Service tier priced at"),
        "tier_basis": FieldSpec(PRICING_NON_NUMERIC, note="Stated by the log, requested at launch or assumed"),
        "amount_usd": FieldSpec("money_usd", note="Null without a price"),
        "rate_verified_at": FieldSpec(PRICING_NON_NUMERIC, note="Verification timestamp of the applied rate"),
        "rate_verification": FieldSpec(PRICING_NON_NUMERIC, note="Verified by a person or fetched unreviewed"),
    }),
    PricingSurface("PricingPlanCatalogUse", {
        "version": FieldSpec(PRICING_NON_NUMERIC, note="Rate catalog version"),
        "catalog_sha256": FieldSpec(PRICING_NON_NUMERIC, note="Rate catalog content hash"),
        "in_use_from": FieldSpec(PRICING_NON_NUMERIC, note="Moment that catalog came into use"),
        "request_count": FieldSpec("count", note="Requests of the estimate priced at it"),
    }),
    PricingSurface("PricingUsageSeriesValue", {
        "amount_usd": FieldSpec("money_usd", note="API equivalent of the priced requests, null without any"),
        "priced_requests": FieldSpec("count"),
        "unpriced_requests": FieldSpec("count", note="Requests contributing no dollars"),
        "assumed_tier_requests": FieldSpec("count", note="Priced ones whose log names no tier"),
    }),
    PricingSurface("PricingUsageSeriesBucket", {
        "start": FieldSpec(PRICING_NON_NUMERIC, note="The usage series' step: a local day or hour"),
        "values": FieldSpec(PRICING_NON_NUMERIC, note="Registered PricingUsageSeriesValue by group key"),
        "unpriced": FieldSpec("count", note="Requests without an amount by host and model"),
    }),
    PricingSurface("PricingUnpricedUsage", {
        "key": FieldSpec(PRICING_NON_NUMERIC, note="The host and model as a bucket names them"),
        "harness": FieldSpec(PRICING_NON_NUMERIC, note="Host the requests ran under"),
        "model": FieldSpec(PRICING_NON_NUMERIC, note="Observed model, null if its log names none"),
        "requests": FieldSpec("count", note="Requests without an amount over the series"),
    }),
    PricingSurface("PricingFirstCatalog", {
        "origin": FieldSpec(PRICING_NON_NUMERIC, note="Machine that noted the catalog"),
        "version": FieldSpec(PRICING_NON_NUMERIC, note="Version of the first catalog noted there"),
        "in_use_from": FieldSpec(PRICING_NON_NUMERIC, note="Local moment it came into use"),
    }),
    PricingSurface("PricingUsageSeries", {
        "basis": FieldSpec(PRICING_NON_NUMERIC, note="API-equivalent pricing basis, not a bill"),
        "currency": FieldSpec(PRICING_NON_NUMERIC, note="Currency identity"),
        "buckets": FieldSpec(PRICING_NON_NUMERIC, note="Registered PricingUsageSeriesBucket per step"),
        "unpriced": FieldSpec(PRICING_NON_NUMERIC, note="Registered PricingUnpricedUsage, the most first"),
        "unpriced_hosts": FieldSpec(PRICING_NON_NUMERIC, note="Hosts with usage here and no amount anywhere"),
        "pending_requests": FieldSpec("count", note="This machine's requests still to be priced"),
        "catalog_version": FieldSpec(PRICING_NON_NUMERIC, note="Catalog new requests are priced at"),
        "first_catalogs": FieldSpec(PRICING_NON_NUMERIC, note="Registered PricingFirstCatalog per machine"),
    }),
    PricingSurface("PricingPlanCapacityEstimate", {
        "account_key": FieldSpec(PRICING_NON_NUMERIC, note="One-way account identity digest"),
        "limit_id": FieldSpec(PRICING_NON_NUMERIC, note="Native usage bucket identity"),
        "window_duration_ms": FieldSpec("duration_ms"),
        "resets_at": FieldSpec(PRICING_NON_NUMERIC, note="Usage window reset timestamp"),
        "observed_at": FieldSpec(PRICING_NON_NUMERIC, note="Latest quota observation timestamp"),
        "used_percent": FieldSpec("percent"),
        "status": FieldSpec(PRICING_NON_NUMERIC, note="Whether an amount can be given"),
        "reason_code": FieldSpec(PRICING_NON_NUMERIC, note="What is missing from the amount, or why there is none"),
        "source": FieldSpec(PRICING_NON_NUMERIC, note="Local native response evidence source"),
        "estimated_total_usd": FieldSpec("money_usd", note="Conditional sample-equivalent full window capacity"),
        "delta_usd": FieldSpec("money_usd", note="Complete priced usage over exactly the percentage interval"),
        "delta_used_percent": FieldSpec("percent"),
        "interval_start": FieldSpec(PRICING_NON_NUMERIC, note="Window start, or the sample the user counts from"),
        "start_snapshot_id": FieldSpec(PRICING_NON_NUMERIC, note="That sample's identity, null for the window start"),
        "end_snapshot_id": FieldSpec(PRICING_NON_NUMERIC, note="Latest observation identity"),
        "pending_file_count": FieldSpec("count", note="Session logs of the interval not read yet"),
        "pending_bytes": FieldSpec("count", note="Unread bytes of those logs: reading progress, not usage"),
        "pending_request_count": FieldSpec("count", note="Requests of the interval read but not priced yet"),
        "priced_request_count": FieldSpec("count"),
        "assumed_tier_request_count": FieldSpec("count"),
        "requested_tier_request_count": FieldSpec("count"),
        "unpriced_models": FieldSpec(PRICING_NON_NUMERIC, note="Models no catalog so far prices, named"),
        "unpriced_request_count": FieldSpec("count", note="Requests contributing no dollars"),
        "unattributed_request_count": FieldSpec("count", note="Usage no one account can claim, not in delta_usd"),
        "pricing_mode": FieldSpec(PRICING_NON_NUMERIC, note="Where the requests' tiers come from"),
        "price_catalogs": FieldSpec(PRICING_NON_NUMERIC, note="Registered PricingPlanCatalogUse records"),
        "price_verification": FieldSpec(PRICING_NON_NUMERIC, note="How the applied rates were verified"),
    }),
)


@dataclass(frozen=True)
class PricingFrontendSurface:
    """Exact frontend path, identifiers and complete shared schema declarations."""

    path: str
    identifiers: dict[str, FieldSpec]
    interfaces: tuple[str, ...] = ()
    local_interfaces: dict[str, dict[str, FieldSpec]] = field(default_factory=dict)


# Account presentation is separate from the historical token dashboard.
PRICING_FRONTEND_SURFACES: tuple[PricingFrontendSurface, ...] = (
    PricingFrontendSurface(
        "dashboard/src/api/accountUsage.ts",
        identifiers={
            "PricingAccount": FieldSpec(PRICING_NON_NUMERIC, note="Shared account schema"),
            "PricingAccountsData": FieldSpec(PRICING_NON_NUMERIC, note="Account list and current identity envelope"),
            "PricingQuotaSnapshot": FieldSpec(PRICING_NON_NUMERIC, note="Shared snapshot schema"),
            "PricingRequestLine": FieldSpec(PRICING_NON_NUMERIC, note="Shared request schema"),
            "PricingUsageEntry": FieldSpec(PRICING_NON_NUMERIC, note="Shared timed request schema"),
            "PricingUsageBatch": FieldSpec(PRICING_NON_NUMERIC, note="Shared immutable batch schema"),
            "PricingRates": FieldSpec(PRICING_NON_NUMERIC, note="Shared per-million rates schema"),
            "PricingRateRecord": FieldSpec(PRICING_NON_NUMERIC, note="Shared rate provenance schema"),
            "PricingQuoteItem": FieldSpec(PRICING_NON_NUMERIC, note="Shared quote item schema"),
            "PricingVerificationSignal": FieldSpec(PRICING_NON_NUMERIC, note="Latest sample verification metadata"),
            "missing_price": FieldSpec(PRICING_NON_NUMERIC, note="Latest sample price gap indication"),
            "PricingQuoteResponse": FieldSpec(PRICING_NON_NUMERIC, note="Shared quote schema"),
            "PricingAccountEstimate": FieldSpec(PRICING_NON_NUMERIC, note="Shared conditional estimate schema"),
            "PricingMonitorSettings": FieldSpec(PRICING_NON_NUMERIC, note="Shared monitor settings schema"),
            "PricingMonitorState": FieldSpec(PRICING_NON_NUMERIC, note="Shared monitor state schema"),
            "CapturedAccount": FieldSpec(PRICING_NON_NUMERIC, note="Capture response: account and new snapshots"),
            "input_tokens": FieldSpec("token", metric="usage_sum"),
            "output_tokens": FieldSpec("token", metric="usage_sum"),
            "cached_input_tokens": FieldSpec("token", metric="usage_sum"),
            "cache_write_input_tokens": FieldSpec("token", metric="usage_sum"),
            "min_input_tokens": FieldSpec("token", metric="usage_sum"),
            "max_input_tokens": FieldSpec("token", metric="usage_sum"),
            "amount_usd": FieldSpec("money_usd"),
            "total_usd": FieldSpec("money_usd"),
            "priced_subtotal_usd": FieldSpec("money_usd"),
            "estimated_full_week_usd": FieldSpec("money_usd"),
            "USD": FieldSpec(PRICING_NON_NUMERIC, note="Literal currency identity"),
        },
        interfaces=(
            "PricingAccount", "PricingQuotaSnapshot", "PricingRequestLine", "PricingUsageEntry",
            "PricingUsageBatch", "PricingRates", "PricingRateRecord", "PricingQuoteItem",
            "PricingQuoteResponse", "PricingAccountEstimate", "PricingVerificationSignal",
            "PricingMonitorSettings", "PricingMonitorState",
        ),
        local_interfaces={"PricingAccountsData": {
            "accounts": FieldSpec(PRICING_NON_NUMERIC, note="Account identity list"),
            "current_account_key": FieldSpec(PRICING_NON_NUMERIC, note="Verified current account identity"),
        }, "AccountUsageDetail": {
            "account": FieldSpec(PRICING_NON_NUMERIC, note="Account response wrapper"),
            "snapshot_count": FieldSpec("count", note="Saved quota observations; history is paged separately"),
            "latest_snapshots": FieldSpec(PRICING_NON_NUMERIC, note="Snapshots of the latest capture"),
            "estimates": FieldSpec(PRICING_NON_NUMERIC, note="Estimate response wrapper"),
        }, "CapturedAccount": {
            "account": FieldSpec(PRICING_NON_NUMERIC, note="Captured account identity"),
            "snapshots": FieldSpec(PRICING_NON_NUMERIC, note="Snapshots saved by this capture"),
        }},
    ),
    PricingFrontendSurface(
        "dashboard/src/lib/account-usage.ts",
        identifiers={
            "QuotaTrend": FieldSpec(PRICING_NON_NUMERIC, note="Local percentage and time trend result"),
            "quotaTrends": FieldSpec(PRICING_NON_NUMERIC, note="Derive percentage and time trends without money"),
            "PricingQuotaSnapshot": FieldSpec(PRICING_NON_NUMERIC, note="Snapshot pair validation"),
            "PricingUsageBatch": FieldSpec(PRICING_NON_NUMERIC, note="Immutable batch construction"),
            "PricingUsageEntry": FieldSpec(PRICING_NON_NUMERIC, note="Timed request validation"),
            "input_tokens": FieldSpec("token", metric="usage_sum"),
            "output_tokens": FieldSpec("token", metric="usage_sum"),
            "cached_input_tokens": FieldSpec("token", metric="usage_sum"),
            "cache_write_input_tokens": FieldSpec("token", metric="usage_sum"),
        },
        local_interfaces={
            "QuotaTrend": {
                "account_key": FieldSpec(PRICING_NON_NUMERIC, note="Trend account identity"),
                "limit_id": FieldSpec(PRICING_NON_NUMERIC, note="Trend quota bucket identity"),
                "resets_at": FieldSpec(PRICING_NON_NUMERIC, note="Trend reset timestamp"),
                "start_snapshot_id": FieldSpec(PRICING_NON_NUMERIC, note="Trend start snapshot identity"),
                "end_snapshot_id": FieldSpec(PRICING_NON_NUMERIC, note="Trend end snapshot identity"),
                "interval_start": FieldSpec(PRICING_NON_NUMERIC, note="Trend sample interval start"),
                "interval_end": FieldSpec(PRICING_NON_NUMERIC, note="Trend sample interval end"),
                "window_duration_ms": FieldSpec("duration_ms"),
                "interval_ms": FieldSpec("duration_ms"),
                "delta_used_percent": FieldSpec("percent"),
                "estimated_exhaustion_at": FieldSpec(PRICING_NON_NUMERIC, note="Conditional exhaustion timestamp"),
                "status": FieldSpec(PRICING_NON_NUMERIC, note="Conditional trend eligibility"),
            },
            "AccountImportDraft": {
                "accountKey": FieldSpec(PRICING_NON_NUMERIC, note="Selected account identity"),
                "startId": FieldSpec(PRICING_NON_NUMERIC, note="Selected start snapshot identity"),
                "endId": FieldSpec(PRICING_NON_NUMERIC, note="Selected end snapshot identity"),
                "raw": FieldSpec(PRICING_NON_NUMERIC, note="Untrusted JSON input text"),
                "statement": FieldSpec(PRICING_NON_NUMERIC, note="User confirmation statement"),
                "confirmationKey": FieldSpec(PRICING_NON_NUMERIC, note="Bound confirmation identity"),
                "confirmedAt": FieldSpec(PRICING_NON_NUMERIC, note="Confirmation timestamp"),
            },
            "AccountImportAction": {
                "type": FieldSpec(PRICING_NON_NUMERIC, note="Reducer action identity"),
                "field": FieldSpec(PRICING_NON_NUMERIC, note="Edited draft field identity"),
                "value": FieldSpec(PRICING_NON_NUMERIC, note="Edited input text"),
                "key": FieldSpec(PRICING_NON_NUMERIC, note="Confirmation identity"),
                "at": FieldSpec(PRICING_NON_NUMERIC, note="Confirmation timestamp"),
            },
        },
    ),
    PricingFrontendSurface(
        "dashboard/src/pages/AccountUsagePage.tsx",
        identifiers={
            "PricingAccount": FieldSpec(PRICING_NON_NUMERIC, note="Account identity used by monitor settings"),
            "PricingPlanCapacityPanel": FieldSpec(PRICING_NON_NUMERIC, note="Independent monetary plan panel"),
            "PricingCatalogStatusLine": FieldSpec(PRICING_NON_NUMERIC, note="Catalog in use and its refresh switch"),
        },
    ),
    PricingFrontendSurface(
        "dashboard/src/api/pricingAutoUpdate.ts",
        identifiers={
            "PricingAutoUpdate": FieldSpec(PRICING_NON_NUMERIC, note="Registered refresh switch and last attempt"),
            "PricingRefreshAttempt": FieldSpec(PRICING_NON_NUMERIC, note="Registered attempt, recorded whole"),
        },
        interfaces=("PricingAutoUpdate", "PricingRefreshAttempt"),
    ),
    PricingFrontendSurface(
        "dashboard/src/components/usage/PricingCatalogStatusLine.tsx",
        identifiers={
            "PricingAutoUpdate": FieldSpec(PRICING_NON_NUMERIC, note="Registered refresh switch and last attempt"),
            "PricingCatalogInUse": FieldSpec(PRICING_NON_NUMERIC, note="Registered catalog the account read used"),
            "PricingCatalogStatusLine": FieldSpec(PRICING_NON_NUMERIC, note="Catalog in use and its refresh switch"),
            "price_catalog": FieldSpec(PRICING_NON_NUMERIC, note="Catalog identity, not an amount"),
        },
    ),
    PricingFrontendSurface(
        "dashboard/src/api/pricingPlanUsage.ts",
        identifiers={
            "PricingVerificationSignal": FieldSpec(PRICING_NON_NUMERIC, note="Applied rate verification metadata"),
            "price_verification": FieldSpec(PRICING_NON_NUMERIC, note="Applied rate verification signals"),
            "price_catalogs": FieldSpec(PRICING_NON_NUMERIC, note="Catalogs the requests were priced at"),
            "PricingPlanCatalogUse": FieldSpec(PRICING_NON_NUMERIC, note="Registered catalog use of an estimate"),
            "PricingPlanCapacityEstimate": FieldSpec(PRICING_NON_NUMERIC, note="Registered independent plan estimate"),
            "PricingPlanAnchorReset": FieldSpec(PRICING_NON_NUMERIC, note="Registered window reset request"),
            "PricingPlanAnchor": FieldSpec(PRICING_NON_NUMERIC, note="Registered saved reset boundary"),
            "estimated_total_usd": FieldSpec("money_usd"),
            "delta_usd": FieldSpec("money_usd"),
            "PricingCatalogInUse": FieldSpec(PRICING_NON_NUMERIC, note="Registered catalog the account read used"),
            "price_catalog": FieldSpec(PRICING_NON_NUMERIC, note="Catalog identity, not an amount"),
        },
        interfaces=(
            "PricingPlanCatalogUse", "PricingPlanCapacityEstimate", "PricingPlanAnchorReset", "PricingPlanAnchor",
            "PricingCatalogInUse",
        ),
        local_interfaces={"AccountPlanPricingDetail": {
            "pricing_plan_estimates": FieldSpec(PRICING_NON_NUMERIC, note="Independent monetary window estimates"),
            "price_catalog": FieldSpec(PRICING_NON_NUMERIC, note="Identity of the catalog in use at the read"),
        }},
    ),
    PricingFrontendSurface(
        "dashboard/src/components/usage/PricingPlanCapacityPanel.tsx",
        identifiers={
            "price_verification": FieldSpec(PRICING_NON_NUMERIC, note="Applied rate verification signals"),
            "price_catalogs": FieldSpec(PRICING_NON_NUMERIC, note="Catalogs the requests were priced at"),
            "priceCatalogUse": FieldSpec(PRICING_NON_NUMERIC, note="Requests a catalog priced, and since when"),
            "missing_price": FieldSpec(PRICING_NON_NUMERIC, note="Independent missing-rate indication"),
            "priceSource": FieldSpec(PRICING_NON_NUMERIC, note="Price detail heading"),
            "priceVerificationScope": FieldSpec(PRICING_NON_NUMERIC, note="Pricing rule and local scope limitation"),
            "priceReviewNeeded": FieldSpec(PRICING_NON_NUMERIC, note="Visible price metadata review indication"),
            "priceMissing": FieldSpec(PRICING_NON_NUMERIC, note="Missing-rate explanation"),
            "priceStale": FieldSpec(PRICING_NON_NUMERIC, note="Thirty-day verification age explanation"),
            "priceUnverified": FieldSpec(PRICING_NON_NUMERIC, note="Unusable verification date explanation"),
            "priceRecentlyVerified": FieldSpec(PRICING_NON_NUMERIC, note="Recent verification age explanation"),
            "priceFetchedAt": FieldSpec(PRICING_NON_NUMERIC, note="Fetched-unreviewed rate time, not a verification"),
            "PricingPlanCapacityPanel": FieldSpec(PRICING_NON_NUMERIC, note="Independent monetary plan panel"),
            "PricingPlanCapacityEstimate": FieldSpec(PRICING_NON_NUMERIC, note="Registered reset eligibility input"),
            "PricingPlanAnchorResetButton": FieldSpec(PRICING_NON_NUMERIC, note="Explicit window reset action"),
            "formatUsd": FieldSpec(PRICING_NON_NUMERIC, note="Decimal formatting, not a pricing calculator"),
            "usd": FieldSpec(PRICING_NON_NUMERIC, note="Module of that formatting"),
            "estimated_total_usd": FieldSpec("money_usd"),
            "planDollarCapacity": FieldSpec(PRICING_NON_NUMERIC, note="Registered monetary capacity label"),
            "planPriceListUnavailable": FieldSpec(PRICING_NON_NUMERIC, note="No amount: no rates could be read"),
            "planNoPrice": FieldSpec(PRICING_NON_NUMERIC, note="No amount: only models without a rate"),
            "money_usd": FieldSpec(PRICING_NON_NUMERIC, note="Explicit display dimension label"),
        },
    ),
    # What usage over time costs (docs/usage-overview-design.md §5): the amounts stay in these
    # files, and the charts beside them draw plain numbers without knowing the dimension.
    PricingFrontendSurface(
        "dashboard/src/lib/usd.ts",
        identifiers={
            "formatUsd": FieldSpec(PRICING_NON_NUMERIC, note="Decimal formatting, not a pricing calculator"),
            "roundUsd": FieldSpec(PRICING_NON_NUMERIC, note="Short form for a heading or an axis"),
            "sumUsd": FieldSpec(PRICING_NON_NUMERIC, note="Exact sum of decimal strings, no rates involved"),
        },
    ),
    PricingFrontendSurface(
        "dashboard/src/api/pricingUsageSeries.ts",
        identifiers={
            "PricingUsageSeries": FieldSpec(PRICING_NON_NUMERIC, note="Registered amounts over time"),
            "PricingUsageSeriesBucket": FieldSpec(PRICING_NON_NUMERIC, note="Registered step of the series"),
            "PricingUsageSeriesValue": FieldSpec(PRICING_NON_NUMERIC, note="Registered amount of a group in a step"),
            "PricingUnpricedUsage": FieldSpec(PRICING_NON_NUMERIC, note="Registered model with requests left out"),
            "PricingFirstCatalog": FieldSpec(PRICING_NON_NUMERIC, note="Registered first catalog of a machine"),
            "amount_usd": FieldSpec("money_usd"),
            "USD": FieldSpec(PRICING_NON_NUMERIC, note="Currency identity"),
        },
        interfaces=(
            "PricingUsageSeries", "PricingUsageSeriesBucket", "PricingUsageSeriesValue", "PricingUnpricedUsage",
            "PricingFirstCatalog",
        ),
    ),
    PricingFrontendSurface(
        "dashboard/src/components/usage-overview/amountMeasure.ts",
        identifiers={
            "PricingUsageSeries": FieldSpec(PRICING_NON_NUMERIC, note="Registered amounts over time"),
            "PricingUsageSeriesBucket": FieldSpec(PRICING_NON_NUMERIC, note="Registered step of the series"),
            "amount_usd": FieldSpec("money_usd"),
            "formatUsd": FieldSpec(PRICING_NON_NUMERIC, note="Decimal formatting, not a pricing calculator"),
            "roundUsd": FieldSpec(PRICING_NON_NUMERIC, note="Short form for a heading or an axis"),
            "sumUsd": FieldSpec(PRICING_NON_NUMERIC, note="Exact sum of decimal strings, no rates involved"),
            "usd": FieldSpec(PRICING_NON_NUMERIC, note="Module of those"),
        },
    ),
    PricingFrontendSurface(
        "dashboard/src/components/usage-overview/AmountNotes.tsx",
        identifiers={
            "PricingUsageSeries": FieldSpec(PRICING_NON_NUMERIC, note="Registered amounts over time"),
            "amount_usd": FieldSpec("money_usd"),
        },
    ),
)

# Existing translation files retain their old guards; only these exact message
# properties can carry the explicitly registered vocabulary of the account and overview pages.
PRICING_I18N_FIELDS: dict[str, dict[str, dict[str, FieldSpec]]] = {
    "dashboard/src/i18n/en.ts": {
        key: {word: FieldSpec(PRICING_NON_NUMERIC, note="Account and overview page wording") for word in words}
        for key, words in {
            "accountUsage.subtitle": ("quota", "costs"),
            "accountUsage.captured": ("quota",),
            "accountUsage.captureNotice": ("quota",),
            "accountUsage.noAccounts": ("quota",),
            "accountUsage.snapshots": ("quota",),
            "accountUsage.snapshotNotice": ("Quota", "quota"),
            "accountUsage.bucket": ("Quota",),
            "accountUsage.importNotice": ("quota", "costs"),
            "accountUsage.startSnapshot": ("quota",),
            "accountUsage.endSnapshot": ("quota",),
            "accountUsage.sampleCost": ("sampleCost", "cost"),
            "accountUsage.delta": ("Quota",),
            "accountUsage.priceSource": ("priceSource", "Price"),
            "accountUsage.priceVerificationScope": ("priceVerificationScope", "price"),
            "accountUsage.priceCatalogUse": ("priceCatalogUse",),
            "accountUsage.priceReviewNeeded": ("priceReviewNeeded", "prices"),
            "accountUsage.priceStale": ("priceStale", "prices", "price"),
            "accountUsage.priceUnverified": ("priceUnverified", "price"),
            "accountUsage.priceMissing": ("priceMissing",),
            "accountUsage.priceRecentlyVerified": ("priceRecentlyVerified",),
            "accountUsage.priceFetchedAt": ("priceFetchedAt", "price"),
            "accountUsage.verifiedAt": ("Prices",),
            "accountUsage.extrapolation": ("quota",),
            "accountUsage.conditionalNotice": ("quota", "costs"),
            "accountUsage.conditionalRequirement": ("quota", "costs"),
            "accountUsage.notBill": ("quota",),
            "accountUsage.monitorNoCosts": ("monitorNoCosts", "quota", "Costs"),
            "accountUsage.monitorIdleGate": ("quota",),
            "accountUsage.trendTitle": ("Quota",),
            "accountUsage.trendNotice": ("quota",),
            "accountUsage.trendResetFirst": ("quota",),
            "accountUsage.planDollarCapacity": ("planDollarCapacity", "USD"),
            "accountUsage.planUnpricedModels": ("price",),
            "accountUsage.planPriceListUnavailable": ("planPriceListUnavailable", "Price"),
            "accountUsage.planNoPrice": ("planNoPrice", "price"),
            "accountUsage.catalogStatusTitle": ("Price",),
            "accountUsage.catalogBuiltIn": ("Price",),
            "accountUsage.catalogFromLiteLLM": ("Price", "price"),
            "accountUsage.catalogConfigured": ("Price",),
            "accountUsage.catalogLocalInvalid": ("price",),
            "accountUsage.catalogLastFailed": ("price",),
            "accountUsage.catalogAutoUpdate": ("prices",),
            "accountUsage.catalogStatusUnavailable": ("price",),
            "accountUsage.catalogErrors": ("price",),
            "externalExec.launchNotice": ("costs",),
            "usageOverview.amountHint": ("price",),
            "usageOverview.hostsWithoutAmounts": ("prices",),
            "usageOverview.leftOutHint": ("price",),
            "usageOverview.firstCatalog": ("price", "prices"),
            "usageOverview.footnote": ("price",),
        }.items()
    },
    "dashboard/src/i18n/zh.ts": {
        "accountUsage.planDollarCapacity": {
            "planDollarCapacity": FieldSpec(PRICING_NON_NUMERIC, note="Independent monetary plan capacity label"),
        },
        "accountUsage.planPriceListUnavailable": {
            "planPriceListUnavailable": FieldSpec(PRICING_NON_NUMERIC, note="No amount: no rates could be read"),
        },
        "accountUsage.planNoPrice": {
            "planNoPrice": FieldSpec(PRICING_NON_NUMERIC, note="No amount: only models without a rate"),
        },
        "accountUsage.sampleCost": {"sampleCost": FieldSpec(PRICING_NON_NUMERIC, note="Sample equivalent label")},
        "accountUsage.priceSource": {"priceSource": FieldSpec(PRICING_NON_NUMERIC, note="Price provenance label")},
        "accountUsage.priceFetchedAt": {
            "priceFetchedAt": FieldSpec(PRICING_NON_NUMERIC, note="Fetched-unreviewed rate time label"),
        },
        "accountUsage.monitorNoCosts": {
            "monitorNoCosts": FieldSpec(PRICING_NON_NUMERIC, note="Monitor scope limitation label"),
        },
    },
}
for _language in ("en", "zh"):
    if _language == "zh":
        for _message in (
            "priceVerificationScope", "priceReviewNeeded", "priceStale", "priceUnverified",
            "priceMissing", "priceRecentlyVerified", "priceCatalogUse",
        ):
            PRICING_I18N_FIELDS[f"dashboard/src/i18n/{_language}.ts"][f"accountUsage.{_message}"] = {
                _message: FieldSpec(PRICING_NON_NUMERIC, note="Applied rate verification message"),
            }
    for _message in ("jsonExample", "jsonHelp"):
        PRICING_I18N_FIELDS[f"dashboard/src/i18n/{_language}.ts"][f"accountUsage.{_message}"] = {
            name: FieldSpec("token", metric="usage_sum")
            for name in ("input_tokens", "output_tokens", "cached_input_tokens", "cache_write_input_tokens")
        }


@dataclass(frozen=True)
class PySurface:
    """API schema 侧的一个呈现面（``aiteam.types`` 里的一个 Pydantic 模型）。

    ``kind``:

    * ``row``：一行一条事实的记录面。覆盖率在这里的正确形态是 **no-data 可与 zero
      区分**（列可为 None）。
    * ``aggregate``：跨行聚合面。数值必与分母、未归因同层返回，否则就是"局部冒充
      全貌"（§2.5 / §4.4 红线）。
    * ``series``：按时间聚合的序列面。一天里"多少次派工测到了多少次"没有意义，
      全不全改由每一步的状态和各宿主的计量起点来说：携带数值的模型必须有
      ``SERIES_STEP_FIELD``，再往外的响应必须有 ``SERIES_ANSWER_FIELD``，四层与 row
      面一样必须可空。
    """

    model: str
    kind: str
    fields: dict[str, FieldSpec]
    # row 面上"0 兼表未采集"的已知缺口：字段 -> 理由（含何时以何种方式收口）。
    # 申报不是豁免——每次机检都会把它打印出来，让缺口保持可见。
    coverage_gap: dict[str, str] = field(default_factory=dict)
    # aggregate 面必须具备的同层覆盖率字段（分子分母 + 未归因分类）。
    coverage_fields: tuple[str, ...] = ()


# Original attribution surfaces plus independent native activity facts.
PY_SURFACES: tuple[PySurface, ...] = (
    PySurface(
        # 唯一的聚合面。它与三个 row 面的根本区别：row 面一行一条事实，聚合面把多行
        # 揉成一个数——而"揉"这个动作正是局部冒充全貌的发生现场。所以这里的守卫比
        # row 面严：必须与分母、未归因分类同层返回（AGGREGATE_REQUIRED_FIELDS），
        # 且**不允许申报 coverage_gap**——归因数字的分母没有例外。
        model="TokenAttribution",
        kind="aggregate",
        fields={
            # 四层恒为 usage_sum，且这不是"暂时如此"：ctx_last 在结构上进不来。
            # workflow_agents.tokens 在 ingest 时就把四字段加成了一个数，四层分解
            # 从未被保存过，而本结构强制四层分列、刻意无合计字段——要把 ctx_last
            # 塞进来只能挑一层硬塞或凭空造四层。所以 ctx_last 侧只报覆盖率
            # （UsageCoverageRow，零 token 字段），metric 字段仍必填以钉死口径。
            "input_tokens": FieldSpec("token", metric="usage_sum"),
            "output_tokens": FieldSpec("token", metric="usage_sum"),
            "cache_creation_tokens": FieldSpec("token", metric="usage_sum"),
            "cache_read_tokens": FieldSpec("token", metric="usage_sum"),
            "dispatches_attributed": FieldSpec("count", note="分子：本 scope 内已测到用量的派工数"),
            "dispatches_total": FieldSpec("count", note="分母：本 scope 内的派工总数（含没数据的行）"),
            # 原因码 -> 派工数的映射。申报为 count 不是将就：这里要记的正是"它的值与
            # 分母同单位"——分子加上这个 dict 的各项之和必须等于分母（契约测试钉住）。
            # 工具调用级的 by_design 因此进不来：52,119 条活动与派工不是同一个单位。
            "unattributed_reasons": FieldSpec("count", note="未归因派工按原因码分类计数，值与分母同单位"),
        },
        coverage_fields=("dispatches_attributed", "dispatches_total", "unattributed_reasons"),
    ),
    PySurface(
        model="Agent",
        kind="row",
        fields={
            "trust_score": FieldSpec(NON_USAGE, note="信任分 0~1，agent 治理域，与用量无关"),
            "codex_host_pid": FieldSpec(NON_USAGE, note="承载 Codex 线程的进程号，用于判定会话在场"),
            "codex_host_started_at": FieldSpec(NON_USAGE, note="进程创建时刻，用于识别进程号复用"),
            "ctx_tokens": FieldSpec("token", metric="ctx_watermark"),
            "ctx_window": FieldSpec("token", metric="ctx_watermark"),
            "ctx_pct": FieldSpec("percent", metric="ctx_watermark"),
            "input_tokens": FieldSpec("token", metric="usage_sum"),
            "output_tokens": FieldSpec("token", metric="usage_sum"),
            "cache_creation_tokens": FieldSpec("token", metric="usage_sum"),
            "cache_read_tokens": FieldSpec("token", metric="usage_sum"),
            # 子集层（types.TOKEN_SUBSET_LAYERS）：已经计在 output_tokens 里，量纲
            # 与口径都与四层相同，但**永不参与求和**。登记它是为了让"多出来的这一列
            # 是什么"有一个书面答案——不登记的话 I12 会红，而红了之后最省事的修法
            # 恰好是把它当第五层加进去。
            "reasoning_output_tokens": FieldSpec("token", metric="usage_sum"),
        },
    ),
    PySurface(
        model="WorkflowRun",
        kind="row",
        fields={
            "planned_agent_count": FieldSpec("count"),
            "dynamic_nodes": FieldSpec("count"),
            "agent_count": FieldSpec("count"),
            "total_tokens": FieldSpec("token", metric="ctx_last"),
            "total_tool_calls": FieldSpec("count"),
            "duration_ms": FieldSpec("duration_ms"),
            "journal_offset": FieldSpec(NON_USAGE, note="journal.jsonl 已消费字节水位，是内部游标不是呈现量纲"),
            "live_tokens": FieldSpec("token", metric="ctx_last"),
        },
        coverage_gap={
            "total_tokens": "非 Optional，0 兼表'未采到'与'真的 0'（ctx_last 侧历史遗产）。"
                            "阶段 0 只正名不改数据；未归因的如实呈现由阶段 2 的覆盖率结构 + 阶段 5 的未归因抽屉承担。",
        },
    ),
    PySurface(
        model="WorkflowAgent",
        kind="row",
        fields={
            "phase_index": FieldSpec(NON_USAGE, note="阶段序号，不是数量"),
            "tokens": FieldSpec("token", metric="ctx_last"),
            "tool_calls": FieldSpec("count"),
            "duration_ms": FieldSpec("duration_ms"),
        },
        coverage_gap={
            "tokens": "非 Optional，0 兼表'未采到'与'真的 0'（实测 3,182 行里 273 行为 0）。"
                      "同上：阶段 0 不改数据，未归因由阶段 2/5 如实呈现。",
        },
    ),
    PySurface(
        model="DashboardAgent",
        kind="row",
        fields={
            "ctx_tokens": FieldSpec("token", metric="ctx_watermark"),
            "ctx_window": FieldSpec("token", metric="ctx_watermark"),
            "ctx_pct": FieldSpec("percent", metric="ctx_watermark"),
        },
    ),
    PySurface(
        model="PlanUsageSnapshot",
        kind="row",
        fields={
            "window_duration_ms": FieldSpec("duration_ms"),
            "used_percent": FieldSpec("percent"),
            "activity_tokens": FieldSpec("token", metric="native_activity", note="Provider counter at one observation"),
            "activity_journal_seq": FieldSpec(NON_USAGE, note="Usage journal position consumed, not a quantity"),
        },
    ),
    PySurface(
        model="CodexUsageTokens",
        kind="row",
        fields={name: FieldSpec("token", metric="native_activity", note="Raw native counter, not additive billing")
                for name in ("input_tokens", "cached_input_tokens", "cache_write_input_tokens",
                             "output_tokens", "reasoning_output_tokens", "total_tokens")},
    ),
    PySurface(
        model="CodexUsagePendingResponse",
        kind="row",
        fields={name: FieldSpec("token", metric="native_activity", note="Matches a count to its response, never summed")
                for name in ("input_tokens", "output_tokens")},
    ),
    PySurface(
        model="CodexUsageObservation",
        kind="row",
        fields={
            "generation": FieldSpec(NON_USAGE, note="File generation identity, not resource consumption"),
            "byte_start": FieldSpec(NON_USAGE, note="Internal file cursor offset, not a usage dimension"),
            "byte_end": FieldSpec(NON_USAGE, note="Internal file cursor offset, not a usage dimension"),
        },
    ),
    # Execution lanes (docs/subagent-execution-lanes-design.md §6.6): one lane per agent,
    # the output layer only; None is "not measured", the reason in usage_unmeasurable.
    PySurface(
        model="Lane",
        kind="row",
        fields={
            "output_tokens": FieldSpec("token", metric="usage_sum"),
            "idle_ms": FieldSpec("duration_ms", note="How long a busy lane has had no tool call"),
            "active_ms": FieldSpec("duration_ms", note="Minutes with a tool call, as milliseconds"),
            "tool_calls": FieldSpec("count"),
            "failed_calls": FieldSpec("count"),
            "resume_count": FieldSpec("count", note="Wakes of the agent after a handback"),
            "buckets": FieldSpec("count", note="Sparse [bucket index, tool calls, failed calls] of the window"),
        },
    ),
    PySurface(
        model="LaneUsage",
        kind="row",
        fields={
            "output_tokens": FieldSpec("token", metric="usage_sum"),
            "input_tokens": FieldSpec("token", metric="usage_sum"),
            "cache_creation_tokens": FieldSpec("token", metric="usage_sum"),
            "cache_read_tokens": FieldSpec("token", metric="usage_sum"),
            "reasoning_output_tokens": FieldSpec("token", metric="usage_sum"),
            "ctx_tokens": FieldSpec("token", metric="ctx_watermark"),
            "ctx_window": FieldSpec("token", metric="ctx_watermark"),
            "ctx_pct": FieldSpec("percent", metric="ctx_watermark"),
        },
    ),
    # A workflow run drawn as one bar on a session's lanes: its tokens stay on the
    # workflow page (ctx_last); only the agent count is carried.
    PySurface(model="LaneWorkflowRun", kind="row", fields={"agent_count": FieldSpec("count")}),
    # A history row sums output over a session's measured subagents: an aggregate, with
    # its denominator and the unattributed reasons on the same level. The Leader's own
    # output is a separate population, shown beside it and never added.
    PySurface(
        model="SessionRunSummary",
        kind="aggregate",
        fields={
            "subagent_output_tokens": FieldSpec("token", metric="usage_sum"),
            "leader_output_tokens": FieldSpec("token", metric="usage_sum"),
            "dispatches_total": FieldSpec("count", note="Subagents of the session (the denominator)"),
            "dispatches_attributed": FieldSpec("count", note="Subagents with measured usage"),
            "unattributed_reasons": FieldSpec("count", note="Unmeasured subagents by reason, same unit as the total"),
            "active_ms": FieldSpec("duration_ms", note="Minutes with a tool call of any lane, as milliseconds"),
            "strip": FieldSpec("count", note="Sparse [bucket index, tool calls] over the session"),
            "strip_buckets": FieldSpec(NON_USAGE, note="How many cells the history strip has, a layout size"),
        },
        coverage_fields=("dispatches_attributed", "dispatches_total", "unattributed_reasons"),
    ),
    PySurface(
        # The time-bucketed usage ledger (docs/usage-overview-design.md §4): one row is
        # one source's facts in one bucket, so it is a row surface, not an aggregate.
        model="UsageBucket",
        kind="row",
        fields={
            "bucket_epoch": FieldSpec(NON_USAGE, note="UTC epoch second the bucket starts at; a time key"),
            "input_tokens": FieldSpec("token", metric="usage_sum"),
            "output_tokens": FieldSpec("token", metric="usage_sum"),
            "cache_creation_tokens": FieldSpec("token", metric="usage_sum"),
            "cache_read_tokens": FieldSpec("token", metric="usage_sum"),
            "requests": FieldSpec("count", note="Billed replies in the bucket, each request id once"),
        },
    ),
    PySurface(
        # Usage over time (docs/usage-overview-design.md §5): the ledger's rows summed per
        # local day or hour and group. How complete a step is travels as its state.
        model="UsageSeriesValue",
        kind="series",
        fields={
            "input_tokens": FieldSpec("token", metric="usage_sum"),
            "output_tokens": FieldSpec("token", metric="usage_sum"),
            "cache_creation_tokens": FieldSpec("token", metric="usage_sum"),
            "cache_read_tokens": FieldSpec("token", metric="usage_sum"),
            "requests": FieldSpec("count", note="Billed replies of the group in the step"),
        },
    ),
    PySurface(model="UsageSeriesMember", kind="row", fields={
        "requests": FieldSpec("count", note="Billed replies over the series of a group folded into the rest"),
    }),
    PySurface(model="UsageSeriesGroup", kind="row", fields={
        "color": FieldSpec(NON_USAGE, note="Place in the palette, 1 to 7"),
    }),
    PySurface(model="UsageSeriesBucket", kind="row", fields={
        "unmeasured": FieldSpec("count", note="Sessions and dispatches open in the step and not metered, by host"),
    }),
    PySurface(model="UsageSeries", kind="row", fields={
        "span": FieldSpec(NON_USAGE, note="How many steps were asked for"),
        "utc_offset_minutes": FieldSpec(NON_USAGE, note="The service's clock, for a reader in another zone"),
    }),
    PySurface(model="ExternalExecReceipt", kind="row", fields={}),
    PySurface(model="ExternalExecFinish", kind="row", fields={
        "exit_code": FieldSpec(NON_USAGE, note="Native process exit status, not consumed resources"),
    }),
    PySurface(model="ExternalExecInvocation", kind="row", fields={
        "exit_code": FieldSpec(NON_USAGE, note="Native process exit status, not consumed resources"),
        "revision": FieldSpec(NON_USAGE, note="Durable replay revision, not an execution count"),
    }),
    PySurface(model="ExternalExecReconciliationCounts", kind="row", fields={
        name: FieldSpec("count", note="Saved source or bounded scan identity count, not account usage")
        for name in ("journal_observations", "journal_threads", "registered_codex_agents",
                     "external_invocations", "discovered_threads", "overlap_threads")
    }),
    PySurface(model="ExternalExecReconciliationJournalStatus", kind="row", fields={
        "cursor_count": FieldSpec("count", note="Saved journal cursors in the declared scope"),
        "incomplete_cursors": FieldSpec("count", note="Cursors with incomplete saved reads"),
    }),
    PySurface(model="ExternalExecReconciliation", kind="row", fields={
        "bucket_counts": FieldSpec("count", note="Bucket membership counts within the bounded evidence scan"),
        "bucket_offset": FieldSpec(NON_USAGE, note="Offset within a bounded evidence bucket"),
        "bucket_limit": FieldSpec(NON_USAGE, note="Maximum returned evidence samples per bucket"),
        "sample_limit": FieldSpec(NON_USAGE, note="Maximum source records inspected by this reconciliation"),
    }),
    PySurface(model="ExternalExecInvocationCompact", kind="row", fields={
        "exit_code": FieldSpec(NON_USAGE, note="Native process exit status, not consumed resources"),
        "revision": FieldSpec(NON_USAGE, note="Durable replay revision, not an execution count"),
        "receipts_count": FieldSpec("count", note="Saved native receipts, not priced requests"),
        "receipts_offset": FieldSpec(NON_USAGE, note="Receipt page offset"),
        "receipts_limit": FieldSpec(NON_USAGE, note="Receipt page size"),
    }),
)

# ---------------------------------------------------------------------------
# 非数值观测列 —— 刻意不进 PySurface.fields
# ---------------------------------------------------------------------------
# I12 的双向比对只覆盖**数值**字段（check_usage_dimensions._numeric_fields 只收
# int/float），所以字符串类的观测列进 fields 会当场被判成"注册表申报了不存在的
# 字段"——实测过，是一条假红。但它们也不能就这么无声地加上去：一个没人申报过的
# 新列，与一个被删掉却忘了清注册表的旧列，在事后看是同一副样子。
#
# 于是给它们一张自己的表：这里只记"这一列是什么、为什么不是量纲"，由
# tests/unit/test_usage_metric_invariants.py 断言它与 types.py 实际字段一一对应。
# 申报是显式的，代价只是一行字——不存在"看着不像用量所以自动跳过"这条路。
NON_NUMERIC_OBSERVATION_COLUMNS: dict[str, str] = {
    "ExternalExecReceipt.usage": (
        "原生聚合计数，累计层级由 counting_level 明示；"
        "exec 采集为线程累计，省略层级为未知，不与rollout相加。"
    ),
    "CodexUsageObservation.usage": "单响应原生计数对象；数值在 CodexUsageTokens 登记，不在此求和。",
    "CodexUsageObservation.total_token_usage": "原生累计计数对象；是已登记结构，不是额外可加总层。",
    "CodexUsageObservation.last_token_usage": "原生末次计数对象；是已登记结构，不与累计计数相加。",
    "Agent.harness": "承载会话的宿主 CLI（HarnessId）。维度标签，不是数值；"
                     "NULL = 未标注，不等于 claude-code。",
    "Agent.harness_version": "承载内核版本字符串。只取 rollout / state 库的同名字段，"
                             "刻意不从 `codex --version` 取（那报的是另一个二进制）。",
    "Agent.dispatch_call_id": "派工调用 id，把子 agent 行接回是哪次派工叫起来的。"
                              "身份键不是数量；刻意无 UNIQUE（来源链可失落亦可重名）。",
    "UsageCoverageRow.harness": "这一行覆盖率属于哪个 harness。分列维度，不是数值；"
                                "两个 harness 的分子分母禁止相加。",
    "UsageCoverageRow.note_key": "说明文字的键（CoverageNote），文字在前端 i18n 按语言渲染。不是数值。",
    "UsageCoverageRow.note_params": "说明文字的参数（如工具调用级那一行的活动记录数）。只进文案，"
                                    "不是覆盖率的分子分母。",
    "Agent.attribution_exclusion": "这一行为什么不计入任何用量统计（AttributionExclusion）。标记不是数值；"
                                   "排除了多少由 UsageCoverageReport.excluded_rows 同屏报出。",
    "Agent.attribution_exclusion_of": "被排除的重复行由哪一行代表（agent id）。身份键，不是数量。",
    "Agent.usage_unmeasurable": "transcript 里没有可计用量的结论（UnattributedReason 取值，如 api_error_only）。"
                                "这一行留在分母里如实算未归因，不是测得 0。",
    "AgentActivity.turn_id": "轮次身份。CC 载荷无此概念故 CC 行恒 NULL；"
                             "Codex 侧据此区分主轮与挂不上主轮的工具调用。",
}

# ---------------------------------------------------------------------------
# 前端呈现面
# ---------------------------------------------------------------------------
# 前端没有类型内省可用，只能按文本扫。规则同样双向：dashboard/src 下任何出现 token
# 标识符的文件都必须在这张表里；表里列了却不存在的文件也是红（改名/删文件后注册表
# 腐烂，会让机检的覆盖面无声缩水）。
FRONTEND_SURFACES: tuple[str, ...] = (
    "dashboard/src/api/externalExecs.ts",
    "dashboard/src/components/usage/ExternalExecPanel.tsx",
    "dashboard/src/api/projects.ts",
    "dashboard/src/api/teamOverview.ts",
    # 阶段 5：/usage 页的取数层与四个呈现组件。四层用量只出现在这几个文件里，
    # 且每一处都与分母同屏（I13 的前端臂逐文件核对）。
    "dashboard/src/api/usage.ts",
    "dashboard/src/api/workflows.ts",
    "dashboard/src/components/shared/ContextWatermarkBar.tsx",
    "dashboard/src/components/usage/AttributionCard.tsx",
    "dashboard/src/components/usage/AttributionDrill.tsx",
    "dashboard/src/components/usage/SingleProbeCard.tsx",
    "dashboard/src/i18n/en.ts",
    "dashboard/src/i18n/zh.ts",
    # AgentLivePage and ProjectDetailPage hand a whole row to ContextWatermarkBar
    # (registered above) and name no token field themselves since task 04f7fab1.
    # Execution lanes: the output layer per lane, its coverage beside it, and the
    # drawer's four layers with the reason an unmeasured lane has none.
    "dashboard/src/api/execution.ts",
    "dashboard/src/components/execution/LaneDetailDrawer.tsx",
    "dashboard/src/components/execution/LaneLedgerTable.tsx",
    "dashboard/src/components/execution/LaneTimeline.tsx",
    "dashboard/src/components/execution/laneFormat.ts",
    # Usage over time: one layer at a time, the four side by side in the tips. Since
    # when each host is metered stands above the charts; each step carries its state.
    "dashboard/src/api/usageSeries.ts",
    "dashboard/src/components/usage-overview/SummaryTiles.tsx",
    "dashboard/src/components/usage-overview/UsageOverview.tsx",
    "dashboard/src/components/usage-overview/measures.ts",
    # The active team card, split out of ProjectDetailPage: the context watermark bar.
    "dashboard/src/components/projects/ActiveTeamCard.tsx",
    "dashboard/src/pages/WorkflowsPage.tsx",
    "dashboard/src/types/index.ts",
)

# 前端允许出现的 token 标识符（含展示用的 i18n 键与字面量）→ 量纲。
# 未登记的标识符即红：新加一个 token 数值到页面上，必须在这里说清它是什么量纲。
FRONTEND_IDENTIFIERS: dict[str, str] = {
    "tokens": "token",
    "Tokens": "token",
    "ctx_tokens": "token",
    "total_tokens": "token",
    "totalTokens": "token",
    "live_tokens": "token",
    "colTokens": "token",
    "fmtTokens": "token",
    # 阶段 5 新增。四层分列是硬要求，所以四个层名各自具名登记 —— 没有一个
    # "总量"标识符可登记，因为呈现面上不存在这样一个字段（§1.2）。
    "input_tokens": "token",
    "output_tokens": "token",
    "cache_creation_tokens": "token",
    "cache_read_tokens": "token",
    # Native exec receipts keep subset counters distinct; no cross-layer sum.
    "cached_input_tokens": "token",
    "cache_write_input_tokens": "token",
    "reasoning_output_tokens": "token",
    "tokens_without_complete_pricing": "count",  # displayed number of gap entries, not a token amount
    "formatTokenCount": "token",
    # Execution lanes: the metric label and the measured flag that go with every
    # output figure, and the history row's two populations, shown side by side.
    "tokens_metric": "token",
    "tokens_measured": "token",
    "leader_output_tokens": "token",
    "subagent_output_tokens": "token",
    # Usage over time: the label of the measure that shows one token layer.
    "measureTokens": "token",
    "tokensMeasure": "token",
    # Native activity capacity is a separate metric, not a request usage sum.
    # 展示文案里的量纲词本身。i18n 文件是呈现面，"token"这个词出现在给人看的
    # 句子里时，它指的就是 token 量纲 —— 登记它，第五类量纲词表才拦得住
    # "折算成金额/工时"那类改写（那种改写恰恰会先出现在文案里）。
    "token": "token",
    "Token": "token",
    # 未归因抽屉"尚未测量"的提示里点名的 CC 回采脚本名：它补的就是四层 token 用量。
    "backfill_token_usage": "token",
}

# ---------------------------------------------------------------------------
# 覆盖率同屏（I13）用的标记词
# ---------------------------------------------------------------------------
# "任何呈现面上的 token 数值，若其所在 scope 的 C_measure < 100%，必须在同屏同级
# 显示未归因部分"（§4.4 红线）。机检认得的"同屏未归因标注"就是下面这几个词——
# 出现其一即视为该呈现面把未归因这件事说出来了。
COVERAGE_MARKERS: tuple[str, ...] = (
    "dispatches_total", "dispatches_attributed", "unattributed", "coverage",
    "未归因", "覆盖率",
)

# aggregate 面必须同层具备的两样东西：分母，以及未归因的分类计数（§2.5 的
# TokenAttribution 结构）。少任何一样，数值就能脱离分母被单独渲染。
AGGREGATE_REQUIRED_FIELDS: tuple[str, ...] = ("dispatches_total", "unattributed_reasons")

# series 面的两样：每一步说自己是测到了、只测到一部分、还是没测到；响应说每个宿主从哪天起有数。
SERIES_STEP_FIELD = "state"
SERIES_ANSWER_FIELD = "coverage"

# 阶段 5 已把口径徽标铺满：WorkflowsPage 的三处 ctx_last、ContextWatermarkBar 的
# ctx_watermark（AgentLive / ProjectDetail 两页共用）、/usage 页各处的
# usage_sum，前端已无裸 token 数值。
#
# 但**剩一个真缺口**，如实登记在这里、每次机检打印一次，不让它变成默认状态：
# WorkflowsPage 展示的 `total_tokens` / `tokens` 是非 Optional 的 0 兼表"未采到"与
# "真的是 0"（后端 row 面的同名缺口在 PY_SURFACES 里另有申报）。徽标解决了"这是
# 什么口径"，解决不了"这个 0 是不是没数据"——那件事今天只在 /usage 的覆盖率矩阵上
# 说得清（workflow 自报那一行的分子分母）。要收口就得让那两列可空，属数据层改动。
FRONTEND_COVERAGE_GAP = (
    "WorkflowsPage 的 ctx_last 数值已带口径徽标，但 0 仍兼表'未采到'与'真的是 0'"
    "（列非 Optional）；该路径的真实分子分母只在 /usage 覆盖率矩阵上可见。"
)
