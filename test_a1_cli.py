import base64
import csv
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

import oci

import a1_billing as billing
import a1_cli as cli
import a1_network as network
from a1_core import StateStore
from oci_a1 import SHAPE, SetupError


UTC = timezone.utc
OBSERVED = datetime(2026, 12, 5, 2, 0, tzinfo=UTC)
SAFE_SOURCE = "192.0.2.14/32"


def fake_gateway():
    g = Mock(region="ap-example-1", profile="fixture", tenancy_id="test-tenant", oci=oci)
    g._call.side_effect = lambda method, *args, **kwargs: method(*args, **kwargs)
    g.availability_domains.return_value = ["test:AP-EXAMPLE-1-AD-1", "test:AP-EXAMPLE-1-AD-2"]
    g.capacity_snapshot.return_value = {"status": "AVAILABLE", "available_count": None}
    return g


class Workbench(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.g = fake_gateway()
        self.session = cli.Session(self.g, self.g.region, [])
        self.stream = io.StringIO()
        self.output = cli.Output(True)
        self.enterContext(redirect_stdout(self.stream))

    def rows(self):
        return [json.loads(line) for line in self.stream.getvalue().splitlines()]

    def create(self):
        plan = {
            "task_id": "a" * 32, "operation": "create", "billing_tier": "free", "notification": None,
            "spec": {
                "region": self.g.region, "oci_profile": self.g.profile, "tenancy_id": self.g.tenancy_id,
                "task_id": "a" * 32, "domain_candidates": self.g.availability_domains.return_value,
                "ocpus": 2, "memory_gb": 12, "subnet_id": "fixture-subnet", "shape": SHAPE,
            },
        }
        return cli.put_plan(self.root, plan), plan

    def args(self, args):
        return cli.build_parser().parse_args(args)


class CapacityTests(Workbench):
    def test_default_queries_all_domains_and_both_sizes_and_preserves_missing_count(self):
        self.g.capacity_snapshot.side_effect = [
            {"status": "AVAILABLE", "available_count": None},
            {"status": "OUT_OF_HOST_CAPACITY", "available_count": 0},
            {"status": "AVAILABLE", "available_count": 0},
            {"status": "QUERY_FAILED", "available_count": None},
        ]
        with patch.object(cli, "datetime") as mocked:
            mocked.now.return_value = OBSERVED
            status = cli.capacity(self.root, self.session, self.args(["capacity"]), self.output)
        self.assertEqual(status, 1)
        self.assertEqual([x.kwargs["size"] for x in self.g.capacity_snapshot.call_args_list],
                         [(2, 12), (4, 24), (2, 12), (4, 24)])
        with (self.root / "capacity-samples.csv").open(encoding="utf-8", newline="") as stream:
            data = list(csv.DictReader(stream))
        self.assertEqual(data[0]["checked_at"], "2026-12-05 10:00:00")
        self.assertEqual(data[0]["available_count"], "")
        result = self.rows()[-1]["result"]
        self.assertEqual((result["available"], result["failed"]), (1, 1))
        summary = Path(self.rows()[-1]["paths"]["summary"]).read_text(encoding="utf-8")
        self.assertIn("北京时间", summary)
        self.assertIn("查询失败", summary)
        self.assertNotIn("OUT_OF_HOST_CAPACITY", summary)


class CreateTests(Workbench):
    def test_eligible_default_prepares_bootstrap_only_when_subnet_missing(self):
        public = self.root / "key.pub"
        algorithm = b"ssh-ed25519"
        blob = len(algorithm).to_bytes(4, "big") + algorithm + bytes(32)
        public.write_text("ssh-ed25519 " + base64.b64encode(blob).decode(), encoding="utf-8")
        self.g._pages.return_value = []
        self.g._image_id.return_value = "platform-image"
        self.g._pages.side_effect = lambda method, *a, **kw: [NS(
            shape=SHAPE, ocpu_options=NS(min=1, max=80),
            memory_options=NS(min_in_g_bs=1, max_in_g_bs=1024, min_per_ocpu_in_gbs=1, max_per_ocpu_in_gbs=64),
        )] if method is self.g.compute.list_shapes else []
        plan = cli.create_plan(self.session, {"ssh_public_key_file": str(public),
                                              "ssh_source_cidr": SAFE_SOURCE}, cli.CAPACITY_TARGET)
        spec = plan["spec"]
        self.assertEqual((spec["ocpus"], spec["memory_gb"]), (2, 12))
        self.assertIsNone(spec["subnet_id"])
        self.assertEqual((spec["boot_gb"], spec["boot_vpus"]), (50, 10))
        self.assertNotIn("ssh_private_key_file", spec)
        self.g.network.create_vcn.assert_not_called()
        self.g.launch.assert_not_called()

    def test_rejects_non_home_and_larger_free_defaults(self):
        with self.assertRaisesRegex(cli.NeedsInput, "主区域"):
            cli.create_plan(cli.Session(self.g, "ap-other-1", []), {}, cli.CAPACITY_TARGET)
        with self.assertRaisesRegex(cli.NeedsInput, "31 天"):
            cli.create_plan(self.session, {}, (4, 24))
        self.g.launch.assert_not_called()

    def test_rechecks_billing_before_any_network_or_launch(self):
        directory, plan = self.create()
        with patch.object(cli, "budget_check", side_effect=billing.BillingError("缺少未入账用量依据")), \
             patch.object(cli.network, "provision_network") as provision:
            code = cli.run_create(self.root, directory, plan, self.session,
                                  self.args(["run", "--task-id", plan["task_id"]]), {}, self.output)
        self.assertEqual(code, 2)
        self.assertEqual(self.rows()[-1]["status"], "billing_blocked")
        provision.assert_not_called()
        self.g.launch.assert_not_called()

    def test_lost_launch_response_is_reconciled_without_a_second_instance(self):
        directory, plan = self.create()
        args = self.args(["run", "--task-id", plan["task_id"]])
        self.g.launch.side_effect = TimeoutError()
        self.g.find_conflicts.return_value = []
        self.g.find_task_instances.return_value = ["the-original-instance"]
        self.g.observe.return_value = "ssh_unverified"
        with patch.object(cli.network, "provision_network", return_value="fixture-subnet"), \
             patch.object(cli, "budget_check", return_value={"allowed": True}):
            self.assertEqual(cli.run_create(self.root, directory, plan, self.session, args, {}, self.output), 0)
            pending = StateStore(directory / "launch.json").load()
            self.assertEqual(pending["phase"], "pending")
            self.assertEqual(cli.run_create(self.root, directory, plan, self.session, args, {}, self.output), 0)
            self.assertEqual(cli.run_create(self.root, directory, plan, self.session, args, {}, self.output), 0)
        self.g.launch.assert_called_once()
        self.assertEqual(self.rows()[-1]["result"]["reason"], "ssh_unverified")
        attempts_path = Path(self.rows()[-1]["paths"]["attempts"])
        attempts = [json.loads(line) for line in attempts_path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([row["status"] for row in attempts], ["unknown_result", "created", "done"])
        self.assertEqual(attempts[0]["result"]["error"]["type"], "TimeoutError")
        self.assertEqual(datetime.fromisoformat(attempts[0]["checked_at"]).utcoffset(), timedelta(hours=8))
        self.assertEqual(cli.main(["status", "--data-dir", str(self.root), "--task-id", plan["task_id"], "--json"]), 0)
        self.assertEqual(self.rows()[-1]["paths"]["attempts"], str(attempts_path))

    def test_pending_sibling_prevents_second_unsettled_launch(self):
        first, plan = self.create()
        other = {**plan, "task_id": "b" * 32}
        second = cli.put_plan(self.root, other)
        with patch.object(cli, "budget_check", return_value={"allowed": True}), \
             patch.object(cli.network, "provision_network", return_value="fixture-subnet"):
            self.g.find_conflicts.return_value = []
            self.g.launch.side_effect = TimeoutError()
            cli.run_create(self.root, first, plan, self.session,
                           self.args(["run", "--task-id", plan["task_id"]]), {}, self.output)
            self.assertTrue(cli.sibling_creation_pending(second, self.g.tenancy_id))
            cli.run_create(self.root, second, other, self.session,
                           self.args(["run", "--task-id", other["task_id"]]), {}, self.output)
        self.g.launch.assert_called_once()


class ResizeTests(Workbench):
    def test_existing_console_instance_uses_approved_id_and_current_etag(self):
        vm = NS(id="ocid1.instance.fixture", display_name="existing", shape=SHAPE,
                shape_config=NS(ocpus=4, memory_in_gbs=24), lifecycle_state="RUNNING",
                compartment_id="compartment", availability_domain="thread:AD-1",
                image_id="image", freeform_tags={})
        self.g.compute.get_instance.return_value = NS(data=vm, headers={"etag": "observed-version"})
        self.g.resize_instance.return_value = NS(headers={"opc-work-request-id": "accepted-work"})
        with patch.object(cli, "compatible", return_value=True):
            plan = cli.resize_plan(self.session, vm.id, (2, 12))
        self.g.resize_instance.assert_not_called()
        directory = cli.put_plan(self.root, plan)
        args = self.args(["run", "--task-id", plan["task_id"]])
        self.assertEqual(cli.run_resize(directory, plan, self.session, args, self.output), 0)
        self.g.resize_instance.assert_called_once_with(vm.id, "observed-version", (2, 12))
        vm.shape_config = NS(ocpus=2, memory_in_gbs=12)
        self.g.work.get_work_request.return_value = NS(data=NS(status="SUCCEEDED"))
        self.assertEqual(cli.run_resize(directory, plan, self.session, args, self.output), 0)
        self.assertEqual(self.rows()[-1]["status"], "done")

    def test_resize_guard_blocks_wrong_identity(self):
        plan = {"task_id": "b" * 32, "operation": "resize", "instance_id": "ocid1.instance.approved",
                "spec": {"compartment_id": "compartment", "ad_name": "AD-1"}, "require_task_tag": False,
                "original_size": (4, 24), "target_size": (2, 12)}
        mismatch = NS(id="ocid1.instance.different", shape=SHAPE,
                      compartment_id="compartment", availability_domain="AD-1")
        self.g.compute.get_instance.return_value = NS(data=mismatch, headers={"etag": "version"})
        with self.assertRaises(SetupError):
            cli.run_resize(cli.put_plan(self.root, plan), plan, self.session,
                           self.args(["run", "--task-id", plan["task_id"]]), self.output)
        self.g.resize_instance.assert_not_called()


class BillingTests(unittest.TestCase):
    def test_inventory_counts_containers_in_every_compartment_and_retained_storage(self):
        g = fake_gateway()
        g.config = {}
        compute, containers, storage, identity = Mock(), Mock(), Mock(), Mock()

        def pages(method, *args, **kwargs):
            if method is identity.list_availability_domains:
                return [NS(name="ad1"), NS(name="ad2")]
            if method is storage.list_boot_volumes:
                return [NS(id="retained-boot", lifecycle_state="AVAILABLE", size_in_gbs=50)]
            return []

        g._pages.side_effect = pages
        containers.list_container_instances.side_effect = lambda **kw: NS(
            data=NS(items=[NS(shape="CI.Standard.A1.Flex", lifecycle_state="ACTIVE",
                              shape_config=NS(ocpus=1, memory_in_gbs=6), time_created=OBSERVED)]),
            headers={},
        )
        regions = [NS(status="READY", region_name=g.region, is_home_region=True)]
        with patch.object(oci.core, "ComputeClient", return_value=compute), \
             patch.object(oci.container_instances, "ContainerInstanceClient", return_value=containers), \
             patch.object(oci.core, "BlockstorageClient", return_value=storage), \
             patch.object(oci.identity, "IdentityClient", return_value=identity):
            resources, boot = billing.usage_inventory(g, regions, ["root", "child"])
        self.assertEqual(len(resources), 2)
        self.assertEqual(boot, 50)
        self.assertEqual([call.kwargs["compartment_id"] for call in containers.list_container_instances.call_args_list],
                         ["root", "child"])

    def test_utc_window_and_tier_limits_and_already_used_allowance(self):
        self.assertEqual(billing.month_bounds(OBSERVED)[2].day, 3)
        evidence = billing.Evidence(OBSERVED, "month_upper_bound", billing.Usage())
        extra = billing.Usage.of(4, 24)
        free = billing.forecast(OBSERVED, [], 0, extra, evidence, billing.Usage(), "free", add_boot=50)
        paid = billing.forecast(OBSERVED, [], 0, extra, evidence, billing.Usage(), "payg", add_boot=50)
        self.assertFalse(free["allowed"])
        self.assertTrue(paid["allowed"])
        self.assertEqual(paid["full_31_day_upper_bound"], {"ocpu_hours": 2976.0, "gb_hours": 17856.0})
        already_used = billing.Evidence(OBSERVED, "month_upper_bound", billing.Usage.of(1200, 7200))
        self.assertFalse(billing.forecast(OBSERVED, [], 0, extra, already_used, billing.Usage(),
                                          "payg", add_boot=50)["allowed"])

    def test_delayed_usage_and_retained_volume_are_counted(self):
        allocation = billing.Allocation(billing.Usage.of(2, 12), OBSERVED - timedelta(days=2))
        evidence = billing.Evidence(OBSERVED, "unmetered_extra", billing.Usage.of(25, 150))
        cap = billing.forecast(OBSERVED, [allocation], 170, billing.Usage.of(2, 12),
                               evidence, billing.Usage.of(70, 420), "payg", add_boot=50)
        self.assertEqual(cap["boot_and_block_gb"], 220)
        self.assertEqual(cap["month_to_date_upper_bound"]["ocpu_hours"], 191.0)
        self.assertFalse(cap["allowed"])

    def test_missing_and_stale_billing_evidence_is_not_zero(self):
        with self.assertRaises(billing.BillingError):
            billing.Evidence.load(None, OBSERVED)
        raw = {"as_of": (OBSERVED - timedelta(days=3)).isoformat(), "kind": "unmetered_extra",
               "ocpu_hours": 0, "gb_hours": 0}
        with self.assertRaises(billing.BillingError):
            billing.Evidence.load(raw, OBSERVED)


class NetworkTests(unittest.TestCase):
    def test_lost_create_response_resumes_tagged_resources_in_order(self):
        g = fake_gateway()
        resources = {}
        record = {}
        writes = []
        saves = []
        spec = {"subnet_id": None, "tenancy_id": g.tenancy_id, "region": g.region,
                "compartment_id": "test-compartment", "ssh_source_cidr": SAFE_SOURCE}

        def pages(method, **kwargs):
            return list(resources.get(method._mock_name.removeprefix("list_"), {}).values())

        g._pages.side_effect = pages

        def request(method, *args, **kwargs):
            name = method._mock_name
            if name.startswith("get_"):
                return NS(data=next((row for objects in resources.values() for row in objects.values()
                                     if row.id == args[0])))
            details = args[0]
            writes.append((name, details, kwargs["opc_retry_token"]))
            plurals = {"security_list": "security_lists", "internet_gateway": "internet_gateways",
                       "vcn": "vcns", "subnet": "subnets", "route_table": "route_tables"}
            group = resources.setdefault(plurals[name.removeprefix("create_")], {})
            res = NS(id=f"fixture-{name}", compartment_id=details.compartment_id,
                     freeform_tags=details.freeform_tags, lifecycle_state="AVAILABLE")
            group[res.id] = res
            if name == "create_vcn":
                raise TimeoutError("reply lost")
            return NS(data=res)

        g._call.side_effect = request
        g._validate_subnet.return_value = SAFE_SOURCE
        with self.assertRaises(TimeoutError):
            network.provision_network(g, spec, record, lambda state: saves.append(dict(state)))
        result = network.provision_network(g, spec, record, lambda state: saves.append(dict(state)))
        self.assertEqual(result, "fixture-create_subnet")
        self.assertEqual([name for name, _, _ in writes], ["create_vcn", "create_internet_gateway",
                                                         "create_route_table", "create_security_list", "create_subnet"])
        self.assertTrue(all(token for _, _, token in writes))
        self.assertIn("started_at", saves[0]["vcn"])
        security_list = next(details for name, details, _ in writes if name == "create_security_list")
        self.assertEqual(security_list.ingress_security_rules[0].source, SAFE_SOURCE)
        self.assertEqual(security_list.ingress_security_rules[0].tcp_options.destination_port_range.min, 22)


if __name__ == "__main__":
    unittest.main()
