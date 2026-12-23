"""Monthly/hourly USD estimator reusing `cloud_billing_pricing.py` when importable."""

from __future__ import annotations

import math
from typing import Any

from . import InvalidQueryError
from .cache import FileTTLCache

try:
    import cloud_billing_pricing as _cbp
except ImportError:  # pragma: no cover - exercised only when sibling module is absent
    _cbp = None

CURRENCY_USD = "USD"
DEFAULT_REGION = "us-central1"
DEFAULT_MODE = "standard"
MODE_STANDARD = "standard"
MODE_AUTOPILOT = "autopilot"
SUPPORTED_MODES = (MODE_STANDARD, MODE_AUTOPILOT)

DEFAULT_TIER = "on-demand"
TIER_ON_DEMAND = "on-demand"
TIER_SPOT = "spot"
SUPPORTED_TIERS = (TIER_ON_DEMAND, TIER_SPOT)

DEFAULT_MACHINE_FAMILY = "e2"
DEFAULT_RELEASE_CHANNEL = "regular"
RELEASE_CHANNEL_EXTENDED = "extended"
SUPPORTED_RELEASE_CHANNELS = ("rapid", "regular", "stable", RELEASE_CHANNEL_EXTENDED, "none")

DEFAULT_HOURS_PER_MONTH = 730.0
DEFAULT_PRICING_CACHE_TTL_SECONDS = 86_400.0
CACHE_NAMESPACE_PRICING = "pricing-skus"
CACHE_NAMESPACE_PRICING_REGION = "pricing-region-rates"
AUTOPILOT_MIN_GIB_PER_CPU = 1.0
AUTOPILOT_MAX_GIB_PER_CPU = 6.5
ROUND_HOURLY_DIGITS = 4
ROUND_MONTHLY_DIGITS = 2
ROUND_RATE_DIGITS = 6
ROUND_QTY_DIGITS = 4

# Public GKE Extended release channel surcharge per cluster per hour (in addition
# to the Standard cluster management fee).
EXTENDED_CHANNEL_HOURLY_USD = 0.50
STANDARD_MANAGEMENT_FEE_HOURLY_USD = 0.10
FALLBACK_SOURCE_LABEL = "FALLBACK_PUBLIC_REFERENCE_ESTIMATE"
PRICING_DISCLAIMER = (
    "Public Cloud Billing Catalog list-price estimate in USD "
    "(excludes negotiated discounts and committed-use discounts)."
)

# Transparent fallback us-central1 hourly rates used only if cloud_billing_pricing is unimportable.
FALLBACK_US_CENTRAL1_RATES: dict[tuple[str, str, str], tuple[float, float]] = {
    (MODE_STANDARD, DEFAULT_MACHINE_FAMILY, TIER_ON_DEMAND): (0.021811, 0.002924),
    (MODE_STANDARD, DEFAULT_MACHINE_FAMILY, TIER_SPOT): (0.006543, 0.000877),
    (MODE_AUTOPILOT, DEFAULT_MACHINE_FAMILY, TIER_ON_DEMAND): (0.044500, 0.0049225),
    (MODE_AUTOPILOT, DEFAULT_MACHINE_FAMILY, TIER_SPOT): (0.013350, 0.00147675),
}
FALLBACK_REGION_MULTIPLIERS: dict[str, float] = {
    "us-central1": 1.0,
    "us-east1": 1.0,
    "us-west1": 1.0,
    "us-east4": 1.112,
    "europe-west1": 1.10,
    "europe-west4": 1.10,
    "asia-east1": 1.16,
}


