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


class AdapterTests(unittest.TestCase):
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

    def test_finds_matching_instance_in_stopped_or_pending_states(self):
        gateway = fake_gateway()
        def vm(state, ocpus, memory, tags=None):
            return NS(id="fake-instance", freeform_tags=tags or {}, lifecycle_state=state,
                      shape="VM.Standard.A1.Flex", shape_config=NS(ocpus=ocpus, memory_in_gbs=memory))
        gateway._all_instances = lambda _ad: iter([vm("TERMINATED", 4, 24), vm("STOPPED", 4, 24)])
        self.assertEqual(gateway.find_conflicts(launch_spec(), "fake-task"), ["fake-instance"])
        gateway._all_instances = lambda _ad: iter([vm("TERMINATED", 4, 24, {TASK_TAG: "fake-task"})])
        self.assertEqual(gateway.find_conflicts(launch_spec(), "fake-task"), ["fake-instance"])
        gateway._all_instances = lambda _ad: iter([vm("PROVISIONING", 2, 12)])
        self.assertEqual(gateway.find_conflicts(launch_spec(), "fake-task"), [])

    def test_unknown_existing_a1_shape_halts_the_engine(self):
        gateway = fake_gateway()
        gateway._all_instances = lambda _ad: iter([NS(id="fake", freeform_tags={}, lifecycle_state="RUNNING",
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

    def test_standard_image_is_default_when_config_omits_it(self):
        with tempfile.TemporaryDirectory(prefix="oci-a1-test-") as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(json.dumps({
                "ssh_public_key_file": "a.pub",
                "ssh_private_key_file": "a",
                "notification_topic_id": "fake-topic",
                "notification_email": "owner@example.test",
            }), encoding="utf-8")
            self.assertEqual(load_config(path)["image_type"], "standard")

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
                    prohibit_public_ip_on_vnic=False, route_table_id="route", security_list_ids=["security-list"])
        gateway.network.list_subnets.return_value = response([subnet])
        rule = NS(destination="0.0.0.0/0", destination_type="CIDR_BLOCK", network_entity_id="ocid1.internetgateway.fake")
        gateway.network.get_route_table.return_value = response(NS(route_rules=[rule]))
        gateway.network.get_internet_gateway.return_value = response(NS(is_enabled=True))
        ingress = NS(protocol="6", tcp_options=NS(destination_port_range=NS(min=22, max=22)),
                     source_type="CIDR_BLOCK", source="192.0.2.1/32")
        gateway.network.get_security_list.return_value = response(NS(ingress_security_rules=[ingress]))
        self.assertEqual(gateway._network_ids(), ("subnet", "192.0.2.1/32"))
        ingress.source = "0.0.0.0/0"
        with self.assertRaises(SetupError):
            gateway._network_ids()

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
                    patch.object(oci_a1, "ensure_local_dir"), patch.object(oci_a1, "OCIGateway", return_value=fake), \
                    patch.object(oci_a1, "EmailNotifier", return_value=notifier), patch.object(oci_a1, "KeepAwake"), \
                    patch.object(oci_a1.time, "sleep"), patch("sys.stdout", new_callable=io.StringIO):
                self.assertEqual(oci_a1.main(["run"]), 0)
            saved = StateStore(state_file).load()
            self.assertEqual(saved["phase"], "done")
            self.assertTrue(saved["ever_running"])
            self.assertEqual(saved["failed_instances"][0]["instance_id"], "failed-instance")
            self.assertEqual(len(fake.launches), 1)
            self.assertNotEqual(fake.launches[0][0], "fake-task")
            notifier.verify.assert_called_once()
            notifier.publish.assert_any_call(task_id=saved["task_id"])

    def test_complete_command_flow_with_lost_response_uses_only_fake_oci(self):
        class FakeGateway:
            tenancy_id = "fake-tenancy"
            def __init__(self):
                self.launch_tokens = []
                self.instances = {}
            def prepare_spec(self, _cfg, task_id):
                spec = launch_spec()
                spec["task_id"] = task_id
                return spec
            def find_conflicts(self, *_args):
                return []
            def find_task_instances(self, *_args):
                return []  # A newly created instance is temporarily invisible.
            def launch(self, _spec, token):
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
            config.write_text(json.dumps({
                "ssh_public_key_file": "a.pub",
                "ssh_private_key_file": "a",
                "notification_topic_id": "fake-topic",
                "notification_email": "owner@example.test",
            }), encoding="utf-8")
            fake = FakeGateway()
            notifier = Mock()
            with patch.object(oci_a1, "LOCAL_DIR", root), patch.object(oci_a1, "STATE_FILE", root / "state.json"), \
                    patch.object(oci_a1, "ensure_local_dir"), patch.object(oci_a1, "OCIGateway", return_value=fake), \
                    patch.object(oci_a1, "EmailNotifier", return_value=notifier), patch.object(oci_a1, "KeepAwake"), \
                    patch.object(oci_a1.time, "sleep"), patch("sys.stdout", new_callable=io.StringIO):
                self.assertEqual(oci_a1.main(["prepare", "--config", str(config)]), 0)
                notifier.configure.assert_called_once_with("fake-topic", "owner@example.test")
                self.assertEqual(fake.launch_tokens, [])
                self.assertEqual(oci_a1.main(["run"]), 0)
                self.assertEqual(len(fake.launch_tokens), 2)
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
            normalized = self._dacl_sddl(path).replace(sid, "<CURRENT_USER>")
            self.assertIn(normalized, {"D:P(A;OICI;FA;;;<CURRENT_USER>)",
                                       "D:PAI(A;OICI;FA;;;<CURRENT_USER>)"})

    @staticmethod
    def _dacl_sddl(path):
        import ctypes
        from ctypes import wintypes
        advapi = ctypes.WinDLL("advapi32", use_last_error=True)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        get_security = advapi.GetNamedSecurityInfoW
        get_security.argtypes = [wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD,
                                 ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                                 ctypes.POINTER(ctypes.c_void_p)]
        get_security.restype = wintypes.DWORD
        convert = advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW
        convert.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                            ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p]
        convert.restype = wintypes.BOOL
        kernel.LocalFree.argtypes = [ctypes.c_void_p]
        kernel.LocalFree.restype = ctypes.c_void_p
        descriptor, text = ctypes.c_void_p(), ctypes.c_void_p()
        if get_security(str(path), 1, 4, None, None, None, None, ctypes.byref(descriptor)):
            raise AssertionError("cannot inspect test ACL")
        try:
            if not convert(descriptor, 1, 4, ctypes.byref(text), None):
                raise AssertionError("cannot render test ACL")
            return ctypes.wstring_at(text)
        finally:
            if text:
                kernel.LocalFree(text)
            kernel.LocalFree(descriptor)


if __name__ == "__main__":
    unittest.main()
