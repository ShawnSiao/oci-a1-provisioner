import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

import oci
import oci_a1
from a1_core import Engine, ProviderError, StateStore, new_state
from oci_a1 import EmailNotifier, SetupError


class NotificationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="oci-a1-mail-test-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.path = self.root / "email.json"
        self.address = "owner@example.test"
        self.data = {"version": 1, "topic_id": "fake-topic", "subscription_id": "fake-subscription",
                     "recipient_sha256": hashlib.sha256(self.address.encode()).hexdigest(), "sent": False}
        self.path.write_text(json.dumps(self.data), encoding="utf-8")
        self.sub = NS(id="fake-subscription", topic_id="fake-topic", endpoint=self.address,
                      protocol="EMAIL", lifecycle_state="ACTIVE")
        self.client = Mock()
        self.subscriptions = [self.sub]
        self.gateway = NS(oci=oci, tenancy_id="fake-tenancy", region="ap-osaka-1")
        self.gateway._pages = lambda *_args, **_kwargs: iter(self.subscriptions)
        self.gateway._call = lambda method, *args, **kwargs: method(*args, **kwargs)
        self.notifier = EmailNotifier.__new__(EmailNotifier)
        self.notifier.gateway = self.gateway
        self.notifier.path = self.path
        self.notifier.client = self.client
        self.notifier.ocpus, self.notifier.memory_gb = oci_a1.ORIGINAL_SIZE

    def test_only_exclusive_active_expected_subscriber_is_accepted(self):
        self.assertFalse(self.notifier.verify()["sent"])
        self.subscriptions.append(NS(lifecycle_state="ACTIVE"))
        with self.assertRaises(SetupError):
            self.notifier.verify()
        self.subscriptions.pop()
        self.sub.endpoint = "someone-else@example.test"
        with self.assertRaises(SetupError):
            self.notifier.verify()
        self.sub.endpoint = self.address
        self.sub.lifecycle_state = "PENDING"
        with self.assertRaises(SetupError):
            self.notifier.verify()

    def test_configure_writes_verified_subscription_without_sending_email(self):
        self.notifier.path = self.root / "new-email.json"
        self.notifier.configure("fake-topic", " OWNER@example.test ")

        self.assertEqual(self.notifier.verify(), self.data)
        self.assertNotIn(self.address, self.notifier.path.read_text(encoding="utf-8"))
        self.client.publish_message.assert_not_called()

    def test_configure_rejects_an_unconfirmed_subscription_without_writing_state(self):
        self.notifier.path = self.root / "new-email.json"
        self.sub.lifecycle_state = "PENDING"

        with self.assertRaises(SetupError):
            self.notifier.configure("fake-topic", self.address)
        self.assertFalse(self.notifier.path.exists())
        self.client.publish_message.assert_not_called()

    def test_publish_is_recorded_and_not_repeated_after_restart(self):
        self.notifier.publish("ssh_failed")
        self.assertTrue(json.loads(self.path.read_text(encoding="utf-8"))["sent"])
        message = self.client.publish_message.call_args.args[1]
        self.assertIn("RUNNING", message.body)
        self.assertIn("ap-osaka-1", message.title)
        self.assertIn("SSH 验证未通过", message.body)
        self.assertNotIn(self.address, message.body)
        self.notifier.publish("ssh_failed")
        self.assertEqual(self.client.publish_message.call_count, 1)

    def test_delivery_error_retains_unsent_state(self):
        self.client.publish_message.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            self.notifier.publish("ssh_ok")
        self.assertFalse(json.loads(self.path.read_text(encoding="utf-8"))["sent"])

    def test_capacity_is_sampled_once_and_included_in_the_outcome_mail(self):
        self.gateway.capacity_snapshot = Mock(return_value={
            "checked_at": "2026-11-30T11:00:00+08:00", "status": "AVAILABLE", "available_count": 3})
        self.notifier.capture_capacity({}, "task-a")
        self.notifier.capture_capacity({}, "task-a")
        self.gateway.capacity_snapshot.assert_called_once()
        self.notifier.publish_failure("task-a", "实例在运行前终止")
        message = self.client.publish_message.call_args.args[1]
        self.assertIn("可创建数量：3", message.body)
        self.assertIn("快照不预留容量", message.body)
        self.assertNotIn(self.address, message.body)
        self.notifier.publish_failure("task-a", "实例在运行前终止")
        self.assertEqual(self.client.publish_message.call_count, 1)
        self.notifier.publish_failure("task-b", "请求被拒绝")
        self.assertEqual(self.client.publish_message.call_count, 2)

    def test_capacity_query_error_is_not_reported_as_zero(self):
        self.gateway.capacity_snapshot = Mock(side_effect=ProviderError(403, "NotAuthorized", "private details"))
        self.notifier.capture_capacity({}, "task-a")
        self.notifier.publish(task_id="task-a")
        message = self.client.publish_message.call_args.args[1]
        self.assertIn("查询失败", message.body)
        self.assertIn("可创建数量：OCI 未提供", message.body)
        self.assertNotIn("private details", message.body)

    def test_no_capacity_is_silent_failure_mail_retries_before_next_launch(self):
        spec = {"region": "ap-tokyo-1", "tenancy_id": "fake-tenancy", "task_id": "fake-task"}
        state_file = self.root / "state.json"
        StateStore(state_file).save(new_state(spec, "fake-task"))
        notices = self.client.publish_message
        notices.side_effect = [TimeoutError(), None, None]
        test = self

        class FakeGateway:
            tenancy_id = "fake-tenancy"
            region = "ap-tokyo-1"

            def __init__(self):
                self.oci = oci
                self.launches = []
                self.termination_checks = 0
                self.capacity_calls = 0

            def _pages(self, *_args, **_kwargs):
                return iter(test.subscriptions)

            def _call(self, method, *args, **kwargs):
                return method(*args, **kwargs)

            def find_conflicts(self, *_args):
                return []

            def launch(self, launch_spec, token):
                self.launches.append((launch_spec["task_id"], token))
                if len(self.launches) == 1:
                    test.assertEqual(notices.call_count, 0)
                    raise ProviderError(500, "InternalError", "Out of host capacity")
                return "failed-instance" if len(self.launches) == 2 else "running-instance"

            def capacity_snapshot(self, _spec):
                self.capacity_calls += 1
                return {"checked_at": "2026-11-30T11:00:00+08:00", "status": "AVAILABLE",
                        "available_count": 2}

            def observe(self, _spec, instance_id):
                if instance_id == "failed-instance":
                    self.termination_checks += 1
                    test.assertEqual(len(self.launches), 2)
                    self.on_terminated()
                    return "terminated"
                self.on_running()
                return "ssh_ok"

            def failed_launch_status(self, *_args):
                test.assertGreaterEqual(notices.call_count, 2)
                return "retryable"

        fake = FakeGateway()
        self.notifier.gateway = fake
        with patch.object(oci_a1, "LOCAL_DIR", self.root), patch.object(oci_a1, "STATE_FILE", state_file), \
                patch.object(oci_a1, "ensure_local_dir"), patch.object(oci_a1, "OCIGateway", return_value=fake), \
                patch.object(oci_a1, "EmailNotifier", return_value=self.notifier), patch.object(oci_a1, "KeepAwake"), \
                patch.object(oci_a1.time, "sleep"), patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(oci_a1.main(["run", "--log"]), 0)
        log = (self.root / "create.log").read_text(encoding="utf-8").splitlines()
        self.assertTrue(all(line.startswith("[") for line in log))
        self.assertTrue(any("主机容量不足" in line and "HTTP 500，InternalError" in line for line in log))
        self.assertTrue(any("实例正在运行，SSH 验证通过" in line for line in log))
        self.assertIn("实例运行通知已提交 OCI 邮件服务", log[-1])
        self.assertEqual(len(fake.launches), 3)
        self.assertEqual(fake.termination_checks, 2)
        self.assertEqual(fake.capacity_calls, 2)
        self.assertEqual(notices.call_count, 3)
        failed_mail = notices.call_args_list[1].args[1]
        success_mail = notices.call_args_list[2].args[1]
        self.assertIn("运行前终止", failed_mail.body)
        self.assertIn("可创建数量：2", failed_mail.body)
        self.assertIn("RUNNING", success_mail.body)
        self.assertTrue(json.loads(self.path.read_text(encoding="utf-8"))["sent"])

    def test_noncapacity_rejection_sends_one_sanitized_failure_mail(self):
        spec = {"region": "ap-tokyo-1", "tenancy_id": "fake-tenancy", "task_id": "fake-task"}
        state_file = self.root / "state.json"
        StateStore(state_file).save(new_state(spec, "fake-task"))
        gateway = self.gateway
        gateway.find_conflicts = Mock(return_value=[])
        gateway.launch = Mock(side_effect=ProviderError(400, "InvalidParameter", "private details"))
        with patch.object(oci_a1, "LOCAL_DIR", self.root), patch.object(oci_a1, "STATE_FILE", state_file), \
                patch.object(oci_a1, "ensure_local_dir"), patch.object(oci_a1, "OCIGateway", return_value=gateway), \
                patch.object(oci_a1, "EmailNotifier", return_value=self.notifier), patch.object(oci_a1, "KeepAwake"), \
                patch.object(oci_a1.time, "sleep"), patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(oci_a1.main(["run"]), 1)
            self.assertEqual(oci_a1.main(["run"]), 1)
        self.assertEqual(gateway.launch.call_count, 1)
        self.assertEqual(self.client.publish_message.call_count, 1)
        message = self.client.publish_message.call_args.args[1]
        self.assertIn("HTTP 400，InvalidParameter", message.body)
        self.assertNotIn("private details", message.body)

    def test_running_notification_precedes_failed_instance_validation(self):
        instance = NS(lifecycle_state="RUNNING", shape="VM.Standard.A1.Flex",
                      availability_domain="fake-ad", compartment_id="fake-compartment",
                      shape_config=NS(ocpus=4, memory_in_gbs=12))
        adapter = NS(compute=NS(get_instance=Mock(return_value=NS(data=instance))),
                     on_running=lambda: self.notifier.publish())
        adapter._call = lambda method, *args: method(*args)
        spec = {"ad_name": "fake-ad", "compartment_id": "fake-compartment"}
        self.assertEqual(oci_a1.OCIGateway.observe(adapter, spec, "fake-instance"), "failed")
        self.assertTrue(json.loads(self.path.read_text(encoding="utf-8"))["sent"])
        self.notifier.publish("ssh_failed")
        self.assertEqual(self.client.publish_message.call_count, 1)

    def test_mail_failure_on_running_never_sends_another_instance_request(self):
        spec = {"task_id": "fake-task"}
        store = StateStore(self.root / "state.json")
        state = new_state(spec, "fake-task")
        state.update({"phase": "created", "instance_id": "fake-instance"})
        store.save(state)
        gateway = NS(observe=Mock(side_effect=TimeoutError()), launch=Mock())
        self.assertEqual(Engine(store, gateway).step().kind, "instance_check_retry")
        self.assertEqual(store.load()["phase"], "created")
        gateway.launch.assert_not_called()

    def test_invalid_mail_subscription_prevents_first_launch(self):
        spec = {"region": "ap-tokyo-1", "tenancy_id": "fake-tenancy", "task_id": "fake-task"}
        state_file = self.root / "state.json"
        StateStore(state_file).save(new_state(spec, "fake-task"))
        gateway = NS(tenancy_id="fake-tenancy", launch=Mock())
        notifier = Mock()
        notifier.verify.side_effect = SetupError("邮件订阅不可用")
        with patch.object(oci_a1, "LOCAL_DIR", self.root), patch.object(oci_a1, "STATE_FILE", state_file), \
                patch.object(oci_a1, "ensure_local_dir"), patch.object(oci_a1, "OCIGateway", return_value=gateway), \
                patch.object(oci_a1, "EmailNotifier", return_value=notifier), patch.object(oci_a1, "KeepAwake"):
            with self.assertRaises(SetupError):
                oci_a1.main(["run"])
        gateway.launch.assert_not_called()

    def test_email_retry_after_running_never_launches_again(self):
        spec = {"region": "ap-tokyo-1", "tenancy_id": "fake-tenancy", "task_id": "fake-task"}
        state_file = self.root / "state.json"
        state = new_state(spec, "fake-task")
        state.update({"phase": "done", "reason": "ssh_ok", "instance_id": "fake-instance"})
        StateStore(state_file).save(state)
        gateway = NS(tenancy_id="fake-tenancy", launch=Mock())
        notifier = Mock()
        notifier.publish.side_effect = [TimeoutError(), None]
        with patch.object(oci_a1, "LOCAL_DIR", self.root), patch.object(oci_a1, "STATE_FILE", state_file), \
                patch.object(oci_a1, "ensure_local_dir"), patch.object(oci_a1, "OCIGateway", return_value=gateway), \
                patch.object(oci_a1, "EmailNotifier", return_value=notifier), patch.object(oci_a1, "KeepAwake"), \
                patch.object(oci_a1.time, "sleep"), patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(oci_a1.main(["run"]), 0)
        self.assertEqual(notifier.publish.call_count, 2)
        gateway.launch.assert_not_called()

    def test_small_instance_success_mail_follows_instance_checks(self):
        spec = {"region": "ap-osaka-1", "tenancy_id": "fake-tenancy", "task_id": "fake-task",
                "ocpus": 2, "memory_gb": 12}
        state_file = self.root / "state.json"
        state = new_state(spec, "fake-task")
        state.update(phase="created", instance_id="fake-instance")
        StateStore(state_file).save(state)
        self.notifier.ocpus, self.notifier.memory_gb = oci_a1.CAPACITY_TARGET
        self.gateway.capacity_snapshot = Mock(return_value={
            "checked_at": "2026-11-30T11:00:00+08:00", "status": "AVAILABLE", "available_count": None})
        self.gateway.launch = Mock()

        def observe(_spec, _instance_id):
            self.gateway.on_running()
            self.client.publish_message.assert_not_called()
            return "ssh_ok"

        self.gateway.observe = observe
        with patch.object(oci_a1, "LOCAL_DIR", self.root), patch.object(oci_a1, "STATE_FILE", state_file), \
                patch.object(oci_a1, "ensure_local_dir"), patch.object(oci_a1, "OCIGateway", return_value=self.gateway), \
                patch.object(oci_a1, "EmailNotifier", return_value=self.notifier) as make_notifier, \
                patch.object(oci_a1, "KeepAwake"), patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(oci_a1.main(["run"]), 0)
        make_notifier.assert_called_once_with(self.gateway, self.root / "email.json", size=(2, 12))
        self.gateway.launch.assert_not_called()
        self.client.publish_message.assert_called_once()
        self.assertIn("2 OCPU / 12 GB", self.client.publish_message.call_args.args[1].body)

    @unittest.skipUnless(oci_a1.os.name == "nt", "Windows sleep prevention")
    def test_sleep_prevention_is_released_when_the_task_exits(self):
        with patch("ctypes.windll.kernel32.SetThreadExecutionState", return_value=1) as call:
            with oci_a1.KeepAwake() as awake:
                self.assertTrue(awake.enabled)
            self.assertEqual([item.args[0] for item in call.call_args_list], [0x80000001, 0x80000000])


if __name__ == "__main__":
    unittest.main()