def pad_autopilot_ratio(cpu_cores: float, memory_gib: float) -> dict[str, Any]:
    """Apply GKE Autopilot general-purpose CPU:memory ratio bounds (1:1 to 1:6.5)."""
    if not (math.isfinite(cpu_cores) and math.isfinite(memory_gib)) or cpu_cores < 0 or memory_gib < 0:
        raise InvalidQueryError("cpu_cores and memory_gib must be finite numbers >= 0")
    billed_cpu = float(cpu_cores)
    billed_mem = float(memory_gib)
    if billed_cpu == 0.0 and billed_mem == 0.0:
        return {
            "requested_cpu_cores": 0.0,
            "requested_memory_gib": 0.0,
            "billed_cpu_cores": 0.0,
            "billed_memory_gib": 0.0,
            "cpu_padded_cores": 0.0,
            "memory_padded_gib": 0.0,
            "padded": False,
            "min_gib_per_cpu": AUTOPILOT_MIN_GIB_PER_CPU,
            "max_gib_per_cpu": AUTOPILOT_MAX_GIB_PER_CPU,
            "effective_gib_per_cpu": 0.0,
        }
    if billed_mem < billed_cpu * AUTOPILOT_MIN_GIB_PER_CPU:
        billed_mem = billed_cpu * AUTOPILOT_MIN_GIB_PER_CPU
    elif billed_cpu == 0.0 or billed_mem > billed_cpu * AUTOPILOT_MAX_GIB_PER_CPU:
        billed_cpu = billed_mem / AUTOPILOT_MAX_GIB_PER_CPU
    cpu_pad = max(0.0, billed_cpu - float(cpu_cores))
    mem_pad = max(0.0, billed_mem - float(memory_gib))
    ratio = billed_mem / billed_cpu if billed_cpu > 0 else 0.0
    return {
        "requested_cpu_cores": round(float(cpu_cores), ROUND_QTY_DIGITS),
        "requested_memory_gib": round(float(memory_gib), ROUND_QTY_DIGITS),
        "billed_cpu_cores": round(billed_cpu, ROUND_QTY_DIGITS),
        "billed_memory_gib": round(billed_mem, ROUND_QTY_DIGITS),
        "cpu_padded_cores": round(cpu_pad, ROUND_QTY_DIGITS),
        "memory_padded_gib": round(mem_pad, ROUND_QTY_DIGITS),
        "padded": cpu_pad > 0.0 or mem_pad > 0.0,
        "min_gib_per_cpu": AUTOPILOT_MIN_GIB_PER_CPU,
        "max_gib_per_cpu": AUTOPILOT_MAX_GIB_PER_CPU,
        "effective_gib_per_cpu": round(ratio, ROUND_QTY_DIGITS),
    }


def calculate_extended_channel_surcharge(
    clusters: int,
    *,
    hours_per_month: float = DEFAULT_HOURS_PER_MONTH,
    hourly_rate_usd: float = EXTENDED_CHANNEL_HOURLY_USD,
) -> dict[str, Any]:
    """Compute the GKE Extended release channel surcharge for *clusters*."""
    if clusters < 0:
        raise InvalidQueryError("clusters must be >= 0")
    if not math.isfinite(hours_per_month) or hours_per_month <= 0:
        raise InvalidQueryError("hours_per_month must be > 0")
    if not math.isfinite(hourly_rate_usd) or hourly_rate_usd < 0:
        raise InvalidQueryError("hourly_rate_usd must be >= 0")
    hourly = clusters * hourly_rate_usd
    monthly = hourly * hours_per_month
    return {
        "clusters": clusters,
        "hourly_rate_usd": round(hourly_rate_usd, ROUND_HOURLY_DIGITS),
        "hourly_usd": round(hourly, ROUND_HOURLY_DIGITS),
        "monthly_usd": round(monthly, ROUND_MONTHLY_DIGITS),
    }


def _sku_rate_to_dict(sku: Any) -> dict[str, Any]:
    return {
        "sku_id": sku.sku_id,
        "description": sku.description,
        "hourly_usd": sku.hourly_usd,
        "usage_unit": sku.usage_unit,
        "usage_type": sku.usage_type,
    }


def _sku_rate_from_dict(raw: Any) -> Any | None:
    if not isinstance(raw, dict):
        return None
    assert _cbp is not None
    try:
        return _cbp.SkuRate(
            sku_id=str(raw["sku_id"]),
            description=str(raw["description"]),
            hourly_usd=float(raw["hourly_usd"]),
            usage_unit=str(raw["usage_unit"]),
            usage_type=str(raw["usage_type"]),
        )
    except (KeyError, TypeError, ValueError):
        return None


