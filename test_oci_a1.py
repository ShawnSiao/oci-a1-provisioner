import csv
import json
import io
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

import oci
import oci_a1

from a1_core import Engine, Event, ProviderError, StateStore, _retry_event, new_state
from oci_a1 import (OCIGateway, ProcessLock, SetupError, TASK_TAG, _current_sid,
                    _restrict_to_current_user, load_config, verify_ssh_pair)


def fake_gateway():
    gateway = OCIGateway.__new__(OCIGateway)
    gateway.oci = oci
    gateway.no_retry = oci.retry.NoneRetryStrategy()
    gateway.tenancy_id = "fake-tenancy"
    gateway.compute = Mock()
    gateway.network = Mock()
    gateway.storage = Mock()
    gateway.identity = Mock()
    gateway.work = Mock()
    return gateway


def launch_spec():
    return {
        "region": "ap-tokyo-1", "tenancy_id": "fake-tenancy", "compartment_id": "fake-compartment",
        "ad_name": "example:AP-TOKYO-1-AD-1", "subnet_id": "fake-subnet", "image_id": "fake-image",
        "ssh_public_key": "ssh-ed25519 fake-public-key", "ssh_private_key_file": "fake-key-path",
        "ssh_identity_file": "fake-key-path",
        "display_name": "tokyo-a1", "task_id": "fake-task", "shape": "VM.Standard.A1.Flex",
        "ocpus": 4, "memory_gb": 24, "boot_gb": 50,
    }


class RetryWaitTests(unittest.TestCase):
    def test_shorter_capacity_wait_applies_only_inside_the_beijing_window(self):
        event = Event("out_of_capacity", 180)
        cases = {(18, 59): (180, 300), (19, 0): (120, 180), (19, 57): (120, 300),
                 (19, 58): (180, 300), (20, 0): (180, 300)}
        for (hour, minute), (shortest, longest) in cases.items():
            now = datetime(2026, 11, 29, hour, minute, tzinfo=timezone.utc)
            with self.subTest(now=now):
                with patch.object(oci_a1.random, "randint", side_effect=lambda lower, upper: lower):
                    self.assertEqual(oci_a1._wait_seconds(event, now), shortest)
                with patch.object(oci_a1.random, "randint", side_effect=lambda lower, upper: upper):
                    self.assertEqual(oci_a1._wait_seconds(event, now), longest)

    def test_rate_limit_uses_explicit_wait_without_adding_jitter(self):
        now = datetime(2026, 11, 29, 19, 30, tzinfo=timezone.utc)
        with patch.object(oci_a1.random, "randint", side_effect=lambda lower, upper: upper):
            for header_seconds, expected in ((0, 120), (30, 120), (900, 900)):
                with self.subTest(header_seconds=header_seconds):
                    limited = _retry_event("unknown_result", ProviderError(429, retry_after=header_seconds))
                    self.assertEqual(oci_a1._wait_seconds(limited, now), expected)
            self.assertEqual(oci_a1._wait_seconds(Event("unknown_result", 180), now), 300)
            self.assertEqual(oci_a1._wait_seconds(Event("instance_starting", 20), now), 20)

    def test_non_tokyo_region_keeps_normal_wait_inside_tokyo_window(self):
        now = datetime(2026, 11, 29, 19, 30, tzinfo=timezone.utc)
        with patch.object(oci_a1.random, "randint", side_effect=lambda lower, upper: lower):
            self.assertEqual(oci_a1._wait_seconds(Event("out_of_capacity", 180), now, region="ap-osaka-1"), 180)

    def test_capacity_poll_uses_the_same_wait_as_the_original_retry(self):
        now = datetime(2026, 11, 29, 19, 30, tzinfo=timezone.utc)
        with patch.object(oci_a1.random, "randint", side_effect=lambda lower, upper: lower):
            self.assertEqual(oci_a1._wait_seconds(Event("capacity_poll", 180), now), 120)
            self.assertEqual(oci_a1._wait_seconds(Event("capacity_poll", 180), now, region="ap-osaka-1"), 180)


