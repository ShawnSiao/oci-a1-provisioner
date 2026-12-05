"""Provision or reuse a small, explicitly approved public OCI network."""
from __future__ import annotations

import hashlib
import ipaddress
import uuid
from datetime import datetime, timedelta, timezone

from oci_a1 import SetupError


TAG = "oci_a1_network"
VCN_CIDR = "10.42.0.0/16"
SUBNET_CIDR = "10.42.0.0/24"


class NetworkPending(SetupError):
    """The next step needs the resource's available lifecycle state."""


def ssh_source(value):
    try:
        net = ipaddress.IPv4Network(value)
    except (TypeError, ValueError) as exc:
        raise SetupError("SSH 来源需要明确的 IPv4 /32") from exc
    if net.prefixlen != 32:
        raise SetupError("SSH 来源需要明确的 IPv4 /32")
    return str(net)


def public_subnets(gateway, compartment, source=None):
    for subnet in gateway._pages(gateway.network.list_subnets, compartment):
        try:
            allowed = gateway._validate_subnet(subnet)
        except SetupError:
            continue
        if source is None or source == allowed:
            yield subnet, allowed


def _check_subnet(gateway, subnet_id, source):
    subnet = gateway._call(gateway.network.get_subnet, subnet_id).data
    if gateway._validate_subnet(subnet) != source:
        raise SetupError("子网的 SSH 来源与任务不一致")
    return subnet


def _network_key(spec):
    fields = (spec["tenancy_id"], spec["region"], spec["compartment_id"], spec["ssh_source_cidr"])
    return hashlib.sha256("|".join(fields).encode()).hexdigest()[:20]


def provision_network(gateway, spec, record, persist):
    """Advance a tagged network build. Look up before recovering a create."""
    if spec["subnet_id"]:
        return _check_subnet(gateway, spec["subnet_id"], spec["ssh_source_cidr"]).id

    key = _network_key(spec)
    compartment = spec["compartment_id"]
    sdk = gateway.oci.core.models
    n = gateway.network
    names = f"oci-a1-{key[:8]}"
    tags = {TAG: key}

    def resource(kind, list_method, get_method, create_method, model, *, parent=None, **fields):
        options = {"compartment_id": compartment}
        if parent is not None:
            options["vcn_id"] = parent
        pending = record.get(kind, {})
        if pending.get("id"):
            current = gateway._call(get_method, pending["id"]).data
            if current.compartment_id != compartment or (current.freeform_tags or {}).get(TAG) != key:
                raise SetupError("已有网络资源与已确认任务不匹配")
        else:
            matches = [item for item in gateway._pages(list_method, **options)
                       if (item.freeform_tags or {}).get(TAG) == key and item.lifecycle_state != "TERMINATED"]
            if len(matches) > 1:
                raise SetupError("找到重复的任务网络资源")
            if matches:
                current = matches[0]
            else:
                now = datetime.now(timezone.utc)
                started = pending.get("started_at")
                if started and now - datetime.fromisoformat(started) >= timedelta(hours=23):
                    raise SetupError("网络创建结果无法核对，重试令牌已临近失效")
                if not started:
                    record[kind] = {"started_at": now.isoformat()}
                    persist(record)
                values = {**options, **fields, "display_name": f"{names}-{kind}", "freeform_tags": tags}
                token = str(uuid.uuid5(uuid.NAMESPACE_URL, f"oci-a1:{key}:{kind}"))
                current = gateway._call(create_method, model(**values), opc_retry_token=token).data
            record[kind] = {**record.get(kind, {}), "id": current.id}
            persist(record)
        if current.lifecycle_state in {"TERMINATING", "TERMINATED", "FAILED"}:
            raise SetupError("任务网络资源已被终止或创建失败")
        if current.lifecycle_state != "AVAILABLE":
            raise NetworkPending("等待任务网络资源就绪")
        return current

    vcn = resource("vcn", n.list_vcns, n.get_vcn, n.create_vcn, sdk.CreateVcnDetails, cidr_blocks=[VCN_CIDR])
    gateway_id = resource("igw", n.list_internet_gateways, n.get_internet_gateway,
                          n.create_internet_gateway, sdk.CreateInternetGatewayDetails, parent=vcn.id,
                          is_enabled=True).id
    route = resource("route", n.list_route_tables, n.get_route_table, n.create_route_table, sdk.CreateRouteTableDetails,
                     parent=vcn.id, route_rules=[sdk.RouteRule(destination="0.0.0.0/0", destination_type="CIDR_BLOCK",
                                                           network_entity_id=gateway_id)])
    security = resource(
        "ssh", n.list_security_lists, n.get_security_list, n.create_security_list, sdk.CreateSecurityListDetails,
        parent=vcn.id, ingress_security_rules=[
            sdk.IngressSecurityRule(protocol="6", source=spec["ssh_source_cidr"], source_type="CIDR_BLOCK",
                                    is_stateless=False, tcp_options=sdk.TcpOptions(destination_port_range=
                                        sdk.PortRange(min=22, max=22)))],
        egress_security_rules=[sdk.EgressSecurityRule(protocol="all", destination="0.0.0.0/0",
                                                      destination_type="CIDR_BLOCK", is_stateless=False)],
    )
    subnet = resource("subnet", n.list_subnets, n.get_subnet, n.create_subnet, sdk.CreateSubnetDetails, parent=vcn.id,
                      cidr_block=SUBNET_CIDR, route_table_id=route.id, security_list_ids=[security.id],
                      prohibit_public_ip_on_vnic=False, prohibit_internet_ingress=False)
    return _check_subnet(gateway, subnet.id, spec["ssh_source_cidr"]).id
