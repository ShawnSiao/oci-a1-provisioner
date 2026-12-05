"""Cross-platform CLI for planning, monitoring and managing OCI A1 instances."""
from __future__ import annotations

import argparse
import base64
import binascii
import csv
import hashlib
import json
import os
import re
import tempfile
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import oci

import a1_billing as billing
import a1_network as network
from a1_core import Engine, Event, ProviderError, StateError, StateStore, _error_detail, _fatal, _out_of_capacity, _retry_event, new_state, spec_digest
from oci_a1 import (BEIJING_TZ, CAPACITY_TARGET, SHAPE, EmailNotifier,
                    OCIGateway, ProcessLock, SetupError, _configure_console, _public_key_parts, _read_config,
                    _read_resize_progress, _resize_target, _verify_resize, _wait_seconds,
                    _write_resize_progress, ensure_private_dir, verify_ssh_pair)


DEFAULT_SIZES = (CAPACITY_TARGET, (4, 24))
TASK_ID = re.compile(r"^[a-f0-9]{32}$")
SAMPLE_FIELDS = ("checked_at", "checked_at_utc", "profile", "region", "availability_domain",
                 "ocpus", "memory_gb", "status", "available_count", "error")


class NeedsInput(SetupError):
    def __init__(self, message, *fields):
        super().__init__(message)
        self.fields = list(fields)