class CapacityCommandTests(unittest.TestCase):
    def test_capacity_only_queries_the_small_size_and_writes_history_without_launch_state(self):
        gateway = fake_gateway()
        gateway.region, gateway.profile = "ap-tokyo-1", "TOKYO"
        domain = launch_spec()["ad_name"]
        gateway.identity.list_availability_domains.return_value = NS(data=[NS(name=domain)], headers={})
        gateway.compute.create_compute_capacity_report.return_value = NS(data=NS(shape_availabilities=[
            NS(instance_shape=oci_a1.SHAPE, instance_shape_config=NS(ocpus=2, memory_in_gbs=12),
               availability_status="AVAILABLE", available_count=3),
        ]))
        with tempfile.TemporaryDirectory(prefix="oci-a1-capacity-") as tmp:
            root = Path(tmp)
            config = root / "capacity-input.json"
            config.write_text(json.dumps({"region": "AP-TOKYO-1", "oci_profile": "TOKYO"}), encoding="utf-8")
            with patch.object(oci_a1, "LOCAL_DIR", root), patch.object(oci_a1, "ensure_local_dir"), \
                    patch.object(oci_a1, "OCIGateway", return_value=gateway) as gateway_factory, \
                    patch.object(oci_a1, "StateStore") as state_store, patch("sys.stdout", new=io.StringIO()):
                self.assertEqual(oci_a1.main(["capacity", "--config", str(config)]), 0)
            state_store.assert_not_called()
            gateway_factory.assert_called_once_with("TOKYO", "ap-tokyo-1", check_subscription=True)
            with (root / "capacity.csv").open(encoding="utf-8", newline="") as log:
                rows = list(csv.DictReader(log))
        self.assertEqual([(row["ocpus"], row["memory_gb"], row["status"], row["available_count"]) for row in rows],
                         [("2", "12", "AVAILABLE", "3")])
        report = gateway.compute.create_compute_capacity_report
        report.assert_called_once()
        details = report.call_args.args[0]
        self.assertEqual(details.availability_domain, domain)
        self.assertEqual([(shape.instance_shape_config.ocpus, shape.instance_shape_config.memory_in_gbs)
                          for shape in details.shape_availabilities], [(2, 12)])
        gateway.compute.launch_instance.assert_not_called()
        gateway.compute.update_instance.assert_not_called()

    def test_watch_records_rate_limit_and_waits_before_retrying(self):
        gateway = fake_gateway()
        gateway.region, gateway.profile = "ap-tokyo-1", "TOKYO"
        gateway.identity.list_availability_domains.return_value = NS(
            data=[NS(name=launch_spec()["ad_name"]), NS(name="example:AP-TOKYO-1-AD-2")], headers={})
        gateway.compute.create_compute_capacity_report.side_effect = oci.exceptions.ServiceError(
            429, "TooManyRequests", {"retry-after": "540"}, "rate limited")
        with tempfile.TemporaryDirectory(prefix="oci-a1-capacity-") as tmp:
            root = Path(tmp)
            with patch.object(oci_a1, "LOCAL_DIR", root), patch.object(oci_a1, "ensure_local_dir"), \
                    patch.object(oci_a1, "CONFIG_FILE", root / "config.json"), \
                    patch.object(oci_a1, "OCIGateway", return_value=gateway), \
                    patch.object(oci_a1.time, "sleep", side_effect=KeyboardInterrupt) as sleep, \
                    patch("sys.stdout", new=io.StringIO()):
                with self.assertRaises(KeyboardInterrupt):
                    oci_a1.main(["capacity", "--watch"])
            sleep.assert_called_once_with(540)
            with (root / "capacity.csv").open(encoding="utf-8", newline="") as log:
                rows = list(csv.DictReader(log))
        gateway.compute.create_compute_capacity_report.assert_called_once()
        self.assertEqual([(row["status"], row["available_count"]) for row in rows],
                         [("QUERY_FAILED", "")])


class ResizeCommandTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="oci-a1-resize-")))
        self.state_path = self.root / "saved-launch.json"
        self.progress_path = self.root / "resize.jsonl"
        self.spec = launch_spec()
        state = new_state(self.spec, self.spec["task_id"])
        state.update(phase="done", instance_id="fake-instance", ever_running=True)
        StateStore(self.state_path).save(state)
        self.gateway = fake_gateway()
        self.gateway.region, self.gateway.profile = self.spec["region"], "TOKYO"
        self.gateway.compute.get_instance.return_value = self.instance_response(oci_a1.ORIGINAL_SIZE)
        self.gateway.compute.create_compute_capacity_report.return_value = NS(data=NS(shape_availabilities=[
            NS(instance_shape=oci_a1.SHAPE, instance_shape_config=NS(ocpus=2, memory_in_gbs=12),
               availability_status="AVAILABLE", available_count=None),
        ]))
        self.enterContext(patch.object(oci_a1, "LOCAL_DIR", self.root))
        self.enterContext(patch.object(oci_a1, "ensure_local_dir"))
        self.enterContext(patch.object(oci_a1, "OCIGateway", return_value=self.gateway))
        self.enterContext(patch("sys.stdout", new=io.StringIO()))
        self.sleep = self.enterContext(patch.object(oci_a1.time, "sleep"))
        self.args = ["capacity", "--watch", "--resize-state", str(self.state_path)]

    def instance_response(self, size, *, lifecycle="RUNNING", task_id="fake-task"):
        return NS(headers={"etag": "current-version"}, data=NS(
            id="fake-instance", shape=oci_a1.SHAPE, compartment_id=self.spec["compartment_id"],
            availability_domain=self.spec["ad_name"], lifecycle_state=lifecycle,
            freeform_tags={TASK_TAG: task_id}, shape_config=NS(ocpus=size[0], memory_in_gbs=size[1])))

    def test_available_without_count_updates_only_the_bound_instance_and_verifies_running(self):
        old = self.instance_response(oci_a1.ORIGINAL_SIZE)
        self.gateway.compute.get_instance.side_effect = [
            old, old, self.instance_response(oci_a1.CAPACITY_TARGET, lifecycle="STARTING"),
            self.instance_response(oci_a1.CAPACITY_TARGET),
        ]
        update = self.gateway.compute.update_instance
        update.return_value = NS(headers={"opc-work-request-id": "fake-work"})
        self.gateway.work.get_work_request.side_effect = [
            NS(data=NS(status="IN_PROGRESS")), NS(data=NS(status="SUCCEEDED")),
        ]
        original_state = self.state_path.read_bytes()
        self.assertEqual(oci_a1.main(self.args), 0)
        self.assertEqual(oci_a1.main(self.args), 0)
        update.assert_called_once()
        instance_id, details = update.call_args.args
        self.assertEqual(instance_id, "fake-instance")
        self.assertEqual(update.call_args.kwargs["if_match"], "current-version")
        fields = {key: value for key, value in oci.util.to_dict(details).items() if value is not None}
        fields["shape_config"] = {key: value for key, value in fields["shape_config"].items() if value is not None}
        self.assertEqual(fields, {"shape_config": {"ocpus": 2, "memory_in_gbs": 12},
                                  "update_operation_constraint": "ALLOW_DOWNTIME"})
        self.assertEqual(self.state_path.read_bytes(), original_state)
        self.gateway.compute.launch_instance.assert_not_called()
        self.gateway.compute.terminate_instance.assert_not_called()

    def test_lost_update_response_resumes_read_only_verification(self):
        self.gateway.compute.update_instance.side_effect = TimeoutError("response lost")
        self.sleep.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            oci_a1.main(self.args)
        self.assertEqual(oci_a1._read_resize_progress(self.progress_path, "fake-task")["phase"], "pending")
        self.gateway.compute.get_instance.return_value = self.instance_response(oci_a1.CAPACITY_TARGET)
        self.assertEqual(oci_a1.main(self.args), 0)
        self.gateway.compute.update_instance.assert_called_once()

    def test_explicit_capacity_rejection_returns_to_monitoring(self):
        old = self.instance_response(oci_a1.ORIGINAL_SIZE)
        self.gateway.compute.get_instance.side_effect = [
            old, old, old, self.instance_response(oci_a1.CAPACITY_TARGET),
        ]
        self.gateway.compute.update_instance.side_effect = [
            oci.exceptions.ServiceError(500, "InternalError", {}, "Out of host capacity"),
            NS(headers={}),
        ]
        self.assertEqual(oci_a1.main(self.args), 0)
        self.assertEqual(self.gateway.compute.create_compute_capacity_report.call_count, 2)
        self.assertEqual(self.gateway.compute.update_instance.call_count, 2)
        phases = [json.loads(line)["phase"] for line in self.progress_path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(phases, ["pending", "retry", "pending", "pending", "done"])

    def test_work_request_capacity_failure_can_retry_the_same_old_instance(self):
        old = self.instance_response(oci_a1.ORIGINAL_SIZE)
        self.gateway.compute.get_instance.side_effect = [
            old, old, old, old, self.instance_response(oci_a1.CAPACITY_TARGET),
        ]
        self.gateway.compute.update_instance.side_effect = [
            NS(headers={"opc-work-request-id": "failed-work"}), NS(headers={}),
        ]
        self.gateway.work.get_work_request.return_value = NS(data=NS(status="FAILED"))
        self.gateway.work.list_work_request_errors.return_value = NS(
            headers={}, data=[NS(code="InternalError", message="Out of host capacity")])
        args = [*self.args, "--resize-instance-id", "fake-instance"]
        self.assertEqual(oci_a1.main(args), 0)
        self.assertEqual([call.args[0] for call in self.gateway.compute.update_instance.call_args_list],
                         ["fake-instance", "fake-instance"])
        rows = [json.loads(line) for line in self.progress_path.read_text(encoding="utf-8").splitlines()]
        self.assertIn("out_of_capacity", [row.get("reason") for row in rows])
        self.assertTrue(all(row["checked_at"].endswith("+08:00") for row in rows))

    def test_wrong_explicit_instance_id_fails_before_any_oci_request(self):
        with self.assertRaisesRegex(SetupError, "指定的实例 OCID"):
            oci_a1.main([*self.args, "--resize-instance-id", "different-instance"])
        self.gateway.compute.get_instance.assert_not_called()
        self.gateway.compute.update_instance.assert_not_called()

    def test_no_capacity_keeps_watching_without_an_update(self):
        self.gateway.compute.create_compute_capacity_report.return_value.data.shape_availabilities[
            0].availability_status = "OUT_OF_HOST_CAPACITY"
        self.sleep.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            oci_a1.main(self.args)
        self.gateway.compute.update_instance.assert_not_called()
        self.assertFalse(self.progress_path.exists())

    def test_different_task_tag_prevents_monitoring_and_updating_the_instance(self):
        self.gateway.compute.get_instance.return_value = self.instance_response(
            oci_a1.ORIGINAL_SIZE, task_id="different-task")
        with self.assertRaisesRegex(SetupError, "缩配目标不匹配"):
            oci_a1.main(self.args)
        self.gateway.compute.create_compute_capacity_report.assert_not_called()
        self.gateway.compute.update_instance.assert_not_called()


class AdapterTests(unittest.TestCase):
    def test_prepare_uses_profile_to_check_subscription_and_selected_region_for_clients(self):
        sdk = Mock()
        sdk.config.from_file.return_value = {"region": "ap-tokyo-1", "tenancy": "fake-tenancy"}
        sdk.identity.IdentityClient.return_value.list_region_subscriptions.return_value = NS(
            data=[NS(region_name="ap-osaka-1", status="READY")])
        with patch.dict(sys.modules, {"oci": sdk}), patch.object(oci_a1, "_oracle_no_proxy"):
            gateway = OCIGateway("DEFAULT", "ap-osaka-1", check_subscription=True)
            oci_a1.EmailNotifier(gateway, "unused.json")
        self.assertEqual(sdk.config.from_file.call_args.args[1], "DEFAULT")
        self.assertEqual(sdk.identity.IdentityClient.call_args_list[0].args[0]["region"], "ap-tokyo-1")
        for factory in (sdk.identity.IdentityClient, sdk.core.ComputeClient, sdk.core.VirtualNetworkClient,
                        sdk.core.BlockstorageClient, sdk.work_requests.WorkRequestClient,
                        sdk.ons.NotificationDataPlaneClient):
            self.assertEqual(factory.call_args.args[0]["region"], "ap-osaka-1")

    def test_prepare_stops_if_region_subscription_is_not_ready(self):
        sdk = Mock()
        sdk.config.from_file.return_value = {"region": "ap-tokyo-1", "tenancy": "fake-tenancy"}
        sdk.identity.IdentityClient.return_value.list_region_subscriptions.return_value = NS(
            data=[NS(region_name="ap-osaka-1", status="IN_PROGRESS")])
        with patch.dict(sys.modules, {"oci": sdk}), patch.object(oci_a1, "_oracle_no_proxy"):
            with self.assertRaisesRegex(SetupError, "没有已就绪的订阅"):
                OCIGateway("DEFAULT", "ap-osaka-1", check_subscription=True)
        sdk.core.ComputeClient.assert_not_called()

    def test_availability_domain_resolves_short_selection_and_requires_a_choice_for_multiple_ads(self):
        gateway = fake_gateway()
        list_domains = gateway.identity.list_availability_domains
        list_domains.return_value = NS(data=[NS(name="example:PHX-AD-1")], headers={})
        self.assertEqual(gateway._availability_domain(""), "example:PHX-AD-1")
        list_domains.return_value.data.append(NS(name="example:PHX-AD-2"))
        with self.assertRaisesRegex(SetupError, "PHX-AD-2"):
            gateway._availability_domain("")
        for selection in ("AD-2", "PHX-AD-2", "example:PHX-AD-2"):
            with self.subTest(selection=selection):
                self.assertEqual(gateway._availability_domain(selection), "example:PHX-AD-2")

    def test_prepare_uses_selected_region_ad_and_image_config(self):
        gateway = fake_gateway()
        gateway.region, gateway.profile = "ap-osaka-1", "DEFAULT"
        ad_name = "example:AP-OSAKA-1-AD-1"
        gateway.identity.list_availability_domains.return_value = NS(data=[NS(name=ad_name)], headers={})
        gateway.compute.list_shapes.return_value = NS(data=[NS(shape=oci_a1.SHAPE)], headers={})
        gateway._image_id = Mock(return_value="osaka-image")
        gateway._network_ids = Mock(return_value=("osaka-subnet", "192.0.2.1/32"))
        gateway.find_conflicts = Mock(return_value=[])
        cfg = {"availability_domain": "AD-1", "image_type": "standard", "vcn_name": "osaka-vcn",
               "subnet_name": "osaka-public", "ssh_public_key_file": "a.pub", "ssh_private_key_file": "a"}
        with patch.object(oci_a1, "verify_ssh_pair", return_value=("ssh-ed25519 fake-key", "a", "file")):
            spec = gateway.prepare_spec(cfg, "fake-task")
            self.assertEqual(spec["region"], "ap-osaka-1")
            self.assertEqual(spec["oci_profile"], "DEFAULT")
            self.assertEqual(spec["ad_name"], ad_name)
            self.assertEqual(spec["subnet_id"], "osaka-subnet")
            gateway._network_ids.assert_called_once_with("osaka-vcn", "osaka-public", ad_name)
            gateway.compute.list_shapes.assert_called_with(
                "fake-tenancy", availability_domain=ad_name, image_id="osaka-image", retry_strategy=gateway.no_retry)
            gateway.compute.list_shapes.return_value.data = []
            with self.assertRaisesRegex(SetupError, "不支持 VM.Standard.A1.Flex"):
                gateway.prepare_spec(cfg, "fake-task")
        gateway.compute.launch_instance.assert_not_called()

    def test_capacity_report_queries_the_target_shape_and_preserves_missing_count(self):
        gateway = fake_gateway()
        gateway.compute.create_compute_capacity_report.return_value = NS(
            data=NS(shape_availabilities=[NS(availability_status="OUT_OF_HOST_CAPACITY", available_count=None)]))
        snapshot = gateway.capacity_snapshot(launch_spec())
        details = gateway.compute.create_compute_capacity_report.call_args.args[0]
        self.assertEqual(details.compartment_id, "fake-tenancy")
        self.assertEqual(details.availability_domain, "example:AP-TOKYO-1-AD-1")
        self.assertEqual(len(details.shape_availabilities), 1)
        target = details.shape_availabilities[0]
        self.assertEqual((target.instance_shape, target.instance_shape_config.ocpus,
                          target.instance_shape_config.memory_in_gbs), ("VM.Standard.A1.Flex", 4, 24))
        self.assertIsNone(target.fault_domain)
        self.assertEqual(snapshot["status"], "OUT_OF_HOST_CAPACITY")
        self.assertIsNone(snapshot["available_count"])

    def test_launch_constructs_one_on_demand_instance_and_reuses_supplied_token(self):
        gateway = fake_gateway()
        gateway.compute.launch_instance.return_value = NS(data=NS(id="fake-instance"))
        self.assertEqual(gateway.launch(launch_spec(), "retry-token"), "fake-instance")
        details = gateway.compute.launch_instance.call_args.args[0]
        kwargs = gateway.compute.launch_instance.call_args.kwargs
        self.assertEqual(kwargs["opc_retry_token"], "retry-token")
        self.assertIsInstance(kwargs["retry_strategy"], oci.retry.NoneRetryStrategy)
        self.assertEqual(details.shape, "VM.Standard.A1.Flex")
        self.assertEqual((details.shape_config.ocpus, details.shape_config.memory_in_gbs), (4, 24))
        self.assertEqual(details.source_details.boot_volume_size_in_gbs, 50)
        self.assertEqual(details.capacity_reservation_id, "")
        self.assertEqual(oci.util.to_dict(details)["capacity_reservation_id"], "")
        self.assertIsNone(details.fault_domain)
        self.assertIsNone(details.preemptible_instance_config)
        self.assertTrue(details.create_vnic_details.assign_public_ip)
        self.assertEqual(details.freeform_tags, {TASK_TAG: "fake-task"})
        self.assertEqual(details.metadata, {"ssh_authorized_keys": "ssh-ed25519 fake-public-key"})
        self.assertEqual(gateway.compute.launch_instance.call_count, 1)

    def test_small_launch_checks_for_duplicates_of_its_own_size(self):
        gateway = fake_gateway()
        spec = {**launch_spec(), "ocpus": 2, "memory_gb": 12}
        existing = NS(id="existing", shape=oci_a1.SHAPE, lifecycle_state="RUNNING",
                      freeform_tags={}, shape_config=NS(ocpus=4, memory_in_gbs=24))
        gateway._all_instances = Mock(side_effect=lambda: iter([existing]))
        self.assertEqual(gateway.find_conflicts(spec, spec["task_id"]), [])
        gateway.compute.launch_instance.return_value = NS(data=NS(id="new-instance"))
        self.assertEqual(gateway.launch(spec, "retry-token"), "new-instance")
        shape_config = gateway.compute.launch_instance.call_args.args[0].shape_config
        self.assertEqual((shape_config.ocpus, shape_config.memory_in_gbs), (2, 12))
        existing.shape_config = NS(ocpus=2, memory_in_gbs=12)
        self.assertEqual(gateway.find_conflicts(spec, spec["task_id"]), ["existing"])

    def test_pagination_follows_next_page_even_when_first_page_is_empty(self):
        gateway = fake_gateway()
        method = Mock(side_effect=[NS(data=[], headers={"opc-next-page": "next"}),
                                   NS(data=["second-page"], headers={})])
        self.assertEqual(list(gateway._pages(method, "fake-compartment")), ["second-page"])
        self.assertEqual(method.call_args_list[1].kwargs["page"], "next")

    def test_compartment_scan_does_not_skip_inactive_children(self):
        gateway = fake_gateway()
        gateway.identity.list_compartments.return_value = NS(
            data=[NS(id="active", lifecycle_state="ACTIVE"),
                  NS(id="inactive", lifecycle_state="INACTIVE"),
                  NS(id="deleted", lifecycle_state="DELETED")], headers={})
        self.assertEqual(gateway._compartments(), ["fake-tenancy", "active", "inactive"])

    def test_existing_instance_scan_covers_the_region_without_an_ad_filter(self):
        gateway = fake_gateway()
        gateway._compartments = lambda: ["fake-tenancy"]
        gateway.compute.list_instances.return_value = NS(data=[], headers={})
        self.assertEqual(list(gateway._all_instances()), [])
        gateway.compute.list_instances.assert_called_once_with("fake-tenancy", retry_strategy=gateway.no_retry)

    def test_finds_matching_instance_in_stopped_or_pending_states(self):
        gateway = fake_gateway()
        def vm(state, ocpus, memory, tags=None):
            return NS(id="fake-instance", freeform_tags=tags or {}, lifecycle_state=state,
                      shape="VM.Standard.A1.Flex", shape_config=NS(ocpus=ocpus, memory_in_gbs=memory))
        gateway._all_instances = lambda: iter([vm("TERMINATED", 4, 24), vm("STOPPED", 4, 24)])
        self.assertEqual(gateway.find_conflicts(launch_spec(), "fake-task"), ["fake-instance"])
        gateway._all_instances = lambda: iter([vm("TERMINATED", 4, 24, {TASK_TAG: "fake-task"})])
        self.assertEqual(gateway.find_conflicts(launch_spec(), "fake-task"), ["fake-instance"])
        gateway._all_instances = lambda: iter([vm("PROVISIONING", 2, 12)])
        self.assertEqual(gateway.find_conflicts(launch_spec(), "fake-task"), [])

    def test_unknown_existing_a1_shape_halts_the_engine(self):
        gateway = fake_gateway()
        gateway._all_instances = lambda: iter([NS(id="fake", freeform_tags={}, lifecycle_state="RUNNING",
                                                  shape="VM.Standard.A1.Flex", shape_config=None)])
        with tempfile.TemporaryDirectory(prefix="oci-a1-test-") as tmp:
            store = StateStore(Path(tmp) / "state.json")
            store.save(new_state(launch_spec(), "fake-task"))
            self.assertEqual(Engine(store, gateway).step().kind, "preflight_failed")
            self.assertEqual(gateway.compute.launch_instance.call_count, 0)

    def test_image_selector_does_not_confuse_minimal_and_standard(self):
        gateway = fake_gateway()
        images = [NS(display_name="Canonical-Ubuntu-24.04-Minimal-aarch64-2026.09.18-0",
                     lifecycle_state="AVAILABLE", id="minimal"),
                  NS(display_name="Canonical-Ubuntu-24.04-aarch64-2026.09.18-0",
                     lifecycle_state="AVAILABLE", id="standard")]
        gateway._pages = lambda *_args, **_kwargs: iter(images)
        self.assertEqual(gateway._image_id("standard"), "standard")
        self.assertEqual(gateway._image_id("minimal"), "minimal")

    def test_existing_config_keeps_tokyo_and_standard_image_defaults(self):
        with tempfile.TemporaryDirectory(prefix="oci-a1-test-") as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(json.dumps({
                "ssh_public_key_file": "a.pub",
                "ssh_private_key_file": "a",
                "notification_topic_id": "fake-topic",
                "notification_email": "owner@example.test",
            }), encoding="utf-8")
            cfg = load_config(path)
            self.assertEqual(cfg["image_type"], "standard")
            self.assertEqual(cfg["region"], "ap-tokyo-1")
            self.assertEqual(cfg["oci_profile"], "TOKYO")
            self.assertEqual(cfg["availability_domain"], "")

    def test_encrypted_key_requires_matching_loaded_agent_identity(self):
        with tempfile.TemporaryDirectory(prefix="oci-a1-test-") as tmp:
            public, private = Path(tmp) / "key.pub", Path(tmp) / "key"
            public.write_text("ssh-ed25519 AAAAexample comment", encoding="utf-8")
            private.write_text("fake test fixture", encoding="utf-8")
            denied = NS(returncode=1, stdout=b"")
            agent = NS(returncode=0, stdout=b"ssh-ed25519 AAAAexample loaded\n")
            with patch("oci_a1._run_quiet", side_effect=[denied, agent]):
                _key, identity, mode = verify_ssh_pair(str(public), str(private))
                self.assertEqual((identity, mode), (str(public.resolve()), "agent"))
            wrong_agent = NS(returncode=0, stdout=b"ssh-ed25519 AAAAwrong loaded\n")
            with patch("oci_a1._run_quiet", side_effect=[denied, wrong_agent]):
                with self.assertRaises(SetupError):
                    verify_ssh_pair(str(public), str(private))

    def test_network_guard_accepts_one_ssh_source_and_rejects_open_ssh(self):
        gateway = fake_gateway()
        gateway._compartments = lambda: ["fake-compartment"]
        response = lambda data: NS(data=data, headers={})
        gateway.network.list_vcns.return_value = response([NS(id="vcn", display_name="tokyo-vcn", lifecycle_state="AVAILABLE")])
        subnet = NS(id="subnet", display_name="tokyo-public", lifecycle_state="AVAILABLE",
                    availability_domain=None, prohibit_public_ip_on_vnic=False,
                    route_table_id="route", security_list_ids=["security-list"])
        gateway.network.list_subnets.return_value = response([subnet])
        rule = NS(destination="0.0.0.0/0", destination_type="CIDR_BLOCK", network_entity_id="ocid1.internetgateway.fake")
        gateway.network.get_route_table.return_value = response(NS(route_rules=[rule]))
        gateway.network.get_internet_gateway.return_value = response(NS(is_enabled=True))
        ingress = NS(protocol="6", tcp_options=NS(destination_port_range=NS(min=22, max=22)),
                     source_type="CIDR_BLOCK", source="192.0.2.1/32")
        gateway.network.get_security_list.return_value = response(NS(ingress_security_rules=[ingress]))
        network = ("tokyo-vcn", "tokyo-public", "example:AP-TOKYO-1-AD-1")
        self.assertEqual(gateway._network_ids(*network), ("subnet", "192.0.2.1/32"))
        subnet.availability_domain = "example:DIFFERENT-AD-1"
        with self.assertRaisesRegex(SetupError, "可用域不匹配"):
            gateway._network_ids(*network)
        subnet.availability_domain = None
        ingress.source = "0.0.0.0/0"
        with self.assertRaises(SetupError):
            gateway._network_ids(*network)

    def test_changed_ssh_source_stops_before_creating(self):
        gateway = fake_gateway()
        spec = launch_spec()
        spec["ssh_source_cidr"] = "192.0.2.1/32"
        gateway.network.get_subnet.return_value = NS(data=NS(), headers={})
        gateway._validate_subnet = lambda _subnet: "192.0.2.2/32"
        with tempfile.TemporaryDirectory(prefix="oci-a1-test-") as tmp:
            store = StateStore(Path(tmp) / "state.json")
            store.save(new_state(spec, "fake-task"))
            self.assertEqual(Engine(store, gateway).step().kind, "preflight_failed")
            self.assertEqual(gateway.compute.launch_instance.call_count, 0)

    def test_failed_launch_requires_failed_work_request_and_terminated_volume(self):
        gateway = fake_gateway()
        spec = launch_spec()
        spec["ad_name"] = "fake-ad"
        instance = NS(lifecycle_state="TERMINATED", freeform_tags={TASK_TAG: "fake-task"},
                      availability_domain="fake-ad", compartment_id="fake-compartment",
                      shape="VM.Standard.A1.Flex", shape_config=NS(ocpus=4, memory_in_gbs=24))
        response = lambda data: NS(data=data, headers={})
        gateway.compute.get_instance.return_value = response(instance)
        work = NS(id="fake-work", operation_type="LaunchInstance", status="FAILED")
        gateway.work.list_work_requests.return_value = response([work])
        error = NS(code="InternalError", message="A problem occurred while provisioning the virtual machine. Please retry or contact support.")
        gateway.work.list_work_request_errors.return_value = response([error])
        attachment = NS(lifecycle_state="DETACHED", boot_volume_id="fake-boot")
        gateway.compute.list_boot_volume_attachments.return_value = response([attachment])
        volume = NS(lifecycle_state="TERMINATED", size_in_gbs=50)
        gateway.storage.get_boot_volume.return_value = response(volume)
        self.assertEqual(gateway.failed_launch_status(spec, "fake-instance", "fake-task"), "retryable")
        volume.lifecycle_state = "AVAILABLE"
        self.assertEqual(gateway.failed_launch_status(spec, "fake-instance", "fake-task"), "not_retryable")
        volume.lifecycle_state = "TERMINATING"
        self.assertEqual(gateway.failed_launch_status(spec, "fake-instance", "fake-task"), "waiting")
        volume.lifecycle_state = "TERMINATED"
        work.status = "SUCCEEDED"
        self.assertEqual(gateway.failed_launch_status(spec, "fake-instance", "fake-task"), "not_retryable")
        work.status = "FAILED"
        error.message = "A different configuration failure"
        self.assertEqual(gateway.failed_launch_status(spec, "fake-instance", "fake-task"), "not_retryable")
        instance.lifecycle_state = "TERMINATING"
        self.assertEqual(gateway.failed_launch_status(spec, "fake-instance", "fake-task"), "waiting")

    def test_stopped_instance_start_uses_original_token_and_checks_task(self):
        gateway = fake_gateway()
        spec = launch_spec()
        instance = NS(lifecycle_state="STOPPED", freeform_tags={TASK_TAG: "fake-task"},
                      availability_domain=spec["ad_name"], compartment_id=spec["compartment_id"],
                      shape="VM.Standard.A1.Flex", shape_config=NS(ocpus=4, memory_in_gbs=24))
        gateway.compute.get_instance.return_value = NS(data=instance, headers={})
        gateway.start_instance(spec, "fake-instance", "same-token")
        self.assertEqual(gateway.compute.instance_action.call_args.args, ("fake-instance", "START"))
        self.assertEqual(gateway.compute.instance_action.call_args.kwargs["opc_retry_token"], "same-token")
        instance.freeform_tags = {TASK_TAG: "other-task"}
        with self.assertRaises(SetupError):
            gateway.start_instance(spec, "fake-instance", "same-token")
        self.assertEqual(gateway.compute.instance_action.call_count, 1)

    def test_readiness_checks_shape_disk_and_subnet_before_ssh(self):
        gateway = fake_gateway()
        response = lambda data: NS(data=data, headers={})
        spec = launch_spec()
        instance = NS(lifecycle_state="RUNNING", shape="VM.Standard.A1.Flex",
                      availability_domain=spec["ad_name"], compartment_id=spec["compartment_id"],
                      shape_config=NS(ocpus=4, memory_in_gbs=24))
        gateway.compute.get_instance.return_value = response(instance)
        gateway.compute.list_boot_volume_attachments.return_value = response([NS(lifecycle_state="ATTACHED", boot_volume_id="boot")])
        gateway.storage.get_boot_volume.return_value = response(NS(size_in_gbs=50))
        gateway.compute.list_vnic_attachments.return_value = response([NS(lifecycle_state="ATTACHED", vnic_id="vnic")])
        gateway.network.get_vnic.return_value = response(NS(is_primary=True, public_ip="192.0.2.1", subnet_id="fake-subnet"))
        gateway._check_ssh = Mock(return_value="ssh_ok")
        self.assertEqual(gateway.observe(spec, "fake-instance"), "ssh_ok")
        instance.shape_config.memory_in_gbs = 12
        self.assertEqual(gateway.observe(spec, "fake-instance"), "failed")
        self.assertEqual(gateway._check_ssh.call_count, 1)

    def test_service_error_detail_excludes_response_message(self):
        class Refuses:
            def find_conflicts(self, *_):
                raise ProviderError(403, "NotAuthorized", "private account details must not appear")
        with tempfile.TemporaryDirectory(prefix="oci-a1-test-") as tmp:
            store = StateStore(Path(tmp) / "state.json")
            store.save(new_state(launch_spec(), "fake-task"))
            self.assertEqual(Engine(store, Refuses()).step().kind, "preflight_failed")
            self.assertEqual(store.load()["last_error"], {"kind": "service", "status": 403, "code": "NotAuthorized"})
            self.assertNotIn("private account details", store.path.read_text(encoding="utf-8"))


class LocalSafetyTests(unittest.TestCase):
    def test_complete_failed_instance_recovery_preserves_history_and_creates_once(self):
        class FakeGateway:
            tenancy_id = "fake-tenancy"
            def __init__(self):
                self.launches = []
            def failed_launch_status(self, *_args):
                return "retryable"
            def find_conflicts(self, *_args):
                return []
            def launch(self, spec, token):
                self.launches.append((spec["task_id"], token))
                return "replacement-instance"
            def observe(self, *_args):
                self.on_running()
                return "ssh_ok"

        with tempfile.TemporaryDirectory(prefix="oci-a1-test-") as tmp:
            root = Path(tmp)
            state_file = root / "state.json"
            state = new_state(launch_spec(), "fake-task")
            state.update({"phase": "halted", "reason": "instance_failed", "instance_id": "failed-instance"})
            StateStore(state_file).save(state)
            fake, notifier = FakeGateway(), Mock()
            with patch.object(oci_a1, "LOCAL_DIR", root), patch.object(oci_a1, "STATE_FILE", state_file), \
                    patch.object(oci_a1, "ensure_local_dir"), patch.object(oci_a1, "OCIGateway", return_value=fake) as gateway_factory, \
                    patch.object(oci_a1, "EmailNotifier", return_value=notifier), patch.object(oci_a1, "KeepAwake"), \
                    patch.object(oci_a1.time, "sleep"), patch("sys.stdout", new_callable=io.StringIO):
                self.assertEqual(oci_a1.main(["run"]), 0)
                gateway_factory.assert_called_once_with("TOKYO", "ap-tokyo-1")
            saved = StateStore(state_file).load()
            self.assertEqual(saved["phase"], "done")
            self.assertTrue(saved["ever_running"])
            self.assertEqual(saved["failed_instances"][0]["instance_id"], "failed-instance")
            self.assertEqual(len(fake.launches), 1)
            self.assertNotEqual(fake.launches[0][0], "fake-task")
            notifier.verify.assert_called_once()
            notifier.publish.assert_any_call(task_id=saved["task_id"])

    def test_selected_region_is_preserved_after_lost_response_and_config_edit(self):
        class FakeGateway:
            tenancy_id = "fake-tenancy"
            def __init__(self):
                self.launch_tokens = []
                self.launch_targets = []
                self.instances = {}
            def prepare_spec(self, cfg, task_id):
                spec = launch_spec()
                spec.update(region=cfg["region"], oci_profile=cfg["oci_profile"],
                            ad_name="example:PHX-AD-1", task_id=task_id)
                return spec
            def find_conflicts(self, *_args):
                return []
            def find_task_instances(self, *_args):
                return []  # A newly created instance is temporarily invisible.
            def launch(self, spec, token):
                self.launch_targets.append((spec["region"], spec["ad_name"]))
                self.launch_tokens.append(token)
                self.instances.setdefault(token, "fake-instance")
                if len(self.launch_tokens) == 1:
                    raise TimeoutError("response lost after acceptance")
                return self.instances[token]
            def observe(self, *_args):
                return "ssh_ok"

        with tempfile.TemporaryDirectory(prefix="oci-a1-test-") as tmp:
            root = Path(tmp)
            config = root / "config.json"
            settings = {
                "ssh_public_key_file": "a.pub",
                "ssh_private_key_file": "a",
                "notification_topic_id": "fake-topic",
                "notification_email": "owner@example.test",
                "oci_profile": "DEFAULT",
                "region": "US-PHOENIX-1",
            }
            config.write_text(json.dumps(settings), encoding="utf-8")
            fake = FakeGateway()
            notifier = Mock()
            with patch.object(oci_a1, "LOCAL_DIR", root), patch.object(oci_a1, "STATE_FILE", root / "state.json"), \
                    patch.object(oci_a1, "ensure_local_dir"), patch.object(oci_a1, "OCIGateway", return_value=fake) as gateway_factory, \
                    patch.object(oci_a1, "EmailNotifier", return_value=notifier), patch.object(oci_a1, "KeepAwake"), \
                    patch.object(oci_a1.time, "sleep"), patch("sys.stdout", new_callable=io.StringIO):
                self.assertEqual(oci_a1.main(["prepare", "--config", str(config)]), 0)
                gateway_factory.assert_called_once_with("DEFAULT", "us-phoenix-1", check_subscription=True)
                notifier.configure.assert_called_once_with("fake-topic", "owner@example.test")
                self.assertEqual(fake.launch_tokens, [])
                settings.update(region="ap-tokyo-1", oci_profile="TOKYO")
                config.write_text(json.dumps(settings), encoding="utf-8")
                self.assertEqual(oci_a1.main(["run", "--config", str(config)]), 0)
                gateway_factory.assert_called_with("DEFAULT", "us-phoenix-1")
                self.assertEqual(len(fake.launch_tokens), 2)
                self.assertEqual(fake.launch_targets, [("us-phoenix-1", "example:PHX-AD-1")] * 2)
                self.assertEqual(fake.launch_tokens[0], fake.launch_tokens[1])
                self.assertEqual(len(fake.instances), 1)
                self.assertEqual(StateStore(root / "state.json").load()["phase"], "done")
                notifier.publish.assert_called_with("ssh_ok", task_id=StateStore(root / "state.json").load()["task_id"])
                self.assertEqual(oci_a1.main(["run"]), 0)
                self.assertEqual(len(fake.launch_tokens), 2)

    def test_second_process_cannot_acquire_task_lock(self):
        with tempfile.TemporaryDirectory(prefix="oci-a1-test-") as tmp:
            lock_path = Path(tmp) / "task.lock"
            code = ("import sys\nfrom pathlib import Path\nfrom oci_a1 import ProcessLock, SetupError\n"
                    "try:\n with ProcessLock(Path(sys.argv[1])): pass\n"
                    "except SetupError: sys.exit(7)\n")
            with ProcessLock(lock_path):
                blocked = subprocess.run([sys.executable, "-B", "-c", code, str(lock_path)],
                                         capture_output=True, timeout=15)
                self.assertEqual(blocked.returncode, 7)
            resumed = subprocess.run([sys.executable, "-B", "-c", code, str(lock_path)],
                                     capture_output=True, timeout=15)
            self.assertEqual(resumed.returncode, 0)

    @unittest.skipUnless(os.name == "nt", "Windows ACL check")
    def test_windows_state_directory_is_writable_after_restriction(self):
        with tempfile.TemporaryDirectory(prefix="oci-a1-test-") as tmp:
            path = Path(tmp) / "state"
            path.mkdir()
            sid = _current_sid()
            _restrict_to_current_user(path, sid)
            (path / "state.json").write_text("{}", encoding="utf-8")
            result = subprocess.run(["icacls.exe", str(path), "/verify"], capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 0)
            actual, expected = self._dacl_sddl(path, sid)
            self.assertEqual(actual.replace("D:PAI(", "D:P(", 1), expected)

    @staticmethod
    def _dacl_sddl(path, sid):
        import ctypes
        from ctypes import wintypes
        advapi = ctypes.WinDLL("advapi32", use_last_error=True)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        get_security = advapi.GetNamedSecurityInfoW
        get_security.argtypes = [wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD,
                                 ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                                 ctypes.POINTER(ctypes.c_void_p)]
        get_security.restype = wintypes.DWORD
        from_sddl = advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW
        from_sddl.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p]
        from_sddl.restype = wintypes.BOOL
        to_sddl = advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW
        to_sddl.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                            ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p]
        to_sddl.restype = wintypes.BOOL
        kernel.LocalFree.argtypes = [ctypes.c_void_p]
        kernel.LocalFree.restype = ctypes.c_void_p

        def render(descriptor):
            text = ctypes.c_void_p()
            if not to_sddl(descriptor, 1, 4, ctypes.byref(text), None):
                raise AssertionError("cannot render test ACL")
            try:
                return ctypes.wstring_at(text)
            finally:
                kernel.LocalFree(text)

        descriptor, expected = ctypes.c_void_p(), ctypes.c_void_p()
        if get_security(str(path), 1, 4, None, None, None, None, ctypes.byref(descriptor)):
            raise AssertionError("cannot inspect test ACL")
        try:
            # Render the expected SID too because Windows can abbreviate built-in accounts.
            if not from_sddl(f"D:P(A;OICI;FA;;;{sid})", 1, ctypes.byref(expected), None):
                raise AssertionError("cannot render expected test ACL")
            return render(descriptor), render(expected)
        finally:
            if expected:
                kernel.LocalFree(expected)
            kernel.LocalFree(descriptor)


if __name__ == "__main__":
    unittest.main()
