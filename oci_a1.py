"""OCI A1 Provisioner runs one instance-creation task in a selected region."""

from __future__ import annotations

import argparse
import csv
import hashlib
import ipaddress
import json
import os
import random
import re
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from math import ceil
from pathlib import Path

from a1_core import (Engine, Event, GuardError, ProviderError, StateError, StateStore,
                     _error_detail, _fatal, _out_of_capacity, _retry_event, new_state)

DEFAULT_REGION = "ap-tokyo-1"
DEFAULT_PROFILE = "TOKYO"
BEIJING_TZ = timezone(timedelta(hours=8))
SHAPE = "VM.Standard.A1.Flex"
ORIGINAL_SIZE = (4, 24)
CAPACITY_TARGET = (2, 12)
LAUNCH_SIZES = {"4c24g": ORIGINAL_SIZE, "2c12g": CAPACITY_TARGET}
CAPACITY_STATUS_TEXT = {
    "AVAILABLE": "有容量",
    "OUT_OF_HOST_CAPACITY": "无容量",
    "HARDWARE_NOT_SUPPORTED": "硬件不支持",
    "QUERY_FAILED": "查询失败",
}
DEFAULT_VCN_NAME = "tokyo-vcn"
DEFAULT_SUBNET_NAME = "tokyo-public"
TASK_TAG = "tokyo_a1_task"  # Keep recognizing instances from earlier tasks.
LOCAL_DIR = Path(__file__).resolve().parent / ".local"
STATE_FILE = LOCAL_DIR / "state.json"
CONFIG_FILE = Path(__file__).resolve().parent / "config.json"


class SetupError(GuardError):
    pass


def _configure_console() -> None:
    if os.name == "nt":
        # Windows pipes can inherit a legacy code page that cannot encode the CLI messages.
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8")


def _run_quiet(args: list[str], timeout: int = 30) -> subprocess.CompletedProcess:
    return subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          timeout=timeout, check=False)


def _current_sid() -> str:
    result = _run_quiet(["whoami.exe", "/user", "/fo", "csv", "/nh"])
    if result.returncode:
        raise SetupError("无法获取当前 Windows 用户标识")
    try:
        rows = list(csv.reader(result.stdout.decode("mbcs", errors="replace").splitlines()))
        sid = rows[0][1]
    except (IndexError, UnicodeError) as exc:
        raise SetupError("无法读取当前 Windows 用户标识") from exc
    if not re.fullmatch(r"S-1-\d+(?:-\d+)+", sid):
        raise SetupError("Windows 用户标识格式无效")
    return sid


def ensure_local_dir() -> None:
    ensure_private_dir(LOCAL_DIR)


def ensure_private_dir(path: Path) -> None:
    try:
        path.mkdir(mode=0o700, parents=True)
    except FileExistsError:
        pass
    if path.is_symlink() or not path.is_dir():
        raise SetupError("本地状态目录无效")
    if os.name == "nt":
        _restrict_to_current_user(path, _current_sid())
    else:
        if path.stat().st_uid != os.getuid():
            raise SetupError("本地状态目录不属于当前用户")
        path.chmod(0o700)


def _ssh_program(name: str) -> str:
    return name + (".exe" if os.name == "nt" else "")