def _serialize_regional_catalog(catalog: Any) -> dict[str, Any]:
    return {
        "region": catalog.region,
        "pricing_source": catalog.pricing_source,
        "vm_rates": [[list(k), _sku_rate_to_dict(v)] for k, v in sorted(catalog.vm_rates.items())],
        "gke_tier_rates": {k: _sku_rate_to_dict(v) for k, v in sorted(catalog.gke_tier_rates.items())},
        "autopilot_rates": [[list(k), _sku_rate_to_dict(v)] for k, v in sorted(catalog.autopilot_rates.items())],
    }


def _deserialize_regional_catalog(raw: Any, expected_region: str) -> Any | None:
    if not isinstance(raw, dict) or raw.get("region") != expected_region:
        return None
    assert _cbp is not None
    source = raw.get("pricing_source")
    if not isinstance(source, str) or not source:
        return None
    vm_rates: dict[tuple[str, str, str], Any] = {}
    for entry in raw.get("vm_rates") or []:
        if not (isinstance(entry, list) and len(entry) == 2 and isinstance(entry[0], list) and len(entry[0]) == 3):
            return None
        rate = _sku_rate_from_dict(entry[1])
        if rate is None:
            return None
        vm_rates[(str(entry[0][0]), str(entry[0][1]), str(entry[0][2]))] = rate
    gke_tier_rates: dict[str, Any] = {}
    raw_tiers = raw.get("gke_tier_rates")
    if not isinstance(raw_tiers, dict):
        return None
    for k, v in raw_tiers.items():
        rate = _sku_rate_from_dict(v)
        if rate is None:
            return None
        gke_tier_rates[str(k)] = rate
    autopilot_rates: dict[tuple[str, str], Any] = {}
    for entry in raw.get("autopilot_rates") or []:
        if not (isinstance(entry, list) and len(entry) == 2 and isinstance(entry[0], list) and len(entry[0]) == 2):
            return None
        rate = _sku_rate_from_dict(entry[1])
        if rate is None:
            return None
        autopilot_rates[(str(entry[0][0]), str(entry[0][1]))] = rate
    return _cbp.RegionalCatalog(
        region=expected_region,
        pricing_source=source,
        vm_rates=vm_rates,
        gke_tier_rates=gke_tier_rates,
        autopilot_rates=autopilot_rates,
    )


def _shared_skus_cache_key(cache: FileTTLCache) -> str:
    assert _cbp is not None
    return cache.make_key(
        CACHE_NAMESPACE_PRICING,
        {
            "service_ids": [_cbp.COMPUTE_ENGINE_SERVICE_ID, _cbp.KUBERNETES_ENGINE_SERVICE_ID],
            "offline": False,
        },
    )


def _region_rates_cache_key(cache: FileTTLCache, region: str, offline: bool) -> str:
    return cache.make_key(CACHE_NAMESPACE_PRICING_REGION, {"region": region, "offline": offline})


