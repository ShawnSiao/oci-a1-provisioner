"""Conservative calendar-month checks for A1 compute and boot storage."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from oci_a1 import SetupError


LIMITS = {"free": (1500, 9000), "payg": (3000, 18000)}
BOOT_LIMIT_GB = 200
REPORTING_DELAY = timedelta(hours=48)
A1_NAME = re.compile(r"(?<![a-z0-9])a1(?![a-z0-9])", re.I)
UTC = timezone.utc


class BillingError(SetupError):
    pass


def utc_now() -> datetime:
    return datetime.now(UTC)


def timestamp(value: str | datetime) -> datetime:
    try:
        dt = value if isinstance(value, datetime) else datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            return dt.astimezone(UTC)
    except (AttributeError, TypeError, ValueError):
        pass
    raise BillingError("用量时间必须包含时区")


def number(value: Any) -> Decimal:
    try:
        if isinstance(value, bool):
            raise InvalidOperation()
        result = Decimal(str(value))
        if result.is_finite() and result >= 0:
            return result
    except (InvalidOperation, ValueError):
        pass
    raise BillingError("用量或容量不是有效的非负数")


@dataclass(frozen=True)
class Usage:
    ocpu: Decimal = Decimal(0)
    gb: Decimal = Decimal(0)

    @classmethod
    def of(cls, ocpu, gb):
        return cls(number(ocpu), number(gb))

    def __add__(self, other):
        return Usage(self.ocpu + other.ocpu, self.gb + other.gb)

    def for_hours(self, elapsed: timedelta):
        seconds = elapsed // timedelta(seconds=1) + bool(elapsed.microseconds)
        hours = Decimal(seconds) / 3600
        return Usage(self.ocpu * hours, self.gb * hours)

    def report(self):
        # Round only for display. The decision uses full precision.
        return {"ocpu_hours": float(round(self.ocpu, 4)), "gb_hours": float(round(self.gb, 4))}

    def within(self, caps):
        return self.ocpu <= caps[0] and self.gb <= caps[1]


@dataclass(frozen=True)
class Allocation:
    shape: Usage
    created: datetime | None


@dataclass(frozen=True)
class Evidence:
    as_of: datetime
    kind: str
    usage: Usage

    @classmethod
    def load(cls, raw: dict, now: datetime):
        if not isinstance(raw, dict):
            raise BillingError("缺少未入账用量依据")
        when = timestamp(raw.get("as_of"))
        if when > now or now - when > REPORTING_DELAY or (when.year, when.month) != (now.year, now.month):
            raise BillingError("用量依据超出本月或已过期")
        kind = raw.get("kind")
        if kind not in {"unmetered_extra", "month_upper_bound"}:
            raise BillingError("用量依据需要指定有效的 kind")
        return cls(when, kind, Usage.of(raw.get("ocpu_hours"), raw.get("gb_hours")))


def month_bounds(now: datetime):
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    end = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
    cutoff = max(start, (now - REPORTING_DELAY).replace(hour=0, minute=0, second=0, microsecond=0))
    return start, end, cutoff


def measured_usage(gateway, start, end):
    if start == end:
        return Usage()
    oci = gateway.oci
    request = oci.usage_api.models.RequestSummarizedUsagesDetails(
        tenant_id=gateway.tenancy_id, time_usage_started=start, time_usage_ended=end,
        granularity="DAILY", query_type="USAGE", group_by=["skuName", "skuPartNumber", "unit"],
    )
    client = oci.usage_api.UsageapiClient(gateway.config, timeout=(10, 20))
    page = None
    used = Usage()
    while True:
        result = gateway._call(client.request_summarized_usages, request, **({"page": page} if page else {}))
        for item in result.data.items:
            name = item.sku_name or ""
            if not name:
                raise BillingError("OCI 用量数据缺少 SKU 名称")
            if not A1_NAME.search(name):
                continue
            unit = (item.unit or "").lower()
            quantity = number(item.computed_quantity)
            if "memory" in name.lower() or "gigabyte" in unit or unit in {"gb-hour", "gb-hours"}:
                used += Usage(Decimal(0), quantity)
            elif "ocpu" in f"{name.lower()} {unit}" or name.lower() in {"standard - a1", "compute - standard - a1"}:
                used += Usage(quantity, Decimal(0))
            else:
                raise BillingError("发现无法分类的 A1 SKU")
        page = result.headers.get("opc-next-page")
        if not page:
            return used


def usage_inventory(gateway, subscriptions, compartments):
    """Use the tenant-wide inventory, including A1 container instances."""
    oci = gateway.oci
    allocations = []
    measured_volumes = {}
    for subscription in subscriptions:
        if subscription.status != "READY":
            continue
        config = {**gateway.config, "region": subscription.region_name}
        compute = oci.core.ComputeClient(config, timeout=(10, 20))
        containers = oci.container_instances.ContainerInstanceClient(config, timeout=(10, 20))
        for compartment in compartments:
            for vm in gateway._pages(compute.list_instances, compartment):
                if vm.lifecycle_state == "TERMINATED" or not A1_NAME.search(vm.shape or ""):
                    continue
                allocations.append(_allocation(vm))
            page = None
            while True:
                result = gateway._call(containers.list_container_instances,
                                       compartment_id=compartment, **({"page": page} if page else {}))
                for instance in result.data.items:
                    if (instance.lifecycle_state not in {"DELETED", "TERMINATED"}
                            and A1_NAME.search(instance.shape or "")):
                        allocations.append(_allocation(instance))
                page = result.headers.get("opc-next-page")
                if not page:
                    break
        if subscription.is_home_region:
            storage = oci.core.BlockstorageClient(config, timeout=(10, 20))
            identity = oci.identity.IdentityClient(config, timeout=(10, 20))
            domains = list(gateway._pages(identity.list_availability_domains, gateway.tenancy_id))
            if not domains:
                raise BillingError("无法核对主区域的启动卷")
            for compartment in compartments:
                for method in (storage.list_boot_volumes, storage.list_volumes):
                    for domain in domains:
                        for volume in gateway._pages(method, compartment_id=compartment,
                                                     availability_domain=domain.name):
                            if volume.lifecycle_state not in {"DELETED", "TERMINATED"}:
                                measured_volumes[volume.id] = number(volume.size_in_gbs)
    return allocations, sum(measured_volumes.values(), Decimal(0))


def _allocation(instance):
    config = instance.shape_config
    if config is None:
        raise BillingError("无法确认已有 A1 的分配规格")
    return Allocation(Usage.of(config.ocpus, config.memory_in_gbs),
                      timestamp(instance.time_created) if instance.time_created else None)


def forecast(now, allocations, storage, extra, evidence, billed, tier, *, add_boot):
    start, end, cutoff = month_bounds(now)
    # Use the largest duration implied by current allocations. Evidence covers
    # deleted resources and earlier larger shapes not represented by inventory.
    elapsed_start = evidence.as_of if evidence.kind == "month_upper_bound" else cutoff
    since_cutoff = sum((a.shape.for_hours(now - min(now, max(elapsed_start, a.created or start)))
                        for a in allocations), Usage())
    to_date = since_cutoff + evidence.usage
    if evidence.kind == "unmetered_extra":
        to_date += billed

    proposed = sum((a.shape for a in allocations), extra)
    month = to_date + proposed.for_hours(end - now)
    steady = proposed.for_hours(timedelta(days=31))
    volume = storage + add_boot
    caps = LIMITS[tier]
    within_limit = month.within(caps) and steady.within(caps) and volume <= BOOT_LIMIT_GB
    return {
        "allowed": within_limit,
        "billing_tier": tier,
        "evidence_kind": evidence.kind,
        "settled_through_utc": cutoff.isoformat() if evidence.kind == "unmetered_extra" else None,
        "month_to_date_upper_bound": to_date.report(),
        "month_end_upper_bound": month.report(),
        "full_31_day_upper_bound": steady.report(),
        "limits": {"ocpu_hours": caps[0], "gb_hours": caps[1], "boot_and_block_gb": BOOT_LIMIT_GB},
        "boot_and_block_gb": float(volume),
    }


def check(gateway, subscriptions, compartments, tier, extra, raw_evidence, *, add_boot):
    now = utc_now()
    evidence = Evidence.load(raw_evidence, now)
    allocations, storage = usage_inventory(gateway, subscriptions, compartments)
    start, _, cutoff = month_bounds(now)
    billed = measured_usage(gateway, start, cutoff) if evidence.kind == "unmetered_extra" else Usage()
    return forecast(now, allocations, storage, extra, evidence, billed, tier, add_boot=add_boot)