def _restrict_to_current_user(path: Path, sid: str) -> None:
    """Replace the directory DACL atomically; no inherited or extra ACEs."""
    import ctypes
    from ctypes import wintypes

    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    descriptor = ctypes.c_void_p()
    dacl = ctypes.c_void_p()
    present, defaulted = wintypes.BOOL(), wintypes.BOOL()
    convert = advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p]
    convert.restype = wintypes.BOOL
    get_dacl = advapi.GetSecurityDescriptorDacl
    get_dacl.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.BOOL),
                         ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.BOOL)]
    get_dacl.restype = wintypes.BOOL
    set_security = advapi.SetNamedSecurityInfoW
    set_security.argtypes = [wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD,
                             ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
    set_security.restype = wintypes.DWORD
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    if not convert(f"D:P(A;OICI;FA;;;{sid})", 1, ctypes.byref(descriptor), None):
        raise SetupError("无法创建本地状态目录的访问权限")
    try:
        if not get_dacl(descriptor, ctypes.byref(present), ctypes.byref(dacl), ctypes.byref(defaulted)) or not present.value:
            raise SetupError("无法读取本地状态目录的访问权限")
        # SE_FILE_OBJECT, DACL_SECURITY_INFORMATION | PROTECTED_DACL_SECURITY_INFORMATION.
        if set_security(str(path), 1, 0x80000004, None, None, dacl, None) != 0:
            raise SetupError("无法限制本地状态目录的访问权限")
    finally:
        kernel.LocalFree(descriptor)


class ProcessLock:
    """A process-scoped file lock; Windows releases it after a crash."""

    def __init__(self, path: Path):
        self.path = path
        self.file = None

    def __enter__(self):
        self.file = self.path.open("a+b")
        if self.file.seek(0, os.SEEK_END) == 0:
            self.file.write(b"0")
            self.file.flush()
        self.file.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self.file.close()
            self.file = None
            raise SetupError("另一份任务正在运行") from exc
        return self

    def __exit__(self, *_args):
        if self.file is not None:
            try:
                self.file.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(self.file.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self.file.fileno(), fcntl.LOCK_UN)
            finally:
                self.file.close()


def _public_key_parts(text: str) -> tuple[str, str]:
    parts = text.strip().split()
    if len(parts) < 2 or parts[0] not in {"ssh-ed25519", "ssh-rsa", "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521"}:
        raise SetupError("SSH 公钥格式无效")
    return parts[0], parts[1]


def verify_ssh_pair(public_path: str, private_path: str) -> tuple[str, str, str]:
    public_file = Path(os.path.expanduser(public_path)).resolve()
    private_file = Path(os.path.expanduser(private_path)).resolve()
    if not public_file.is_file() or not private_file.is_file() or public_file == private_file:
        raise SetupError("未找到独立的 SSH 公钥和私钥文件")
    try:
        public = public_file.read_text(encoding="utf-8").strip()
        if "\n" in public or "\r" in public:
            raise SetupError("SSH 公钥文件必须只包含一条公钥")
        expected = _public_key_parts(public)
        result = _run_quiet([_ssh_program("ssh-keygen"), "-y", "-P", "", "-f", str(private_file)])
        if result.returncode == 0:
            if _public_key_parts(result.stdout.decode("utf-8")) != expected:
                raise SetupError("SSH 公钥和私钥不匹配")
            return public, str(private_file), "file"
        agent = _run_quiet([_ssh_program("ssh-add"), "-L"])
        if agent.returncode == 0:
            for line in agent.stdout.decode("utf-8").splitlines():
                try:
                    if _public_key_parts(line) == expected:
                        return public, str(public_file), "agent"
                except SetupError:
                    continue
        raise SetupError("无法验证 SSH 密钥；加密私钥需要先载入 ssh-agent")
    except (OSError, UnicodeError, subprocess.TimeoutExpired) as exc:
        raise SetupError("无法在本机验证 SSH 密钥对") from exc


def _read_config(path: Path) -> dict:
    try:
        with path.open("r", encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, ValueError) as exc:
        raise SetupError("无法读取本地配置文件") from exc
    if not isinstance(cfg, dict):
        raise SetupError("配置文件格式无效")
    return cfg


def _config_text(cfg: dict, key: str, default: str) -> str:
    value = cfg.get(key, default)
    if not isinstance(value, str) or not value.strip():
        raise SetupError(f"{key} 必须是非空字符串")
    return value.strip()


def load_config(path: Path) -> dict:
    cfg = _read_config(path)
    for key in ("ssh_public_key_file", "ssh_private_key_file"):
        if not isinstance(cfg.get(key), str) or not cfg[key].strip():
            raise SetupError("配置文件缺少 SSH 密钥文件路径")
    for key in ("notification_topic_id", "notification_email"):
        value = cfg.get(key)
        if not isinstance(value, str) or not value.strip():
            raise SetupError(f"配置文件缺少 {key}")
        cfg[key] = value.strip()
    for key, default in (
        ("oci_profile", DEFAULT_PROFILE), ("region", DEFAULT_REGION),
        ("vcn_name", DEFAULT_VCN_NAME), ("subnet_name", DEFAULT_SUBNET_NAME),
    ):
        cfg[key] = _config_text(cfg, key, default)
    cfg["region"] = cfg["region"].lower()
    availability_domain = cfg.get("availability_domain", "")
    if not isinstance(availability_domain, str):
        raise SetupError("availability_domain 必须是字符串")
    cfg["availability_domain"] = availability_domain.strip()
    cfg.setdefault("image_type", "standard")
    if cfg["image_type"] not in {"standard", "minimal"}:
        raise SetupError("镜像类型必须为 standard 或 minimal")
    return cfg


def _retry_after(exc) -> int:
    headers = getattr(exc, "headers", None) or {}
    value = headers.get("retry-after") or headers.get("Retry-After")
    if not value:
        return 0
    try:
        return max(0, int(value))
    except (ValueError, TypeError):
        try:
            deadline = parsedate_to_datetime(value)
            return max(0, ceil((deadline - datetime.now(timezone.utc)).total_seconds()))
        except (TypeError, ValueError, OverflowError):
            return 0


def _oracle_no_proxy() -> None:
    for key in ("NO_PROXY", "no_proxy"):
        entries = [x.strip() for x in os.environ.get(key, "").split(",") if x.strip()]
        if ".oraclecloud.com" not in entries:
            entries.append(".oraclecloud.com")
        os.environ[key] = ",".join(entries)


def _capacity_result(item) -> dict:
    status = item.availability_status
    if status not in {"AVAILABLE", "OUT_OF_HOST_CAPACITY", "HARDWARE_NOT_SUPPORTED"}:
        status = "UNKNOWN"
    count = item.available_count
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        count = None
    return {"status": status, "available_count": count}


def _spec_size(spec) -> tuple[int, int]:
    return spec.get("ocpus", ORIGINAL_SIZE[0]), spec.get("memory_gb", ORIGINAL_SIZE[1])


class OCIGateway:
    def __init__(self, profile: str = DEFAULT_PROFILE, region: str = DEFAULT_REGION, *,
                 check_subscription: bool = False):
        if not isinstance(region, str) or not re.fullmatch(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)+-\d+", region):
            raise SetupError("region 必须使用完整的 OCI 区域 ID，例如 ap-tokyo-1")
        try:
            import oci
        except ImportError as exc:
            raise SetupError("当前 Python 环境没有 OCI SDK") from exc
        self.oci = oci
        self.profile = profile
        self.region = region
        _oracle_no_proxy()
        config_path = Path(os.path.expanduser("~/.oci/config"))
        try:
            cfg = oci.config.from_file(str(config_path), profile)
            oci.config.validate_config(cfg)
            self.tenancy_id = cfg["tenancy"]
            self.no_retry = oci.retry.NoneRetryStrategy()
            options = {"timeout": (10, 20), "retry_strategy": self.no_retry}
            if check_subscription:
                profile_identity = oci.identity.IdentityClient(cfg, **options)
                subscriptions = self._call(profile_identity.list_region_subscriptions, self.tenancy_id).data
                if not any(item.region_name == region and item.status == "READY" for item in subscriptions):
                    raise SetupError("租户在目标区域没有已就绪的订阅")
            self.config = {**cfg, "region": region}
            self.identity = oci.identity.IdentityClient(self.config, **options)
            self.compute = oci.core.ComputeClient(self.config, **options)
            self.network = oci.core.VirtualNetworkClient(self.config, **options)
            self.storage = oci.core.BlockstorageClient(self.config, **options)
            self.work = oci.work_requests.WorkRequestClient(self.config, **options)
        except (SetupError, ProviderError):
            raise
        except Exception as exc:
            raise SetupError("无法使用指定的 OCI profile 初始化客户端") from exc

    def _call(self, method, *args, **kwargs):
        try:
            return method(*args, retry_strategy=self.no_retry, **kwargs)
        except self.oci.exceptions.ServiceError as exc:
            raise ProviderError(exc.status, exc.code, exc.message, _retry_after(exc)) from exc

    def _pages(self, method, *args, **kwargs):
        page = None
        while True:
            options = dict(kwargs)
            if page:
                options["page"] = page
            result = self._call(method, *args, **options)
            yield from result.data
            page = result.headers.get("opc-next-page")
            if not page:
                return

    def _compartments(self):
        children = self._pages(self.identity.list_compartments, self.tenancy_id,
                               access_level="ANY", compartment_id_in_subtree=True)
        return [self.tenancy_id] + [x.id for x in children if x.lifecycle_state != "DELETED"]

    def _all_instances(self):
        for compartment in self._compartments():
            yield from self._pages(self.compute.list_instances, compartment)

    def find_conflicts(self, spec, task_id):
        if "ssh_public_key_file" in spec:
            public, identity, mode = verify_ssh_pair(spec["ssh_public_key_file"], spec["ssh_private_key_file"])
            if (_public_key_parts(public) != _public_key_parts(spec["ssh_public_key"])
                    or identity != spec["ssh_identity_file"] or mode != spec["ssh_mode"]):
                raise SetupError("SSH 密钥状态发生变化")
        if "ssh_source_cidr" in spec:
            subnet = self._call(self.network.get_subnet, spec["subnet_id"]).data
            if self._validate_subnet(subnet) != spec["ssh_source_cidr"]:
                raise SetupError("SSH 来源规则发生变化")
        size = _spec_size(spec)
        conflicts = []
        for instance in self._all_instances():
            tags = instance.freeform_tags or {}
            if tags.get(TASK_TAG) == task_id:
                conflicts.append(instance.id)
                continue
            if (spec.get("allow_same_size") or instance.lifecycle_state == "TERMINATED"
                    or instance.shape != SHAPE):
                continue
            shape = instance.shape_config
            if shape is None or shape.ocpus is None or shape.memory_in_gbs is None:
                raise SetupError("无法判断现有 A1 实例规格")
            if (float(shape.ocpus), float(shape.memory_in_gbs)) == size:
                conflicts.append(instance.id)
        return conflicts

    def find_task_instances(self, spec, task_id):
        instances = self._pages(self.compute.list_instances, spec["compartment_id"],
                                availability_domain=spec["ad_name"])
        return [x.id for x in instances if (x.freeform_tags or {}).get(TASK_TAG) == task_id]

    def capacity_snapshot(self, spec, *, size=None):
        """Query one A1 configuration in the requested availability domain."""
        m = self.oci.core.models
        size = _spec_size(spec) if size is None else size
        ocpus, memory_gb = size
        shape = m.CreateCapacityReportShapeAvailabilityDetails(
            instance_shape=SHAPE,
            instance_shape_config=m.CapacityReportInstanceShapeConfig(ocpus=ocpus, memory_in_gbs=memory_gb))
        details = m.CreateComputeCapacityReportDetails(
            compartment_id=self.tenancy_id, availability_domain=spec["ad_name"], shape_availabilities=[shape])
        report = self._call(self.compute.create_compute_capacity_report, details).data
        items = report.shape_availabilities or []
        if len(items) != 1:
            raise SetupError("容量报告结果数量不符合预期")
        item = items[0]
        returned_shape = getattr(item, "instance_shape", None)
        config = getattr(item, "instance_shape_config", None)
        if (returned_shape and returned_shape != SHAPE
                or config and (config.ocpus, config.memory_in_gbs) != size):
            raise SetupError("容量报告规格不符合预期")
        return {"checked_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                **_capacity_result(item)}

    def resize_instance(self, instance_id, etag, size=CAPACITY_TARGET):
        m = self.oci.core.models
        ocpus, memory_gb = size
        details = m.UpdateInstanceDetails(
            shape_config=m.UpdateInstanceShapeConfigDetails(ocpus=ocpus, memory_in_gbs=memory_gb),
            update_operation_constraint="ALLOW_DOWNTIME")
        return self._call(self.compute.update_instance, instance_id, details, if_match=etag)

    def _network_ids(self, vcn_name: str, subnet_name: str, ad_name: str):
        compartments = self._compartments()
        vcns = []
        for compartment in compartments:
            vcns.extend(x for x in self._pages(self.network.list_vcns, compartment)
                        if x.display_name == vcn_name and x.lifecycle_state == "AVAILABLE")
        if len(vcns) != 1:
            raise SetupError("未找到唯一的可用 VCN，请核对 vcn_name")
        subnets = []
        for compartment in compartments:
            subnets.extend(x for x in self._pages(self.network.list_subnets, compartment, vcn_id=vcns[0].id)
                           if x.display_name == subnet_name and x.lifecycle_state == "AVAILABLE")
        if len(subnets) != 1 or subnets[0].prohibit_public_ip_on_vnic:
            raise SetupError("未找到唯一的公网子网，请核对 subnet_name")
        subnet = subnets[0]
        if subnet.availability_domain and subnet.availability_domain != ad_name:
            raise SetupError("公网子网与所选可用域不匹配")
        return subnet.id, self._validate_subnet(subnet)

    def _validate_subnet(self, subnet):
        if subnet.lifecycle_state != "AVAILABLE" or subnet.prohibit_public_ip_on_vnic:
            raise SetupError("公网子网不可用")
        route = self._call(self.network.get_route_table, subnet.route_table_id).data
        gateway_ids = [r.network_entity_id for r in route.route_rules
                       if r.destination == "0.0.0.0/0" and r.destination_type == "CIDR_BLOCK"
                       and r.network_entity_id and r.network_entity_id.startswith("ocid1.internetgateway.")]
        if not gateway_ids:
            raise SetupError("公网子网没有通往 Internet Gateway 的默认路由")
        if not any(self._call(self.network.get_internet_gateway, x).data.is_enabled for x in gateway_ids):
            raise SetupError("Internet Gateway 未启用")
        ssh_sources = set()
        for list_id in subnet.security_list_ids:
            rules = self._call(self.network.get_security_list, list_id).data.ingress_security_rules
            for rule in rules:
                if rule.protocol not in ("6", "all"):
                    continue
                opts = rule.tcp_options
                dest = opts.destination_port_range if opts else None
                if rule.protocol == "6" and dest and not (dest.min <= 22 <= dest.max):
                    continue
                if rule.source_type not in (None, "CIDR_BLOCK"):
                    raise SetupError("SSH 来源规则不能确认为单一 IPv4 地址")
                try:
                    source = ipaddress.ip_network(rule.source, strict=False)
                except ValueError as exc:
                    raise SetupError("SSH 来源规则无效") from exc
                if source.version != 4 or source.prefixlen != 32:
                    raise SetupError("SSH 来源规则不是单一 IPv4 /32")
                ssh_sources.add(str(source))
        if len(ssh_sources) != 1:
            raise SetupError("SSH 来源规则不是唯一的 IPv4 /32")
        return next(iter(ssh_sources))

    def _image_id(self, image_type: str):
        pattern = (r"^Canonical-Ubuntu-24\.04-Minimal-aarch64-\d{4}\." if image_type == "minimal"
                   else r"^Canonical-Ubuntu-24\.04-aarch64-\d{4}\.")
        images = self._pages(self.compute.list_images, self.tenancy_id, shape=SHAPE,
                             operating_system="Canonical Ubuntu", sort_by="TIMECREATED", sort_order="DESC")
        for image in images:
            if image.lifecycle_state == "AVAILABLE" and re.match(pattern, image.display_name or ""):
                return image.id
        raise SetupError("没有找到匹配 A1 的 Ubuntu 24.04 ARM 官方镜像")

    def availability_domains(self) -> list[str]:
        names = [ad.name for ad in self._pages(self.identity.list_availability_domains, self.tenancy_id)]
        if not names:
            raise SetupError("目标区域没有可查询的可用域")
        return names

    def _availability_domain(self, selection: str) -> str:
        names = self.availability_domains()
        matches = names
        if selection:
            wanted = selection.upper()
            short = re.fullmatch(r"AD-\d+", wanted)
            matches = [
                name for name in names
                if wanted in (name.upper(), name.rsplit(":", 1)[-1].upper())
                or (short and name.upper().endswith(f"-{wanted}"))
            ]
        if len(matches) == 1:
            return matches[0]
        choices = "、".join(name.rsplit(":", 1)[-1] for name in names)
        raise SetupError(f"请通过 availability_domain 指定唯一可用域。可选项为 {choices}")

    def prepare_spec(self, cfg: dict, task_id: str):
        public_key, identity_file, ssh_mode = verify_ssh_pair(cfg["ssh_public_key_file"], cfg["ssh_private_key_file"])
        ad_name = self._availability_domain(cfg["availability_domain"])
        image_id = self._image_id(cfg["image_type"])
        shapes = self._pages(self.compute.list_shapes, self.tenancy_id,
                             availability_domain=ad_name, image_id=image_id)
        if not any(shape.shape == SHAPE for shape in shapes):
            raise SetupError("所选可用域和镜像组合不支持 VM.Standard.A1.Flex")
        subnet_id, ssh_source_cidr = self._network_ids(cfg["vcn_name"], cfg["subnet_name"], ad_name)
        ocpus, memory_gb = _spec_size(cfg)
        display_name = "tokyo-a1" if self.region == DEFAULT_REGION else f"{self.region}-a1"
        if (ocpus, memory_gb) != ORIGINAL_SIZE:
            display_name += f"-{ocpus}c{memory_gb}g"
        spec = {
            "region": self.region, "oci_profile": self.profile,
            "tenancy_id": self.tenancy_id, "compartment_id": self.tenancy_id,
            "ad_name": ad_name, "shape": SHAPE, "ocpus": ocpus, "memory_gb": memory_gb,
            "boot_gb": 50, "subnet_id": subnet_id, "ssh_source_cidr": ssh_source_cidr,
            "image_id": image_id,
            "ssh_public_key": public_key,
            "ssh_public_key_file": str(Path(os.path.expanduser(cfg["ssh_public_key_file"])).resolve()),
            "ssh_private_key_file": str(Path(os.path.expanduser(cfg["ssh_private_key_file"])).resolve()),
            "ssh_identity_file": identity_file, "ssh_mode": ssh_mode,
            "display_name": display_name,
            "task_id": task_id,
        }
        if self.find_conflicts(spec, task_id):
            raise SetupError("已发现同规格实例，未准备新任务")
        return spec

    def launch(self, spec: dict, token: str):
        m = self.oci.core.models
        ocpus, memory_gb = _spec_size(spec)
        details = m.LaunchInstanceDetails(
            compartment_id=spec["compartment_id"], availability_domain=spec["ad_name"],
            display_name=spec["display_name"], shape=SHAPE,
            shape_config=m.LaunchInstanceShapeConfigDetails(ocpus=ocpus, memory_in_gbs=memory_gb),
            create_vnic_details=m.CreateVnicDetails(subnet_id=spec["subnet_id"], assign_public_ip=True),
            source_details=m.InstanceSourceViaImageDetails(
                image_id=spec["image_id"], boot_volume_size_in_gbs=spec["boot_gb"],
                **({"boot_volume_vpus_per_gb": spec["boot_vpus"]} if "boot_vpus" in spec else {}),
            ),
            metadata={"ssh_authorized_keys": spec["ssh_public_key"]},
            freeform_tags={TASK_TAG: spec["task_id"]}, capacity_reservation_id="",
        )
        response = self._call(self.compute.launch_instance, details, opc_retry_token=token)
        return response.data.id

    def failed_launch_status(self, spec: dict, instance_id: str, task_id: str):
        instance = self._call(self.compute.get_instance, instance_id).data
        if instance.lifecycle_state == "TERMINATING":
            return "waiting"
        shape = instance.shape_config
        if (instance.lifecycle_state != "TERMINATED" or (instance.freeform_tags or {}).get(TASK_TAG) != task_id
                or instance.availability_domain != spec["ad_name"] or instance.compartment_id != spec["compartment_id"]
                or instance.shape != SHAPE or shape is None or (shape.ocpus, shape.memory_in_gbs) != _spec_size(spec)):
            return "not_retryable"
        work = [w for w in self._pages(self.work.list_work_requests, spec["compartment_id"], resource_id=instance_id)
                if w.operation_type == "LaunchInstance"]
        if len(work) != 1:
            return "not_retryable"
        if work[0].status in {"ACCEPTED", "IN_PROGRESS", "CANCELING"}:
            return "waiting"
        if work[0].status != "FAILED":
            return "not_retryable"
        errors = list(self._pages(self.work.list_work_request_errors, work[0].id))
        if not errors or not all(
            e.code == "InternalError"
            and "a problem occurred while provisioning the virtual machine" in " ".join((e.message or "").lower().split())
            and "please retry" in " ".join((e.message or "").lower().split())
            for e in errors
        ):
            return "not_retryable"
        attachments = list(self._pages(self.compute.list_boot_volume_attachments,
                                       spec["ad_name"], spec["compartment_id"], instance_id=instance_id))
        if not attachments:
            return "not_retryable"
        for attachment in attachments:
            if attachment.lifecycle_state not in {"DETACHED", "TERMINATED"}:
                return "waiting"
            volume = self._call(self.storage.get_boot_volume, attachment.boot_volume_id).data
            if volume.lifecycle_state == "TERMINATING":
                return "waiting"
            if volume.lifecycle_state != "TERMINATED" or volume.size_in_gbs != spec["boot_gb"]:
                return "not_retryable"
        return "retryable"

    def start_instance(self, spec: dict, instance_id: str, token: str):
        instance = self._call(self.compute.get_instance, instance_id).data
        shape = instance.shape_config
        if ((instance.freeform_tags or {}).get(TASK_TAG) != spec["task_id"]
                or instance.compartment_id != spec["compartment_id"] or instance.availability_domain != spec["ad_name"]
                or instance.shape != SHAPE or shape is None or (shape.ocpus, shape.memory_in_gbs) != _spec_size(spec)):
            raise SetupError("停止的实例与任务不匹配")
        if instance.lifecycle_state in {"STARTING", "PROVISIONING", "RUNNING"}:
            return
        if instance.lifecycle_state != "STOPPED":
            raise SetupError("实例状态不允许安全启动")
        self._call(self.compute.instance_action, instance_id, "START", opc_retry_token=token)

    def observe(self, spec: dict, instance_id: str):
        instance = self._call(self.compute.get_instance, instance_id).data
        if instance.lifecycle_state == "TERMINATING":
            return "terminating"
        if instance.lifecycle_state == "TERMINATED":
            on_terminated = getattr(self, "on_terminated", None)
            if on_terminated is not None:
                on_terminated()
            return "terminated"
        if instance.lifecycle_state == "STOPPED":
            return "stopped"
        if instance.lifecycle_state != "RUNNING":
            return "waiting"
        on_running = getattr(self, "on_running", None)
        if on_running is not None:
            on_running()
        shape = instance.shape_config
        if (instance.shape != SHAPE or instance.availability_domain != spec["ad_name"]
                or instance.compartment_id != spec["compartment_id"] or shape is None
                or (shape.ocpus, shape.memory_in_gbs) != _spec_size(spec)):
            return "failed"
        boot_attachments = list(self._pages(self.compute.list_boot_volume_attachments,
                                          spec["ad_name"], spec["compartment_id"], instance_id=instance_id))
        boots = [x for x in boot_attachments if x.lifecycle_state == "ATTACHED"]
        if not boots:
            return "waiting"
        if len(boots) != 1 or self._call(self.storage.get_boot_volume, boots[0].boot_volume_id).data.size_in_gbs != spec["boot_gb"]:
            return "failed"
        attachments = self._pages(self.compute.list_vnic_attachments, spec["compartment_id"], instance_id=instance_id)
        for attachment in attachments:
            if attachment.lifecycle_state != "ATTACHED":
                continue
            vnic = self._call(self.network.get_vnic, attachment.vnic_id).data
            if not vnic.is_primary or not vnic.public_ip:
                continue
            if vnic.subnet_id != spec["subnet_id"]:
                return "failed"
            if not spec.get("ssh_identity_file"):
                return "ssh_unverified"
            return self._check_ssh(vnic.public_ip, spec["ssh_identity_file"])
        return "waiting"

    def _check_ssh(self, public_ip: str, private_file: str):
        try:
            ipaddress.IPv4Address(public_ip)
            known_hosts = getattr(self, "known_hosts_path", LOCAL_DIR / "known_hosts")
            args = [_ssh_program("ssh"), "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
                    "-o", "ConnectTimeout=12", "-o", "StrictHostKeyChecking=accept-new",
                    "-o", "HashKnownHosts=yes", "-o", f"UserKnownHostsFile={known_hosts}",
                    "-i", private_file, f"ubuntu@{public_ip}", "true"]
            return "ssh_ok" if _run_quiet(args, timeout=20).returncode == 0 else "ssh_failed"
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return "ssh_failed"


class EmailNotifier:
    """Publish only to the verified, exclusive OCI email subscription."""

    def __init__(self, gateway, path, *, size=ORIGINAL_SIZE):
        self.gateway = gateway
        self.path = Path(path)
        self.ocpus, self.memory_gb = size
        self.client = gateway.oci.ons.NotificationDataPlaneClient(
            gateway.config, timeout=(10, 20), retry_strategy=gateway.no_retry)

    def _load(self):
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise SetupError("无法读取邮件通知配置") from exc
        if (not isinstance(data, dict) or data.get("version") != 1
                or not isinstance(data.get("topic_id"), str)
                or not isinstance(data.get("subscription_id"), str)
                or not re.fullmatch(r"[a-f0-9]{64}", data.get("recipient_sha256", ""))
                or not isinstance(data.get("sent"), bool)):
            raise SetupError("邮件通知配置无效")
        return data

    def _verified_subscription(self, topic_id: str, recipient_sha256: str):
        subscriptions = [s for s in self.gateway._pages(
            self.client.list_subscriptions, self.gateway.tenancy_id, topic_id=topic_id)
            if s.lifecycle_state not in ("DELETED", "DELETING")]
        if len(subscriptions) != 1:
            raise SetupError("邮件通知主题的订阅数量不符合预期")
        sub = subscriptions[0]
        endpoint_hash = hashlib.sha256((sub.endpoint or "").strip().lower().encode("utf-8")).hexdigest()
        if (sub.topic_id != topic_id or (sub.protocol or "").upper() != "EMAIL"
                or endpoint_hash != recipient_sha256
                or sub.lifecycle_state != "ACTIVE"):
            raise SetupError("邮件通知订阅未激活或接收地址发生变化")
        return sub

    def configure(self, topic_id: str, email: str) -> None:
        recipient_sha256 = hashlib.sha256(email.strip().lower().encode("utf-8")).hexdigest()
        sub = self._verified_subscription(topic_id, recipient_sha256)
        self._save({
            "version": 1,
            "topic_id": topic_id,
            "subscription_id": sub.id,
            "recipient_sha256": recipient_sha256,
            "sent": False,
        })

    def verify(self):
        data = self._load()
        sub = self._verified_subscription(data["topic_id"], data["recipient_sha256"])
        if sub.id != data["subscription_id"]:
            raise SetupError("邮件通知订阅标识发生变化")
        return data

    def _save(self, data):
        tmp_name = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent,
                                             prefix=".email-", suffix=".tmp", delete=False) as f:
                tmp_name = f.name
                json.dump(data, f, ensure_ascii=False, sort_keys=True, indent=2)
                f.write("\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_name, self.path)
            tmp_name = None
        finally:
            if tmp_name is not None:
                try:
                    os.unlink(tmp_name)
                except FileNotFoundError:
                    pass

    @staticmethod
    def _attempt(data, task_id):
        attempts = data.setdefault("attempts", {})
        if not isinstance(attempts, dict):
            raise SetupError("邮件通知记录无效")
        attempt = attempts.setdefault(task_id, {})
        if not isinstance(attempt, dict):
            raise SetupError("邮件通知记录无效")
        return attempt

    def capture_capacity(self, spec, task_id):
        data = self._load()
        attempt = self._attempt(data, task_id)
        if "capacity" in attempt:
            return attempt["capacity"]
        try:
            snapshot = self.gateway.capacity_snapshot(spec)
        except Exception as exc:
            snapshot = {"checked_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                        "status": "QUERY_FAILED", "available_count": None, "error": _error_detail(exc)}
        attempt["capacity"] = snapshot
        self._save(data)
        return snapshot

    def _capacity_text(self, data, task_id):
        attempts = data.get("attempts", {})
        attempt = attempts.get(task_id, {}) if isinstance(attempts, dict) and task_id else {}
        snapshot = attempt.get("capacity") if isinstance(attempt, dict) else None
        if not isinstance(snapshot, dict):
            return "容量快照：未记录。"
        status = CAPACITY_STATUS_TEXT.get(snapshot.get("status"), "未知")
        count = snapshot.get("available_count")
        count_text = str(count) if isinstance(count, int) and not isinstance(count, bool) and count >= 0 else "OCI 未提供"
        checked_at = snapshot.get("checked_at", "未知")
        detail = _detail_text(snapshot.get("error"))
        error_text = f"（{detail}）" if detail else ""
        return (f"受理后的容量快照：{checked_at}；状态：{status}{error_text}；"
                f"可创建数量：{count_text}。快照不预留容量。")

    def publish(self, ssh_result=None, *, task_id=None):
        data = self._load()
        if data["sent"]:
            return
        data = self.verify()
        ssh_message = {"ssh_ok": "SSH 验证通过。", "ssh_failed": "SSH 验证未通过，请在本机检查。"}.get(
            ssh_result, "请在 OCI 控制台查看实例详情。")
        message = self.gateway.oci.ons.models.MessageDetails(
            title=f"OCI {self.gateway.region} A1 实例已运行",
            body=f"{self.gateway.region} 实例已进入 RUNNING。创建请求规格为 A1 {self.ocpus} OCPU / {self.memory_gb} GB。\n"
                 + ssh_message + "\n" + self._capacity_text(data, task_id))
        self.gateway._call(self.client.publish_message, data["topic_id"], message)
        data["sent"] = True
        self._save(data)

    def publish_failure(self, task_id, reason, detail=None):
        data = self._load()
        if self._attempt(data, task_id).get("failure_sent") is True:
            return
        data = self.verify()
        attempt = self._attempt(data, task_id)
        failure_detail = _detail_text(detail)
        suffix = f"（{failure_detail}）" if failure_detail else ""
        message = self.gateway.oci.ons.models.MessageDetails(
            title=f"OCI {self.gateway.region} A1 创建失败或任务暂停",
            body=f"{self.gateway.region} A1 {self.ocpus} OCPU / {self.memory_gb} GB 创建任务需要检查。"
                 + reason + suffix + "。\n"
                 + self._capacity_text(data, task_id) + "\n请在 OCI 控制台查看实例和工作请求。")
        self.gateway._call(self.client.publish_message, data["topic_id"], message)
        attempt["failure_sent"] = True
        self._save(data)


class KeepAwake:
    """Prevent idle system sleep while this process owns the task."""

    def __enter__(self):
        self.enabled = False
        if os.name == "nt":
            import ctypes
            self.enabled = bool(ctypes.windll.kernel32.SetThreadExecutionState(0x80000001))
            if not self.enabled:
                print("无法阻止系统闲置休眠；休眠期间任务会暂停。", flush=True)
        return self

    def __exit__(self, *_args):
        if self.enabled:
            import ctypes
            ctypes.windll.kernel32.SetThreadExecutionState(0x80000000)


EVENTS = {
    "create_started": "建机任务已启动或恢复",
    "out_of_capacity": "OCI 主机容量不足，等待下一轮",
    "rate_limited": "OCI 限流，等待后再试",
    "unknown_result": "创建结果不明，保留原请求和令牌",
    "reconcile_retry": "暂时无法核对原请求，等待后重试",
    "preflight_retry": "暂时无法检查现有实例，等待后重试",
    "created": "实例已受理，停止创建并检查运行状态",
    "instance_starting": "实例尚未就绪",
    "instance_check_retry": "实例状态暂时无法读取，将再次检查",
    "ssh_ok": "实例正在运行，SSH 验证通过",
    "ssh_failed": "实例正在运行，但 SSH 验证未通过",
    "done": "任务已结束，不会再次创建",
    "halted": "任务已暂停，不会再次创建",
    "existing_instance": "发现目标实例，任务已停止",
    "service_rejected": "OCI 拒绝请求，任务已暂停",
    "preflight_failed": "无法完成实例检查，任务已暂停",
    "reconcile_failed": "无法核对原请求，任务已暂停",
    "multiple_task_instances": "发现多个任务实例，任务已暂停",
    "token_expired_or_clock_changed": "请求令牌已接近失效或系统时间发生变化，任务已暂停",
    "token_invalidated": "OCI 报告原请求令牌已失效，任务已暂停",
    "invalid_request_time": "请求时间无效，任务已暂停",
    "instance_failed": "实例状态或规格未通过验证，任务已暂停",
    "instance_check_failed": "无法验证实例状态，任务已暂停",
    "instance_terminating": "实例正在终止，等待最终状态",
    "failed_recovery_retry": "暂时无法核对失败实例，等待后重试",
    "failed_recovery_unverified": "失败实例或残留资源无法安全确认，任务已暂停",
    "failed_instance_retry_ready": "失败实例和引导卷已确认终止，等待重试创建",
    "instance_start_requested": "已请求启动本任务的停止实例",
    "instance_start_retry": "启动结果不明，保留原令牌后重试",
    "instance_start_waiting": "启动请求已受理，等待实例状态变化",
    "instance_start_unverified": "实例启动状态无法安全确认，任务已暂停",
    "email_preflight_retry": "暂时无法核对邮件通知，等待后重试",
    "email_preflight_failed": "邮件通知配置验证失败，任务已暂停",
    "email_retry": "创建结果通知尚未提交，稍后重试",
    "running_notice_submitted": "实例运行通知已提交 OCI 邮件服务",
    "result_notice_submitted": "任务结果通知已提交 OCI 邮件服务",
}


def _detail_text(detail):
    if isinstance(detail, dict):
        if detail.get("kind") == "service":
            code = detail.get("code", "")
            code = code if isinstance(code, str) and re.fullmatch(r"[A-Za-z0-9_]{1,80}", code) else "UnknownServiceError"
            status = detail.get("status")
            status = status if isinstance(status, int) and 100 <= status <= 599 else "未知"
            return f"HTTP {status}，{code}"
        elif detail.get("kind") == "local_or_network":
            kind_name = detail.get("type", "")
            kind_name = kind_name if isinstance(kind_name, str) and re.fullmatch(r"[A-Za-z0-9_]{1,80}", kind_name) else "UnexpectedError"
            return kind_name
    return ""


def _write_event(kind: str, detail=None, *, log_path: Path | None = None):
    message = _detail_text(detail)
    suffix = f"（{message}）" if message else ""
    checked_at = datetime.now(BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{checked_at}] {EVENTS.get(kind, '任务已暂停')}{suffix}"
    if log_path is not None:
        with log_path.open("a", encoding="utf-8") as log:
            log.write(line + "\n")
    print(line, flush=True)


def _wait_seconds(event: Event, now: datetime | None = None, *, region: str = DEFAULT_REGION) -> int:
    if event.rate_limited:
        return event.delay
    if event.kind in {"out_of_capacity", "capacity_poll"} and region == DEFAULT_REGION:
        beijing = (now or datetime.now(timezone.utc)).astimezone(BEIJING_TZ)
        if beijing.hour == 3:
            shorter_wait = random.randint(120, 180)
            if (beijing + timedelta(seconds=shorter_wait)).hour == 3:
                return shorter_wait
    return event.delay + (random.randint(0, 120) if event.delay >= 180 else 0)


def _sample_capacity(gateway, ad_name, writer) -> tuple[Event, dict]:
    wait = Event("capacity_poll", 180)
    checked_at = datetime.now(BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S")
    detail = ""
    try:
        result = gateway.capacity_snapshot({"ad_name": ad_name}, size=CAPACITY_TARGET)
    except (ProviderError, SetupError, gateway.oci.exceptions.RequestException) as exc:
        wait = _retry_event("capacity_poll", exc)
        detail = _detail_text(_error_detail(exc))
        result = {"status": "QUERY_FAILED", "available_count": None}
    domain = ad_name.rsplit(":", 1)[-1]
    ocpus, memory_gb = CAPACITY_TARGET
    status, count = result["status"], result["available_count"]
    writer.writerow((checked_at, gateway.profile, gateway.region, domain, SHAPE,
                     ocpus, memory_gb, status, count, detail))
    label = CAPACITY_STATUS_TEXT.get(status, "未知")
    count_text = f"{count} 台" if count is not None else "台数未提供"
    suffix = f"（{detail}）" if detail else f"（{count_text}）"
    print(f"[{checked_at}] {gateway.region} {domain} {ocpus}C{memory_gb}G {label}{suffix}", flush=True)
    return wait, result


def _resize_target(gateway, target):
    spec = target["spec"]
    response = gateway._call(gateway.compute.get_instance, target["instance_id"])
    instance = response.data
    if (instance.id != target["instance_id"] or instance.shape != SHAPE
            or instance.compartment_id != spec["compartment_id"]
            or instance.availability_domain != spec["ad_name"]
            or (target.get("require_task_tag", True)
                and (instance.freeform_tags or {}).get(TASK_TAG) != target["task_id"])):
        raise SetupError("OCI 实例与缩配目标不匹配")
    config = instance.shape_config
    valid_sizes = {tuple(target.get("original_size", ORIGINAL_SIZE)),
                   tuple(target.get("target_size", CAPACITY_TARGET))}
    if config is None or (config.ocpus, config.memory_in_gbs) not in valid_sizes:
        raise SetupError("OCI 实例当前规格超出缩配范围")
    size = (config.ocpus, config.memory_in_gbs)
    return instance.lifecycle_state, size, response.headers.get("etag")


def _read_resize_progress(path, task_id):
    last = {}
    try:
        with path.open(encoding="utf-8") as log:
            for line in log:
                last = json.loads(line)
                if not isinstance(last, dict) or last.get("task_id") != task_id or last.get("phase") not in {
                    "pending", "retry", "paused", "done",
                }:
                    raise SetupError("缩配记录与当前任务不匹配")
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as exc:
        raise SetupError("无法读取缩配记录") from exc
    return last


def _write_resize_progress(path, task_id, phase, **fields):
    row = {"checked_at": datetime.now(BEIJING_TZ).isoformat(timespec="seconds"),
           "task_id": task_id, "phase": phase, **fields}
    with path.open("a", encoding="utf-8") as log:
        log.write(json.dumps(row, ensure_ascii=False) + "\n")
        log.flush()
        os.fsync(log.fileno())
    return row


def _verify_resize(gateway, target, path, progress):
    task_id = target["task_id"]
    original_size = tuple(target.get("original_size", ORIGINAL_SIZE))
    target_size = tuple(target.get("target_size", CAPACITY_TARGET))
    work_id = progress.get("work_request_id")
    deadline = datetime.fromisoformat(progress["checked_at"]) + timedelta(minutes=15)
    while datetime.now(timezone.utc) < deadline:
        try:
            lifecycle, size, _ = _resize_target(gateway, target)
            if work_id:
                request = gateway._call(gateway.work.get_work_request, work_id).data
                if request.status in {"FAILED", "CANCELED"}:
                    if request.status == "FAILED" and lifecycle == "RUNNING" and size == original_size:
                        errors = gateway._pages(gateway.work.list_work_request_errors, work_id)
                        if any(_out_of_capacity(ProviderError(None, error.code, error.message)) for error in errors):
                            _write_resize_progress(path, task_id, "retry", reason="out_of_capacity")
                            return None
                    _write_resize_progress(path, task_id, "paused", reason="work_request_failed")
                    return 1
                work_complete = request.status == "SUCCEEDED"
            else:
                work_complete = True
            if work_complete and lifecycle == "RUNNING" and size == target_size:
                _write_resize_progress(path, task_id, "done", ocpus=size[0], memory_gb=size[1])
                return 0
        except SetupError as exc:
            _write_resize_progress(path, task_id, "paused", reason="target_check_failed", error=_error_detail(exc))
            return 1
        except (ProviderError, gateway.oci.exceptions.RequestException) as exc:
            time.sleep(_retry_event("resize_verify", exc, default_delay=10).delay)
            continue
        time.sleep(10)
    _write_resize_progress(path, task_id, "paused", reason="verification_timeout")
    return 1


def _watch_resize(gateway, target, history, writer):
    task_id = target["task_id"]
    path = LOCAL_DIR / "resize.jsonl"
    progress = _read_resize_progress(path, task_id)
    if progress.get("phase") == "done":
        return 0
    if progress.get("phase") == "paused":
        return 1
    if progress.get("phase") == "pending":
        outcome = _verify_resize(gateway, target, path, progress)
        if outcome is not None:
            return outcome
    lifecycle, size, _ = _resize_target(gateway, target)
    if lifecycle == "RUNNING" and size == CAPACITY_TARGET:
        _write_resize_progress(path, task_id, "done", ocpus=size[0], memory_gb=size[1])
        return 0
    ad_name = target["spec"]["ad_name"]
    while True:
        wait, snapshot = _sample_capacity(gateway, ad_name, writer)
        history.flush()
        if snapshot["status"] != "AVAILABLE" or snapshot["available_count"] == 0:
            time.sleep(_wait_seconds(wait, region=gateway.region))
            continue
        try:
            lifecycle, size, etag = _resize_target(gateway, target)
        except (ProviderError, gateway.oci.exceptions.RequestException) as exc:
            if isinstance(exc, ProviderError) and _fatal(exc):
                raise
            time.sleep(_wait_seconds(_retry_event("capacity_poll", exc), region=gateway.region))
            continue
        if lifecycle != "RUNNING":
            time.sleep(_wait_seconds(wait, region=gateway.region))
            continue
        if size == CAPACITY_TARGET:
            _write_resize_progress(path, task_id, "done", ocpus=size[0], memory_gb=size[1])
            return 0
        if not etag:
            raise SetupError("OCI 未提供实例版本，无法提交缩配")
        _write_resize_progress(path, task_id, "pending")
        try:
            response = gateway.resize_instance(target["instance_id"], etag)
        except ProviderError as exc:
            detail = _error_detail(exc)
            if _out_of_capacity(exc) or exc.status in {412, 429}:
                _write_resize_progress(path, task_id, "retry", error=detail)
                time.sleep(_wait_seconds(_retry_event("capacity_poll", exc), region=gateway.region))
                continue
            if _fatal(exc):
                _write_resize_progress(path, task_id, "paused", reason="rejected", error=detail)
                return 1
            progress = _write_resize_progress(path, task_id, "pending", error=detail)
        except Exception as exc:
            progress = _write_resize_progress(path, task_id, "pending", error=_error_detail(exc))
        else:
            progress = _write_resize_progress(path, task_id, "pending",
                                              work_request_id=response.headers.get("opc-work-request-id"))
        outcome = _verify_resize(gateway, target, path, progress)
        if outcome is not None:
            return outcome
        time.sleep(_wait_seconds(wait, region=gateway.region))


def _run_capacity(config_path: Path | None, watch: bool, resize_state: Path | None = None,
                  resize_instance_id: str | None = None) -> int:
    target = None
    if resize_state is not None:
        target = StateStore(resize_state).load()
        cfg = target["spec"]
        if (target["phase"] != "done" or target.get("ever_running") is not True or cfg.get("shape") != SHAPE
                or (cfg.get("ocpus"), cfg.get("memory_gb")) != ORIGINAL_SIZE):
            raise SetupError("缩配需要已完成的 4C24G A1 创建任务状态")
        if resize_instance_id is not None and target.get("instance_id") != resize_instance_id:
            raise SetupError("指定的实例 OCID 与旧机创建任务不匹配")
    else:
        if config_path is None and CONFIG_FILE.exists():
            config_path = CONFIG_FILE
        cfg = _read_config(config_path) if config_path is not None else {}
    profile = _config_text(cfg, "oci_profile", DEFAULT_PROFILE)
    region = _config_text(cfg, "region", DEFAULT_REGION).lower()
    ensure_local_dir()
    with ProcessLock(LOCAL_DIR / "capacity.lock"):
        gateway = OCIGateway(profile, region, check_subscription=True)
        if target and (cfg.get("tenancy_id") != gateway.tenancy_id or cfg.get("region") != gateway.region):
            raise SetupError("OCI 账号或区域与缩配任务不匹配")
        with (LOCAL_DIR / "capacity.csv").open("a", encoding="utf-8", newline="") as history:
            writer = csv.writer(history)
            if history.tell() == 0:
                writer.writerow(("checked_at", "oci_profile", "region", "availability_domain", "shape",
                                 "ocpus", "memory_gb", "status", "available_count", "error"))
            if target:
                return _watch_resize(gateway, target, history, writer)
            domains = gateway.availability_domains()
            while True:
                failed = False
                for ad_name in domains:
                    wait, result = _sample_capacity(gateway, ad_name, writer)
                    failed = failed or result["status"] == "QUERY_FAILED"
                    if wait.rate_limited:
                        break
                history.flush()
                if not watch:
                    return int(failed)
                time.sleep(_wait_seconds(wait, region=gateway.region))


def main(argv=None):
    _configure_console()
    parser = argparse.ArgumentParser(
        description="OCI A1 Provisioner 在选定区域创建一台 A1 或查询容量。run 提交创建请求。")
    parser.add_argument("command", choices=("prepare", "run", "status", "capacity"))
    parser.add_argument("--config", type=Path, help="prepare 或 capacity 读取的本机 JSON 配置")
    parser.add_argument("--size", choices=LAUNCH_SIZES, help="prepare 创建的规格，默认 4c24g")
    parser.add_argument("--log", action="store_true", help="追加建机日志，仅用于 run")
    parser.add_argument("--watch", action="store_true", help="按原重试频率持续查询，仅用于 capacity")
    parser.add_argument("--resize-state", type=Path, help="绑定已完成的创建任务，有容量时原地缩配并允许重启")
    parser.add_argument("--resize-instance-id", help="锁定旧机的 OCID，必须与 --resize-state 记录一致")
    args = parser.parse_args(argv)
    if args.size is not None and args.command != "prepare":
        parser.error("--size 仅在 prepare 时设置")
    if args.log and args.command != "run":
        parser.error("--log 仅用于 run")
    if args.resize_state is not None and (args.command != "capacity" or not args.watch or args.config is not None):
        parser.error("--resize-state 需要 capacity --watch，OCI 配置取自指定的创建任务")
    if args.resize_instance_id is not None and args.resize_state is None:
        parser.error("--resize-instance-id 需要 --resize-state")
    if args.command == "capacity":
        return _run_capacity(args.config, args.watch, args.resize_state, args.resize_instance_id)
    if args.watch:
        parser.error("--watch 仅用于 capacity")
    store = StateStore(STATE_FILE)
    if args.command == "status":
        if not STATE_FILE.exists():
            print("尚未准备任务。")
            return 0
        state = store.load()
        print(f"阶段：{state['phase']}；状态：{EVENTS.get(state.get('reason'), '无附加信息')}")
        if state.get("last_error"):
            print(f"最近错误：{_detail_text(state['last_error'])}")
        email_file = LOCAL_DIR / "email.json"
        if email_file.exists():
            try:
                email = json.loads(email_file.read_text(encoding="utf-8"))
                print("邮件通知：" + ("已提交" if email.get("sent") is True else "尚未提交"))
            except (OSError, ValueError, AttributeError):
                print("邮件通知：状态无法读取")
        print(f"区域：{state['spec'].get('region', '未知')}")
        return 0
    ensure_local_dir()
    with ProcessLock(LOCAL_DIR / "task.lock"):
        if args.command == "prepare":
            if STATE_FILE.exists():
                raise SetupError("已有任务状态；不会覆盖或重新初始化")
            cfg = load_config(args.config or CONFIG_FILE)
            cfg["ocpus"], cfg["memory_gb"] = LAUNCH_SIZES[args.size or "4c24g"]
            gateway = OCIGateway(cfg["oci_profile"], cfg["region"], check_subscription=True)
            task_id = str(uuid.uuid4())
            spec = gateway.prepare_spec(cfg, task_id)
            notifier = EmailNotifier(gateway, LOCAL_DIR / "email.json")
            notifier.configure(cfg["notification_topic_id"], cfg["notification_email"])
            store.save(new_state(spec, task_id))
            print("只读准备完成；尚未创建实例。")
            return 0
        state = store.load()
        spec = state["spec"]
        region = spec.get("region")
        gateway = OCIGateway(spec.get("oci_profile", DEFAULT_PROFILE), region)
        if spec.get("tenancy_id") != gateway.tenancy_id:
            raise SetupError("当前 OCI 账户与已准备任务不一致")
        size = _spec_size(spec)
        notifier = EmailNotifier(gateway, LOCAL_DIR / "email.json", size=size)
        log_path = LOCAL_DIR / "create.log" if args.log else None

        def record_event(kind, detail=None):
            _write_event(kind, detail, log_path=log_path)

        if log_path is not None:
            record_event("create_started")

        def on_running():
            current = store.load()
            if not current.get("ever_running", False):
                current["ever_running"] = True
                store.save(current)
            if size == ORIGINAL_SIZE:
                notifier.publish(task_id=current["task_id"])
        def on_terminated():
            current = store.load()
            reason = ("实例运行后已终止" if current.get("ever_running", False)
                      else "已受理的实例在运行前终止")
            notifier.publish_failure(current["task_id"], reason)
        gateway.on_running = on_running
        gateway.on_terminated = on_terminated
        engine = Engine(store, gateway)
        with KeepAwake():
            if state["phase"] == "ready" or (state["phase"] == "halted" and state.get("reason") == "instance_failed"):
                while True:
                    try:
                        notifier.verify()
                        break
                    except SetupError as exc:
                        record_event("email_preflight_failed", _error_detail(exc))
                        raise
                    except ProviderError as exc:
                        if _fatal(exc):
                            record_event("email_preflight_failed", _error_detail(exc))
                            raise
                        record_event("email_preflight_retry", _error_detail(exc))
                        time.sleep(_retry_event("email_preflight_retry", exc).delay)
                    except Exception as exc:
                        record_event("email_preflight_retry", _error_detail(exc))
                        time.sleep(180)
            while True:
                state = store.load()
                if state["phase"] == "created":
                    notifier.capture_capacity(state["spec"], state["task_id"])
                if state["phase"] == "halted" and state.get("reason") == "instance_failed" and state.get("instance_id"):
                    notifier.capture_capacity(state["spec"], state["task_id"])
                    while True:
                        try:
                            notifier.publish_failure(state["task_id"], "已受理的实例未通过检查")
                            break
                        except Exception as exc:
                            record_event("email_retry", _error_detail(exc))
                            time.sleep(_retry_event("email_retry", exc, default_delay=300).delay)
                event = engine.step()
                state = store.load()
                record_event(event.kind, state.get("last_error"))
                if state["phase"] == "done" and state.get("reason") in {"ssh_ok", "ssh_failed"}:
                    while True:
                        try:
                            notifier.publish(state["reason"], task_id=state["task_id"])
                            record_event("running_notice_submitted")
                            break
                        except Exception as exc:
                            record_event("email_retry", _error_detail(exc))
                            time.sleep(_retry_event("email_retry", exc, default_delay=300).delay)
                    return 0 if state["reason"] == "ssh_ok" else 1
                if event.kind in {"done", "halted", "existing_instance", "service_rejected",
                                  "preflight_failed", "reconcile_failed", "multiple_task_instances",
                                  "token_expired_or_clock_changed", "token_invalidated", "invalid_request_time",
                                  "instance_failed", "instance_check_failed", "failed_recovery_unverified",
                                  "instance_start_unverified"}:
                    if event.kind != "done":
                        reason = EVENTS.get(state.get("reason") or event.kind, "任务已暂停")
                        while True:
                            try:
                                notifier.publish_failure(state["task_id"], reason, state.get("last_error"))
                                record_event("result_notice_submitted")
                                break
                            except Exception as exc:
                                record_event("email_retry", _error_detail(exc))
                                time.sleep(_retry_event("email_retry", exc, default_delay=300).delay)
                    return 0 if event.kind == "done" else 1
                if event.delay:
                    time.sleep(_wait_seconds(event, region=region))


if __name__ == "__main__":
    if os.name == "nt":
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")
    try:
        sys.exit(main())
    except (SetupError, StateError) as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
    except ProviderError as exc:
        code = exc.code if re.fullmatch(r"[A-Za-z0-9_]{1,80}", exc.code) else "UnknownServiceError"
        status = exc.status if isinstance(exc.status, int) and 100 <= exc.status <= 599 else "未知"
        print(f"OCI 只读检查失败（HTTP {status}，{code}）。", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("任务已停止；原有状态已保留。", file=sys.stderr)
        sys.exit(130)
    except Exception:
        print("任务异常停止；原有状态已保留，请勿删除状态文件。", file=sys.stderr)
        sys.exit(1)