def _resolve_rates_via_cbp(
    *,
    region: str,
    mode: str,
    tier: str,
    machine_family: str,
    skus_json: str,
    offline: bool,
    require_live: bool,
    cache: FileTTLCache,
    session: Any,
) -> tuple[str, float, float, str, str, float]:
    assert _cbp is not None
    catalog = None
    region_key = ""
    shared_skus_key = ""
    if cache.enabled and not skus_json:
        region_key = _region_rates_cache_key(cache, region, offline)
        if not offline:
            shared_skus_key = _shared_skus_cache_key(cache)

    if cache.enabled and not skus_json and session is None:
        hit_reg, cached_reg = cache.get(region_key)
        if hit_reg:
            restored = _deserialize_regional_catalog(cached_reg, region)
            if restored is not None and (
                offline or restored.pricing_source == _cbp.PRICING_SOURCE_CATALOG_LIVE
            ):
                catalog = restored
        if catalog is None and shared_skus_key:
            hit_skus, cached_skus = cache.get(shared_skus_key)
            if hit_skus and isinstance(cached_skus, dict) and isinstance(cached_skus.get("skus"), list):
                try:
                    cached_source = str(cached_skus.get("source") or _cbp.PRICING_SOURCE_CATALOG_LIVE)
                    if cached_source == _cbp.PRICING_SOURCE_CATALOG_LIVE:
                        catalog = _cbp.extract_catalog_rates(
                            cached_skus["skus"],
                            region,
                            cached_source,
                        )
                        cache.set(region_key, _serialize_regional_catalog(catalog))
                except _cbp.PricingError as exc:
                    raise InvalidQueryError(str(exc)) from exc

    if catalog is None:
        try:
            active_session = session
            if (
                active_session is None
                and cache.enabled
                and not skus_json
                and not offline
                and _cbp._broker_relay_configured()
            ):
                import credential_proxy_client

                try:
                    active_session = credential_proxy_client.ApiSession()
                except Exception as exc:
                    if require_live:
                        raise InvalidQueryError(f"Unable to initialize live pricing session: {exc}") from exc
                    active_session = None

            if active_session is not None and cache.enabled and not skus_json:
                try:
                    compute_id, gke_id = _cbp.resolve_catalog_service_ids(active_session)
                    skus = [
                        *_cbp.fetch_service_skus(active_session, compute_id),
                        *_cbp.fetch_service_skus(active_session, gke_id),
                    ]
                    catalog = _cbp.extract_catalog_rates(skus, region, _cbp.PRICING_SOURCE_CATALOG_LIVE)
                except Exception as exc:
                    if require_live or session is not None:
                        raise InvalidQueryError(f"Live Cloud Billing Catalog lookup failed: {exc}") from exc
                    catalog = _cbp.resolve_regional_catalog(
                        region,
                        skus_json=skus_json,
                        require_live=False,
                        offline=True,
                        session=None,
                    )
                else:
                    live_shared_key = shared_skus_key or _shared_skus_cache_key(cache)
                    cache.set(
                        live_shared_key,
                        {
                            "source": _cbp.PRICING_SOURCE_CATALOG_LIVE,
                            "service_ids": [compute_id, gke_id],
                            "skus": skus,
                        },
                    )
                    cache.set(_region_rates_cache_key(cache, region, False), _serialize_regional_catalog(catalog))
            else:
                catalog = _cbp.resolve_regional_catalog(
                    region,
                    skus_json=skus_json,
                    require_live=require_live,
                    offline=offline,
                    session=active_session,
                )
                # Never cache offline/reference SKUs under the `offline=False` key.
                if (
                    cache.enabled
                    and not skus_json
                    and region_key
                    and (offline or catalog.pricing_source == _cbp.PRICING_SOURCE_CATALOG_LIVE)
                ):
                    cache.set(region_key, _serialize_regional_catalog(catalog))
        except _cbp.PricingError as exc:
            raise InvalidQueryError(str(exc)) from exc

    if mode == MODE_AUTOPILOT:
        cpu_key = (tier, _cbp.RESOURCE_AUTOPILOT_CPU)
        ram_key = (tier, _cbp.RESOURCE_AUTOPILOT_RAM)
        if cpu_key not in catalog.autopilot_rates or ram_key not in catalog.autopilot_rates:
            raise InvalidQueryError(f"Missing Autopilot {tier} SKU rates for region {region!r}")
        cpu_sku = catalog.autopilot_rates[cpu_key]
        ram_sku = catalog.autopilot_rates[ram_key]
    else:
        cpu_key = (machine_family, tier, _cbp.RESOURCE_CPU)
        ram_key = (machine_family, tier, _cbp.RESOURCE_RAM)
        if cpu_key not in catalog.vm_rates or ram_key not in catalog.vm_rates:
            raise InvalidQueryError(
                f"Missing Standard {machine_family} {tier} SKU rates for region {region!r}"
            )
        cpu_sku = catalog.vm_rates[cpu_key]
        ram_sku = catalog.vm_rates[ram_key]

    mgmt_sku = catalog.gke_tier_rates.get(_cbp.RESOURCE_GKE_STANDARD_FEE)
    mgmt_rate = mgmt_sku.hourly_usd if mgmt_sku is not None else STANDARD_MANAGEMENT_FEE_HOURLY_USD
    return (
        catalog.pricing_source,
        cpu_sku.hourly_usd,
        ram_sku.hourly_usd,
        cpu_sku.sku_id,
        ram_sku.sku_id,
        mgmt_rate,
    )