def atomic_text(path: Path, content: str):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
            file.close()
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def save(path, data):
    atomic_text(path, json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n")


def size_arg(value):
    match = re.fullmatch(r"([1-9]\d{0,3})c([1-9]\d{0,3})g", str(value).lower())
    if not match:
        raise argparse.ArgumentTypeError("请使用 2c12g 格式指定规格")
    return tuple(map(int, match.groups()))


def compact_size(size):
    return f"{size[0]}c{size[1]}g"


def build_parser():
    p = argparse.ArgumentParser(prog="oci-a1", description="查询、创建和缩配 OCI Ampere A1")
    sub = p.add_subparsers(dest="command", required=True)
    for name in ("inspect", "capacity", "summary", "prepare", "resize", "run", "status"):
        q = sub.add_parser(name)
        q.add_argument("--data-dir", type=Path)
        q.add_argument("--config", type=Path)
        q.add_argument("--json", action="store_true")
        if name in {"inspect", "capacity", "summary", "prepare", "resize"}:
            q.add_argument("--region")
        if name in {"inspect", "capacity", "prepare", "resize"}:
            q.add_argument("--profile")
        if name in {"inspect", "prepare"}:
            q.add_argument("--compartment-id")
        if name == "capacity":
            q.add_argument("--size", action="append", type=size_arg)
        if name == "summary":
            q.add_argument("--since", help="ISO 日期或带时区的时间")
        if name in {"capacity", "run"}:
            q.add_argument("--watch", action="store_true")
        if name in {"status", "run"}:
            q.add_argument("--task-id", required=True)
        if name in {"prepare", "resize"}:
            q.add_argument("--size", type=size_arg)
        if name in {"inspect", "prepare"}:
            q.add_argument("--billing-tier", choices=billing.LIMITS)
        if name in {"prepare", "run"}:
            option = q.add_mutually_exclusive_group()
            option.add_argument("--billing-evidence", type=Path)
            option.add_argument("--confirm-no-extra-lag-usage", action="store_true")
        if name == "prepare":
            q.add_argument("--availability-domain")
            q.add_argument("--subnet-id")
            q.add_argument("--ssh-public-key", type=Path, dest="ssh_public_key_file")
            q.add_argument("--ssh-private-key", type=Path, dest="ssh_private_key_file")
            q.add_argument("--ssh-source", dest="ssh_source_cidr")
        if name == "resize":
            q.add_argument("--instance-id", required=True)
    return p


class Output:
    def __init__(self, structured):
        self.structured = structured

    def emit(self, status, *, task_id=None, checks=None, missing=(), result=None, paths=None):
        row = {"status": status, "task_id": task_id, "checks": checks or {},
               "missing_fields": list(missing), "result": result or {}, "paths": paths or {}}
        if self.structured:
            print(json.dumps(row, default=str), flush=True)
        else:
            print(status + (f"  {task_id}" if task_id else ""), flush=True)
            for key, value in (("结果", result), ("核对", checks), ("缺项", missing), ("文件", paths)):
                if value:
                    print(f"  {key}  {json.dumps(value, ensure_ascii=False, default=str)}", flush=True)

    def progress(self, directory, status, **fields):
        now = datetime.now(timezone.utc)
        log = directory / "attempts.jsonl"
        paths = {**(fields.get("paths") or {}), "attempts": str(log)}
        record = {"status": status, "task_id": fields.get("task_id"), "checks": fields.get("checks"),
                  "result": fields.get("result"), "paths": paths,
                  "checked_at": now.astimezone(BEIJING_TZ).isoformat(timespec="seconds"),
                  "checked_at_utc": now.isoformat(timespec="seconds")}
        with log.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
        save(directory / "progress.json", record)
        fields["paths"] = paths
        self.emit(status, **fields)


def configuration(args):
    path = args.config
    result = _read_config(path) if path else {}
    for key, value in vars(args).items():
        if key in {"region", "profile", "billing_tier", "availability_domain", "compartment_id",
                   "subnet_id", "ssh_source_cidr", "ssh_public_key_file", "ssh_private_key_file"} and value is not None:
            result["oci_profile" if key == "profile" else key] = str(value)
    return result


@dataclass
class Session:
    gateway: OCIGateway
    home: str
    subscriptions: list

    @classmethod
    def open(cls, cfg):
        profile = cfg.get("oci_profile") or "DEFAULT"
        try:
            profile_values = oci.config.from_file(profile_name=profile)
            oci.config.validate_config(profile_values)
        except Exception as exc:
            raise NeedsInput("需要在本机配置有效的 OCI API profile", "oci_profile") from exc
        base_region = profile_values.get("region") or cfg.get("region")
        if not base_region:
            raise NeedsInput("OCI profile 缺少可用于发现租户的区域", "region")
        identity = OCIGateway(profile, base_region)
        subs = list(identity._pages(identity.identity.list_region_subscriptions, identity.tenancy_id))
        homes = [r.region_name for r in subs if r.is_home_region and r.status == "READY"]
        if len(homes) != 1:
            raise NeedsInput("无法从 OCI 确认唯一的主区域", "home_region")
        selected = str(cfg.get("region") or homes[0]).lower()
        if not any(r.region_name == selected and r.status == "READY" for r in subs):
            raise NeedsInput("目标区域尚未订阅或未就绪", "region")
        gateway = identity if selected == identity.region else OCIGateway(profile, selected)
        if gateway.tenancy_id != identity.tenancy_id:
            raise SetupError("OCI 账号发生变化")
        return cls(gateway, homes[0], subs)

    def compartment(self, requested):
        return requested or self.gateway.tenancy_id


def inspect(session, cfg, out):
    g = session.gateway
    instances = []
    subnets = []
    missing = []
    try:
        for vm in g._all_instances():
            if vm.shape == SHAPE and vm.lifecycle_state != "TERMINATED":
                config = vm.shape_config
                instances.append({"id": vm.id, "name": vm.display_name, "state": vm.lifecycle_state,
                                  "ocpus": config.ocpus if config else None,
                                  "memory_gb": config.memory_in_gbs if config else None})
    except (ProviderError, g.oci.exceptions.RequestException):
        missing.append("instance_inventory")
    try:
        for subnet, source in network.public_subnets(g, session.compartment(cfg.get("compartment_id"))):
            subnets.append({"id": subnet.id, "name": subnet.display_name, "ssh_source_cidr": source,
                            "availability_domain": subnet.availability_domain})
    except (ProviderError, g.oci.exceptions.RequestException):
        missing.append("subnet_inventory")
    now = billing.utc_now()
    start, end, cutoff = billing.month_bounds(now)
    try:
        measured = billing.measured_usage(g, start, cutoff)
        settled = measured.report()
    except (SetupError, ProviderError, g.oci.exceptions.RequestException):
        settled = None
        missing.append("settled_usage")
    if not cfg.get("billing_tier"):
        missing.append("billing_tier_for_payg")
    if not cfg.get("ssh_public_key_file"):
        missing.append("ssh_public_key_file_for_create")
    if not subnets and not cfg.get("ssh_source_cidr"):
        missing.append("ssh_source_cidr_for_new_network")
    out.emit("inspected", missing=missing, result={
        "profile": g.profile, "tenancy_id": g.tenancy_id, "region": g.region, "home_region": session.home,
        "subscribed_regions": [r.region_name for r in session.subscriptions if r.status == "READY"],
        "instances": instances, "public_subnets": subnets, "billing_tier": cfg.get("billing_tier") or "free",
        "billing_month_ends_utc": end.isoformat(), "settled_through_utc": cutoff.isoformat(),
        "settled_usage": settled,
    })
    return 0


def sample(gateway, domain, size):
    now = datetime.now(timezone.utc)
    error = ""
    wait = Event("capacity_poll", 180)
    try:
        value = gateway.capacity_snapshot({"ad_name": domain}, size=size)
    except (SetupError, ProviderError, gateway.oci.exceptions.RequestException) as exc:
        value = {"status": "QUERY_FAILED", "available_count": None}
        if isinstance(exc, SetupError) or isinstance(exc, ProviderError) and _fatal(exc):
            wait = Event("capacity_query_blocked")
        else:
            wait = _retry_event("capacity_query_retry", exc)
        error = str(_error_detail(exc).get("code") or type(exc).__name__)
    row = dict(zip(SAMPLE_FIELDS, (
        now.astimezone(BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S"), now.isoformat(timespec="seconds"),
        gateway.profile, gateway.region, domain.rsplit(":", 1)[-1], *size, value["status"],
        value["available_count"] if value["available_count"] is not None else "", error,
    )))
    return row, wait


def available(record):
    return record["status"] == "AVAILABLE" and str(record["available_count"]) != "0"


def inventory_summary(root, region=None, since=None):
    csv_path = root / "capacity-samples.csv"
    if region and not re.fullmatch(r"[a-z][a-z0-9-]+-\d+", region):
        raise NeedsInput("请指定完整的 OCI 区域 ID", "region")
    md_path = root / (f"capacity-summary-{region}.md" if region else "capacity-summary.md")
    cutoff = None
    if since:
        raw = datetime.fromisoformat(since)
        cutoff = raw if raw.tzinfo else raw.replace(tzinfo=BEIJING_TZ)
    entries = []
    if csv_path.exists():
        with csv_path.open(encoding="utf-8", newline="") as stream:
            for row in csv.DictReader(stream):
                if region and row["region"] != region:
                    continue
                if cutoff and datetime.fromisoformat(row["checked_at_utc"]) < cutoff:
                    continue
                entries.append(row)
    seen = [row for row in entries if available(row)]
    failures = [row for row in entries if row["status"] == "QUERY_FAILED"]
    lines = ["# A1 库存摘要", "", f"范围为 {region or '所有本地记录'}。时间为北京时间。",
             f"共 {len(entries)} 条记录，{len(seen)} 条见货，{len(failures)} 条查询失败。", "",
             "| 时间 | profile | 区域 | 可用域 | 规格 | 状态 | 可用数量 |", "| --- | --- | --- | --- | --- | --- | --- |"]
    for row in sorted(seen + failures, key=lambda x: x["checked_at_utc"]):
        fields = (row["checked_at"], row["profile"], row["region"], row["availability_domain"],
                  f'{row["ocpus"]}C{row["memory_gb"]}G', "有货" if available(row) else "查询失败",
                  row["available_count"])
        lines.append("| " + " | ".join(str(s).replace("|", r"\|").replace("\n", " ") for s in fields) + " |")
    atomic_text(md_path, "\n".join(lines) + "\n")
    return {"samples": len(entries), "available": len(seen), "failed": len(failures)}, {
        "samples": str(csv_path), "summary": str(md_path),
    }


def capacity(root, session, args, out):
    gateway = session.gateway
    domains = gateway.availability_domains()
    time_to_wait = Event("capacity_poll", 180)
    while True:
        records = []
        for domain in domains:
            for size in args.size or DEFAULT_SIZES:
                row, time_to_wait = sample(gateway, domain, size)
                records.append(row)
                if time_to_wait.rate_limited or time_to_wait.kind == "capacity_query_blocked":
                    break
            if time_to_wait.rate_limited or time_to_wait.kind == "capacity_query_blocked":
                break
        with ProcessLock(root / "capacity.lock"):
            with (root / "capacity-samples.csv").open("a", encoding="utf-8", newline="") as stream:
                writer = csv.DictWriter(stream, SAMPLE_FIELDS)
                if stream.tell() == 0:
                    writer.writeheader()
                writer.writerows(records)
            result, paths = inventory_summary(root, gateway.region)
        out.emit("sampled", result={"records": records, **result}, paths=paths)
        if not args.watch or time_to_wait.kind == "capacity_query_blocked":
            return int(any(row["status"] == "QUERY_FAILED" for row in records))
        time.sleep(_wait_seconds(time_to_wait, region=gateway.region))


def _fits(shape, size):
    cpu, memory = size
    c, m = shape.ocpu_options, shape.memory_options
    if c is None or m is None:
        return False
    if any(value is None for value in (c.min, c.max, m.min_in_g_bs, m.max_in_g_bs)):
        return False
    lower = (m.min_per_ocpu_in_gbs or 0) * cpu
    upper = m.max_per_ocpu_in_gbs * cpu if m.max_per_ocpu_in_gbs is not None else m.max_in_g_bs
    return c.min <= cpu <= c.max and m.min_in_g_bs <= memory <= m.max_in_g_bs and lower <= memory <= upper


def compatible(gateway, domain, image_id, size, compartment):
    return any(shape.shape == SHAPE and _fits(shape, size)
               for shape in gateway._pages(gateway.compute.list_shapes, compartment,
                                          availability_domain=domain, image_id=image_id))


def public_plan(plan):
    spec = plan["spec"]
    display = {key: spec[key] for key in ("region", "oci_profile", "tenancy_id", "compartment_id", "ocpus", "memory_gb",
                                         "boot_gb", "image_id", "subnet_id", "ssh_source_cidr", "domain_candidates")
               if key in spec}
    if plan["operation"] == "resize":
        display.update({key: plan[key] for key in ("instance_id", "display_name", "original_size", "target_size")})
        display["may_restart"] = True
    else:
        display.update(billing_tier=plan["billing_tier"], create_network=not spec["subnet_id"],
                       os="Ubuntu 24.04 ARM64", temporary_public_ipv4=True,
                       email_notification=bool(plan.get("notification")))
        if not spec["subnet_id"]:
            display.update(vcn_cidr=network.VCN_CIDR, subnet_cidr=network.SUBNET_CIDR,
                           internet_gateway=True)
    return {"operation": plan["operation"], **display}


def create_plan(session, cfg, requested_size):
    g = session.gateway
    if g.region != session.home:
        raise NeedsInput("免费建机需要选择租户主区域", "region")
    requested_tier = cfg.get("billing_tier") or "free"
    if requested_tier not in billing.LIMITS:
        raise NeedsInput("免费额度档位需要是 free 或 payg", "billing_tier")
    cpu, memory = requested_size
    if not billing.Usage.of(cpu, memory).for_hours(timedelta(days=31)).within(billing.LIMITS[requested_tier]):
        raise NeedsInput("所选规格无法在该档位连续免费运行 31 天", "size", "billing_tier")

    pub = cfg.get("ssh_public_key_file")
    if not pub:
        raise NeedsInput("需要本机 SSH 公钥文件", "ssh_public_key_file")
    path = Path(pub).expanduser().resolve()
    private = cfg.get("ssh_private_key_file")
    if private:
        public, identity_file, ssh_mode = verify_ssh_pair(str(path), private)
        key_fields = {"ssh_public_key_file": str(path), "ssh_private_key_file": private,
                      "ssh_identity_file": identity_file, "ssh_mode": ssh_mode}
    else:
        try:
            public = path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise NeedsInput("无法读取本机 SSH 公钥", "ssh_public_key_file") from exc
        key_fields = {}
    if "\n" in public or "\r" in public:
        raise NeedsInput("SSH 公钥文件只能包含一条公钥", "ssh_public_key_file")
    algorithm, encoded = _public_key_parts(public)
    try:
        blob = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise NeedsInput("SSH 公钥编码无效", "ssh_public_key_file") from exc
    name = algorithm.encode("ascii")
    if not blob.startswith(len(name).to_bytes(4, "big") + name) or len(blob) <= 4 + len(name):
        raise NeedsInput("SSH 公钥内容和算法不匹配", "ssh_public_key_file")
    compartment = session.compartment(cfg.get("compartment_id"))
    source = network.ssh_source(cfg["ssh_source_cidr"]) if cfg.get("ssh_source_cidr") else None
    subnet_id = cfg.get("subnet_id")
    if subnet_id:
        subnet = g._call(g.network.get_subnet, subnet_id).data
        allowed = g._validate_subnet(subnet)
        if source and allowed != source:
            raise NeedsInput("子网的 SSH 规则与指定的来源不符", "ssh_source_cidr")
        source = allowed
    else:
        choices = list(network.public_subnets(g, compartment, source))
        if len(choices) > 1:
            raise NeedsInput("有多个合适的子网，请明确指定", "subnet_id")
        subnet, source = choices[0] if choices else (None, source)
        subnet_id = subnet.id if subnet else None
    if source is None:
        raise NeedsInput("新网络需要允许连接的 IPv4 /32 来源", "ssh_source_cidr")
    image_type = cfg.get("image_type", "standard")
    if image_type not in {"standard", "minimal"}:
        raise NeedsInput("请选择官方 Ubuntu 标准或 Minimal 镜像", "image_type")
    image_id = g._image_id(image_type)
    explicit_ad = cfg.get("availability_domain")
    candidates = [g._availability_domain(explicit_ad)] if explicit_ad else g.availability_domains()
    if subnet and subnet.availability_domain:
        candidates = [ad for ad in candidates if ad == subnet.availability_domain]
    candidates = [ad for ad in candidates if compatible(g, ad, image_id, requested_size, compartment)]
    if not candidates:
        raise NeedsInput("没有适合该规格和子网的可用域", "availability_domain", "size")

    notification = None
    topic, email = cfg.get("notification_topic_id"), cfg.get("notification_email")
    if topic or email:
        if not topic or not email:
            raise NeedsInput("启用 OCI Notifications 需要主题和邮箱", "notification_topic_id", "notification_email")
        notification = {"topic": topic, "email": email}
    task_id = uuid.uuid4().hex
    spec = {
        "region": g.region, "oci_profile": g.profile, "tenancy_id": g.tenancy_id, "compartment_id": compartment,
        "shape": SHAPE, "ocpus": cpu, "memory_gb": memory, "boot_gb": 50, "boot_vpus": 10,
        "domain_candidates": candidates, "subnet_id": subnet_id, "ssh_source_cidr": source, "image_id": image_id,
        "display_name": f"oci-a1-{compact_size(requested_size)}-{task_id[:8]}",
        "ssh_public_key": public, "task_id": task_id, "allow_same_size": True, **key_fields,
    }
    return {"task_id": task_id, "operation": "create", "spec": spec, "billing_tier": requested_tier,
            "notification": notification}


def resize_plan(session, instance_id, size):
    g = session.gateway
    if not instance_id.startswith("ocid1.instance."):
        raise NeedsInput("缩配需要实例 OCID", "instance_id")
    vm = g._call(g.compute.get_instance, instance_id).data
    if vm.id != instance_id or vm.shape != SHAPE or not vm.shape_config:
        raise SetupError("目标必须是指定账号和区域中的 A1 实例")
    config = vm.shape_config
    current = (config.ocpus, config.memory_in_gbs)
    if current == size and vm.lifecycle_state == "RUNNING":
        return None
    if vm.lifecycle_state != "RUNNING" or current[0] != 4:
        raise SetupError("缩配预检要求目标是一台运行中的 4 OCPU A1")
    if size[0] > current[0] or size[1] > current[1] or current == size:
        raise SetupError("缩配规格不能增加 CPU 或内存")
    if not compatible(g, vm.availability_domain, vm.image_id, size, vm.compartment_id):
        raise SetupError("镜像或可用域不支持目标规格")
    task_id = uuid.uuid4().hex
    spec = {"region": g.region, "oci_profile": g.profile, "tenancy_id": g.tenancy_id,
            "compartment_id": vm.compartment_id, "ad_name": vm.availability_domain}
    return {"task_id": task_id, "operation": "resize", "spec": spec, "instance_id": vm.id,
            "display_name": vm.display_name, "original_size": current, "target_size": size,
            "require_task_tag": False}


def evidence_from(args, cfg):
    if args.billing_evidence:
        return _read_config(args.billing_evidence)
    if args.confirm_no_extra_lag_usage:
        return {"kind": "unmetered_extra", "as_of": billing.utc_now().isoformat(), "ocpu_hours": 0, "gb_hours": 0}
    return cfg.get("billing_evidence")


def plan_dir(root, task_id):
    if not TASK_ID.fullmatch(task_id):
        raise NeedsInput("任务编号格式无效", "task_id")
    return root / "tasks" / task_id


def put_plan(root, plan):
    directory = plan_dir(root, plan["task_id"])
    ensure_private_dir(directory.parent)
    ensure_private_dir(directory)
    save(directory / "plan.json", {**plan, "sha256": spec_digest(plan)})
    return directory


def load_plan(root, task_id):
    directory = plan_dir(root, task_id)
    if directory.is_symlink() or not directory.is_dir():
        raise NeedsInput("未找到该任务", "task_id")
    plan = _read_config(directory / "plan.json")
    if (plan.get("task_id") != task_id or plan.pop("sha256", None) != spec_digest(plan)
            or plan.get("operation") not in {"create", "resize"}):
        raise SetupError("任务计划与预检记录不一致，请重新预检")
    return directory, plan


def budget_check(session, plan, evidence, *, additional=True):
    spec = plan["spec"]
    if session.gateway.region != session.home:
        raise billing.BillingError("免费建机需要使用租户主区域")
    try:
        extra = billing.Usage.of(spec["ocpus"], spec["memory_gb"]) if additional else billing.Usage()
        return billing.check(session.gateway, session.subscriptions, session.gateway._compartments(),
                             plan["billing_tier"], extra, evidence, add_boot=50 if additional else 0)
    except (ProviderError, session.gateway.oci.exceptions.RequestException) as exc:
        raise billing.BillingError("无法完整读取账号的用量或资源清单") from exc


def prepare_command(root, session, args, cfg, out):
    default_size = size_arg(cfg["size"]) if cfg.get("size") else CAPACITY_TARGET
    size = args.size or default_size
    if args.command == "resize":
        plan = resize_plan(session, args.instance_id, size)
        if plan is None:
            out.emit("done", result={"instance_id": args.instance_id, "size": compact_size(size)})
            return 0
        directory = put_plan(root, plan)
        out.emit("prepared", task_id=plan["task_id"], result=public_plan(plan),
                 paths={"plan": str(directory / "plan.json")})
        return 0
    plan = create_plan(session, cfg, size)
    directory = put_plan(root, plan)
    evidence = evidence_from(args, cfg)
    if evidence is not None:
        save(directory / "billing-evidence.json", evidence)
    result = public_plan(plan)
    paths = {"plan": str(directory / "plan.json")}
    try:
        checks = budget_check(session, plan, evidence)
    except billing.BillingError as exc:
        out.emit("needs_input", task_id=plan["task_id"], result={**result, "reason": str(exc)},
                 missing=["billing_evidence_or_oci_permissions"], paths=paths)
        return 2
    out.emit("prepared" if checks["allowed"] else "billing_blocked", task_id=plan["task_id"],
             result=result, checks=checks, paths=paths)
    return 0 if checks["allowed"] else 2


def sibling_creation_pending(directory, tenant):
    for sibling in directory.parent.iterdir():
        if sibling == directory or sibling.is_symlink() or not TASK_ID.fullmatch(sibling.name):
            continue
        path = sibling / "launch.json"
        if path.exists():
            state = StateStore(path).load()
            if state["spec"]["tenancy_id"] == tenant and state["phase"] in {"pending", "created"}:
                return True
    return False


def find_ready_domain(gateway, spec):
    wait = Event("capacity_poll", 180)
    samples = []
    for domain in spec["domain_candidates"]:
        row, wait = sample(gateway, domain, (spec["ocpus"], spec["memory_gb"]))
        samples.append(row)
        if available(row):
            return domain, wait, samples
        if wait.rate_limited or wait.kind == "capacity_query_blocked":
            break
    return None, wait, samples


def run_create(root, directory, plan, session, args, cfg, out):
    g = session.gateway
    spec = plan["spec"]
    ev_path = directory / "billing-evidence.json"
    new_evidence = evidence_from(args, cfg)
    if new_evidence is not None:
        save(ev_path, new_evidence)
    evidence = _read_config(ev_path) if ev_path.exists() else None
    task = plan["task_id"]
    checks = {}
    g.known_hosts_path = root / "known_hosts"
    store = StateStore(directory / "launch.json")
    notifier = None

    def authorize(_, additional):
        nonlocal checks
        if sibling_creation_pending(directory, g.tenancy_id):
            raise billing.BillingError("该租户另有创建任务等待核对，待其完成后再运行")
        checks = budget_check(session, plan, evidence, additional=additional)
        if not checks["allowed"]:
            raise billing.BillingError("预计计算或启动卷用量超过免费额度")

    reason = ""

    def record_authorization(values, additional):
        nonlocal reason
        try:
            authorize(values, additional)
        except billing.BillingError as exc:
            reason = str(exc)
            raise

    notice = plan.get("notification")
    if notice:
        notifier = EmailNotifier(g, directory / "email.json", size=(spec["ocpus"], spec["memory_gb"]))
        if not notifier.path.exists():
            notifier.configure(notice["topic"], notice["email"])
    engine = Engine(store, g, authorize=record_authorization)
    tenant_lock = hashlib.sha256(g.tenancy_id.encode()).hexdigest()[:24]
    capacity_rows = []
    while True:
        error = None
        stepped = False
        with ProcessLock(root / f"tenant-{tenant_lock}.lock"):
            old = store.load() if store.path.exists() else None
            if old is None or old["phase"] == "ready":
                requested = spec if old is None else dict(spec, domain_candidates=[old["spec"]["ad_name"]])
                domain, wait, capacity_rows = find_ready_domain(g, requested)
                if domain is None:
                    if wait.kind == "capacity_query_blocked":
                        out.progress(directory, "capacity_query_blocked", task_id=task,
                                     result={"capacity": capacity_rows})
                        return 2
                    kind = ("capacity_query_retry" if any(r["status"] == "QUERY_FAILED" for r in capacity_rows)
                            else "waiting_capacity")
                    event = Event(kind, wait.delay, wait.rate_limited)
                else:
                    try:
                        if old is None:
                            authorize(spec, True)
                            net_path = directory / "network.json"
                            record = _read_config(net_path) if net_path.exists() else {}
                            subnet = network.provision_network(g, spec, record, lambda data: save(net_path, data))
                            store.save(new_state(dict(spec, ad_name=domain, subnet_id=subnet), task))
                        current = store.load()["spec"]
                        network.provision_network(g, current, {}, lambda _: None)
                        event = engine.step()
                        stepped = True
                    except network.NetworkPending:
                        event = Event("waiting_network", 20)
                    except billing.BillingError as exc:
                        reason = str(exc)
                        event = Event("authorization_required")
                    except (ProviderError, g.oci.exceptions.RequestException) as exc:
                        error = _error_detail(exc)
                        if isinstance(exc, ProviderError) and _fatal(exc):
                            out.progress(directory, "oci_error", task_id=task, result={"error": error})
                            return 2
                        event = _retry_event("network_or_preflight_retry", exc)
            else:
                capacity_rows = []
                event = engine.step()
                stepped = True
        snapshot = store.load() if store.path.exists() else None
        if stepped and snapshot:
            error = snapshot.get("last_error")
        if event.kind == "authorization_required":
            out.progress(directory, "billing_blocked", task_id=task, checks=checks,
                         result={"reason": reason}, paths={"plan": str(directory / "plan.json")})
            return 2
        if snapshot and snapshot["phase"] in {"done", "halted"}:
            status = snapshot["phase"]
            result = {"instance_id": snapshot.get("instance_id"), "reason": snapshot.get("reason"),
                      "size": compact_size((spec["ocpus"], spec["memory_gb"]))}
            if error:
                result["error"] = error
            if notifier and status == "done":
                try:
                    notifier.publish(snapshot["reason"], task_id=snapshot["task_id"])
                    result["email"] = "submitted"
                except (SetupError, ProviderError, g.oci.exceptions.RequestException):
                    result["email"] = "notification_unverified"
            out.progress(directory, status, task_id=task, checks=checks, result=result)
            return 0 if status == "done" else 2
        result = {"instance_id": snapshot.get("instance_id") if snapshot else None,
                  "retry_after_seconds": event.delay, "capacity": capacity_rows}
        if error:
            result["error"] = error
        out.progress(directory, event.kind, task_id=task, checks=checks, result=result)
        if not args.watch:
            return 0
        time.sleep(_wait_seconds(event, region=g.region) if event.delay else 1)


def run_resize(directory, plan, session, args, out):
    g = session.gateway
    task = plan["task_id"]
    desired = tuple(plan["target_size"])
    path = directory / "resize.jsonl"
    progress = _read_resize_progress(path, task)
    while True:
        if progress.get("phase") == "pending":
            result = _verify_resize(g, plan, path, progress)
            progress = _read_resize_progress(path, task)
            if result is None:
                if not args.watch:
                    out.progress(directory, "retry", task_id=task, result={"reason": progress.get("reason")})
                    return 0
                time.sleep(180)
                continue
        if progress.get("phase") in {"done", "paused"}:
            out.progress(directory, progress["phase"], task_id=task, result=progress,
                         paths={"resize_log": str(path)})
            return int(progress["phase"] == "paused")
        lifecycle, current, etag = _resize_target(g, plan)
        if lifecycle == "RUNNING" and current == desired:
            progress = _write_resize_progress(path, task, "done", ocpus=current[0], memory_gb=current[1])
            continue
        if lifecycle != "RUNNING":
            raise SetupError("目标实例目前不可缩配，请先核对实例状态")
        row, wait = sample(g, plan["spec"]["ad_name"], desired)
        if wait.kind == "capacity_query_blocked":
            out.progress(directory, wait.kind, task_id=task, result={"capacity": row},
                         paths={"resize_log": str(path)})
            return 2
        if available(row):
            if not etag:
                raise SetupError("OCI 未提供目标实例版本")
            # The volume and VNIC are retained by OCI. Never submit a delete or start here.
            progress = _write_resize_progress(path, task, "pending")
            try:
                response = g.resize_instance(plan["instance_id"], etag, desired)
            except ProviderError as exc:
                if _out_of_capacity(exc) or exc.status in {412, 429}:
                    progress = _write_resize_progress(path, task, "retry", error=_error_detail(exc))
                    wait = _retry_event("capacity_poll", exc)
                elif _fatal(exc):
                    progress = _write_resize_progress(path, task, "paused", reason="rejected",
                                                      error=_error_detail(exc))
                    continue
            except g.oci.exceptions.RequestException:
                # Keep the pending marker if OCI might have accepted the update.
                pass
            else:
                progress = _write_resize_progress(path, task, "pending",
                                                  work_request_id=response.headers.get("opc-work-request-id"))
        state = progress.get("phase") if available(row) else (
            "capacity_query_retry" if row["status"] == "QUERY_FAILED" else "waiting_capacity")
        result = {"capacity": row, "instance_id": plan["instance_id"]}
        if state == "retry" and progress.get("error"):
            result["error"] = progress["error"]
        out.progress(directory, state, task_id=task, result=result, paths={"resize_log": str(path)})
        if not args.watch:
            return 0
        if progress.get("phase") != "pending":
            time.sleep(_wait_seconds(wait, region=g.region))


def run_command(root, args, cfg, out):
    directory, plan = load_plan(root, args.task_id)
    with ProcessLock(directory / "run.lock"):
        spec = plan["spec"]
        session = Session.open({"oci_profile": spec["oci_profile"], "region": spec["region"]})
        if session.gateway.tenancy_id != spec["tenancy_id"]:
            raise SetupError("OCI 账号与已确认的任务不匹配")
        if plan["operation"] == "resize":
            return run_resize(directory, plan, session, args, out)
        return run_create(root, directory, plan, session, args, cfg, out)


def main(argv=None):
    _configure_console()
    args = build_parser().parse_args(argv)
    out = Output(args.json)
    try:
        cfg = configuration(args)
        root = Path(args.data_dir or os.environ.get("OCI_A1_HOME") or Path.home() / ".oci-a1").expanduser()
        ensure_private_dir(root)
        if args.command == "summary":
            with ProcessLock(root / "capacity.lock"):
                result, paths = inventory_summary(root, cfg.get("region"), args.since)
            out.emit("summary", result=result, paths=paths)
            return 0
        if args.command == "status":
            directory, plan = load_plan(root, args.task_id)
            log = directory / "launch.json"
            resize_log = directory / "resize.jsonl"
            result = public_plan(plan)
            reason = None
            if log.exists():
                state = StateStore(log).load()
                result.update(instance_id=state.get("instance_id"), reason=state.get("reason"))
                reason = state["phase"]
            elif resize_log.exists():
                progress = _read_resize_progress(resize_log, args.task_id)
                reason = progress["phase"]
                result.update(reason=progress.get("reason"))
            progress_path = directory / "progress.json"
            progress = _read_config(progress_path) if progress_path.exists() else {}
            status = progress.get("status")
            if status and (status == reason or reason not in {"done", "halted", "paused"}):
                reason = status
                result.update(progress.get("result") or {})
            out.emit(reason or "prepared", task_id=args.task_id, result=result, checks=progress.get("checks"),
                     paths={"plan": str(directory / "plan.json"), **(progress.get("paths") or {})})
            return 0
        if args.command == "run":
            return run_command(root, args, cfg, out)
        session = Session.open(cfg)
        if args.command == "capacity":
            return capacity(root, session, args, out)
        if args.command == "inspect":
            return inspect(session, cfg, out)
        return prepare_command(root, session, args, cfg, out)
    except KeyboardInterrupt:
        out.emit("interrupted")
        return 130
    except NeedsInput as exc:
        out.emit("needs_input", missing=exc.fields, result={"reason": str(exc)})
    except (StateError, SetupError) as exc:
        out.emit("blocked", result={"reason": str(exc)})
    except ProviderError as exc:
        out.emit("oci_error", result=_error_detail(exc))
    except (OSError, ValueError, oci.exceptions.RequestException) as exc:
        out.emit("error", result={"type": type(exc).__name__})
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