def _resolve_rates_fallback(region: str, mode: str, tier: str, machine_family: str) -> tuple[str, float, float, str, str, float]:
    multiplier = FALLBACK_REGION_MULTIPLIERS.get(region)
    if multiplier is None:
        supported = ", ".join(sorted(FALLBACK_REGION_MULTIPLIERS))
        raise InvalidQueryError(f"Unsupported fallback region {region!r}; supported: {supported}")
    family_key = DEFAULT_MACHINE_FAMILY if mode == MODE_AUTOPILOT else machine_family
    pair = FALLBACK_US_CENTRAL1_RATES.get((mode, family_key, tier))
    if pair is None:
        raise InvalidQueryError(
            f"Unsupported fallback combination mode={mode!r} family={machine_family!r} tier={tier!r}"
        )
    return (
        FALLBACK_SOURCE_LABEL,
        pair[0] * multiplier,
        pair[1] * multiplier,
        f"FALLBACK-{mode.upper()}-{family_key.upper()}-{tier.upper()}-CPU",
        f"FALLBACK-{mode.upper()}-{family_key.upper()}-{tier.upper()}-RAM",
        STANDARD_MANAGEMENT_FEE_HOURLY_USD,
    )


def estimate_price(
    *,
    cpu_cores: float,
    memory_gib: float,
    region: str = DEFAULT_REGION,
    mode: str = DEFAULT_MODE,
    tier: str = DEFAULT_TIER,
    machine_family: str = DEFAULT_MACHINE_FAMILY,
    release_channel: str = DEFAULT_RELEASE_CHANNEL,
    clusters: int = 1,
    include_management_fee: bool = False,
    hours_per_month: float = DEFAULT_HOURS_PER_MONTH,
    skus_json: str = "",
    offline: bool = False,
    require_live: bool = False,
    cache_dir: str | None = None,
    cache_ttl: float = DEFAULT_PRICING_CACHE_TTL_SECONDS,
    session: Any = None,
) -> dict[str, Any]:
    """Estimate hourly and monthly USD compute cost for GKE Standard or Autopilot workloads."""
    norm_region = region.strip().lower()
    norm_mode = mode.strip().lower()
    norm_tier = tier.strip().lower()
    norm_family = machine_family.strip().lower()
    norm_channel = release_channel.strip().lower()

    if norm_mode not in SUPPORTED_MODES:
        raise InvalidQueryError(f"Unsupported --mode {mode!r}; expected one of {SUPPORTED_MODES}")
    if norm_tier not in SUPPORTED_TIERS:
        raise InvalidQueryError(f"Unsupported --tier {tier!r}; expected one of {SUPPORTED_TIERS}")
    if norm_channel not in SUPPORTED_RELEASE_CHANNELS:
        raise InvalidQueryError(
            f"Unsupported --release-channel {release_channel!r}; expected one of {SUPPORTED_RELEASE_CHANNELS}"
        )
    if not (math.isfinite(cpu_cores) and math.isfinite(memory_gib)) or cpu_cores < 0 or memory_gib < 0:
        raise InvalidQueryError("--cpu-cores and --memory-gib must be finite numbers >= 0")
    if cpu_cores == 0 and memory_gib == 0 and norm_channel != RELEASE_CHANNEL_EXTENDED and not include_management_fee:
        raise InvalidQueryError("At least one of --cpu-cores or --memory-gib must be > 0")
    if clusters < 0:
        raise InvalidQueryError("--clusters must be >= 0")
    if not math.isfinite(hours_per_month) or hours_per_month <= 0:
        raise InvalidQueryError("--hours-per-month must be > 0")

    cache = FileTTLCache(cache_dir, default_ttl_seconds=cache_ttl)
    if _cbp is not None:
        source, cpu_rate, ram_rate, cpu_sku_id, ram_sku_id, mgmt_rate = _resolve_rates_via_cbp(
            region=norm_region,
            mode=norm_mode,
            tier=norm_tier,
            machine_family=norm_family,
            skus_json=skus_json,
            offline=offline,
            require_live=require_live,
            cache=cache,
            session=session,
        )
    else:
        source, cpu_rate, ram_rate, cpu_sku_id, ram_sku_id, mgmt_rate = _resolve_rates_fallback(
            norm_region, norm_mode, norm_tier, norm_family
        )

    padding: dict[str, Any] | None = None
    if norm_mode == MODE_AUTOPILOT:
        padding = pad_autopilot_ratio(cpu_cores, memory_gib)
        billed_cpu = float(padding["billed_cpu_cores"])
        billed_mem = float(padding["billed_memory_gib"])
    else:
        billed_cpu = float(cpu_cores)
        billed_mem = float(memory_gib)

    compute_hourly = (billed_cpu * cpu_rate) + (billed_mem * ram_rate)
    compute_monthly = compute_hourly * hours_per_month

    mgmt_hourly = (clusters * mgmt_rate) if include_management_fee else 0.0
    mgmt_monthly = mgmt_hourly * hours_per_month

    extended_clusters = clusters if norm_channel == RELEASE_CHANNEL_EXTENDED else 0
    extended = calculate_extended_channel_surcharge(extended_clusters, hours_per_month=hours_per_month)

    total_hourly = compute_hourly + mgmt_hourly + float(extended["hourly_usd"])
    total_monthly = compute_monthly + mgmt_monthly + float(extended["monthly_usd"])

    breakdown: dict[str, Any] = {
        "region": norm_region,
        "mode": norm_mode,
        "tier": norm_tier,
        "machine_family": None if norm_mode == MODE_AUTOPILOT else norm_family,
        "release_channel": norm_channel,
        "hours_per_month": hours_per_month,
        "requested_cpu_cores": round(float(cpu_cores), ROUND_QTY_DIGITS),
        "requested_memory_gib": round(float(memory_gib), ROUND_QTY_DIGITS),
        "billed_cpu_cores": round(billed_cpu, ROUND_QTY_DIGITS),
        "billed_memory_gib": round(billed_mem, ROUND_QTY_DIGITS),
        "cpu_hourly_rate_usd": round(cpu_rate, ROUND_RATE_DIGITS),
        "memory_gib_hourly_rate_usd": round(ram_rate, ROUND_RATE_DIGITS),
        "cpu_sku_id": cpu_sku_id,
        "memory_sku_id": ram_sku_id,
        "compute_hourly_usd": round(compute_hourly, ROUND_HOURLY_DIGITS),
        "compute_monthly_usd": round(compute_monthly, ROUND_MONTHLY_DIGITS),
        "management_fee_hourly_usd": round(mgmt_hourly, ROUND_HOURLY_DIGITS),
        "management_fee_monthly_usd": round(mgmt_monthly, ROUND_MONTHLY_DIGITS),
        "extended_channel_surcharge": extended,
        "disclaimer": _cbp.PRICING_LABEL_DISCLAIMER if _cbp is not None else PRICING_DISCLAIMER,
    }
    if padding is not None:
        if padding.get("padded") and (cpu_cores == 0 or memory_gib == 0):
            padding = {
                **padding,
                "note": (
                    "One resource was 0; Autopilot 1:1 to 1:6.5 ratio padding billed "
                    "the omitted resource. To estimate a CPU-only or memory-only delta, "
                    "price full proposed minus full current requests."
                ),
            }
        breakdown["autopilot_ratio_padding"] = padding

    return {
        "monthly_usd": round(total_monthly, ROUND_MONTHLY_DIGITS),
        "hourly_usd": round(total_hourly, ROUND_HOURLY_DIGITS),
        "currency": CURRENCY_USD,
        "source": source,
        "breakdown": breakdown,
    }
