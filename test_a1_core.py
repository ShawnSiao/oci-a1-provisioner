import copy
import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from a1_core import Engine, ProviderError, StateError, StateStore, new_state


class FakeOCI:
    def __init__(self):
        self.launches = []
        self.instances = {}
        self.outcomes = []
        self.conflicts = []
        self.reconcile_visible = True
        self.reconcile_error = None
        self.observations = []
        self.on_launch = None
        self.failed_verdict = "retryable"
        self.starts = []
        self.start_outcomes = []
        self.on_start = None

    def find_conflicts(self, spec, task_id):
        if isinstance(self.conflicts, Exception):
            raise self.conflicts
        return self.conflicts

    def find_task_instances(self, spec, task_id):
        if self.reconcile_error:
            raise self.reconcile_error
        return list(self.instances.values()) if self.reconcile_visible else []

    def launch(self, spec, token):
        self.launches.append((copy.deepcopy(spec), token))
        if self.on_launch:
            self.on_launch(token)
        outcome = self.outcomes.pop(0) if self.outcomes else "success"
        if outcome == "accepted_response_lost":
            self.instances.setdefault(token, f"instance-{len(self.instances) + 1}")
            raise TimeoutError("simulated lost response")
        if isinstance(outcome, Exception):
            raise outcome
        return self.instances.setdefault(token, f"instance-{len(self.instances) + 1}")

    def observe(self, spec, instance_id):
        outcome = self.observations.pop(0) if self.observations else "ssh_ok"
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def failed_launch_status(self, spec, instance_id, task_id):
        if isinstance(self.failed_verdict, Exception):
            raise self.failed_verdict
        return self.failed_verdict

    def start_instance(self, spec, instance_id, token):
        self.starts.append(token)
        if self.on_start:
            self.on_start(token)
        outcome = self.start_outcomes.pop(0) if self.start_outcomes else None
        if isinstance(outcome, Exception):
            raise outcome


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="oci-a1-test-")
        self.addCleanup(self.tmp.cleanup)
        self.store = StateStore(Path(self.tmp.name) / "state.json")
        self.spec = {"region": "ap-tokyo-1", "shape": "VM.Standard.A1.Flex", "ocpus": 4, "memory_gb": 24}
        self.store.save(new_state(self.spec, "task-1"))
        self.fake = FakeOCI()
        self.clock = datetime(2026, 11, 29, tzinfo=timezone.utc)
        self.counter = 0

    def token(self):
        self.counter += 1
        return f"token-{self.counter}"

    def engine(self):
        return Engine(self.store, self.fake, now=lambda: self.clock, token_factory=self.token,
                      task_id_factory=lambda: "replacement-task")

    def failed_state(self, *, phase="halted", ever_running=False):
        state = self.store.load()
        state.update({"phase": phase, "reason": "instance_failed" if phase == "halted" else None,
                      "instance_id": "failed-instance", "ever_running": ever_running})
        self.store.save(state)
        return state

    def test_confirmed_failed_launch_is_recorded_before_new_task(self):
        self.failed_state()
        event = self.engine().step()
        self.assertEqual((event.kind, event.delay), ("failed_instance_retry_ready", 180))
        saved = self.store.load()
        self.assertEqual(saved["phase"], "ready")
        self.assertEqual(saved["task_id"], "replacement-task")
        self.assertEqual(saved["spec"]["task_id"], "replacement-task")
        self.assertEqual(saved["failed_instances"][0]["instance_id"], "failed-instance")
        self.assertEqual(self.fake.launches, [])
        self.assertEqual(self.engine().step().kind, "created")
        self.assertEqual(len(self.fake.launches), 1)

    def test_unverified_or_previously_running_instance_is_not_recreated(self):
        self.failed_state()
        self.fake.failed_verdict = "not_retryable"
        self.assertEqual(self.engine().step().kind, "failed_recovery_unverified")
        self.assertEqual(self.fake.launches, [])
        self.failed_state(ever_running=True)
        self.fake.failed_verdict = "retryable"
        self.assertEqual(self.engine().step().kind, "failed_recovery_unverified")
        self.assertEqual(self.fake.launches, [])

    def test_failed_launch_lookup_error_does_not_rearm(self):
        self.failed_state()
        self.fake.failed_verdict = TimeoutError()
        self.assertEqual(self.engine().step().kind, "failed_recovery_retry")
        self.assertEqual(self.store.load()["instance_id"], "failed-instance")
        self.assertEqual(self.fake.launches, [])
        self.fake.failed_verdict = "retryable"
        self.assertEqual(self.engine().step().kind, "failed_instance_retry_ready")

    def test_failed_recovery_write_error_preserves_old_instance(self):
        self.failed_state()
        save = self.store.save
        def fail_rearm(state):
            if state["phase"] == "ready" and state.get("failed_instances"):
                raise OSError("simulated disk failure")
            save(state)
        self.store.save = fail_rearm
        with self.assertRaises(OSError):
            self.engine().step()
        saved = self.store.load()
        self.assertEqual(saved["phase"], "halted")
        self.assertEqual(saved["instance_id"], "failed-instance")
        self.assertEqual(self.fake.launches, [])
        self.store.save = save
        self.assertEqual(self.engine().step().kind, "failed_instance_retry_ready")

    def test_failed_launch_lookup_permission_error_stops(self):
        self.failed_state()
        self.fake.failed_verdict = ProviderError(403, "NotAuthorized")
        self.assertEqual(self.engine().step().kind, "failed_recovery_unverified")
        self.assertEqual(self.store.load()["phase"], "halted")
        self.assertEqual(self.fake.launches, [])

    def test_terminating_instance_is_not_recreated_before_terminal_evidence(self):
        self.failed_state(phase="created")
        self.fake.observations = ["terminating", "terminated"]
        self.fake.failed_verdict = "waiting"
        self.assertEqual(self.engine().step().kind, "instance_terminating")
        self.assertEqual(self.engine().step().kind, "failed_recovery_retry")
        self.assertEqual(self.store.load()["phase"], "created")
        self.assertEqual(self.fake.launches, [])

    def test_start_timeout_recovers_same_token_without_new_instance(self):
        self.failed_state(phase="created")
        self.fake.observations = ["stopped", "stopped", "stopped"]
        self.fake.start_outcomes = [TimeoutError(), None]
        self.fake.on_start = lambda token: self.assertEqual(self.store.load()["start_pending"]["token"], token)
        self.assertEqual(self.engine().step().kind, "instance_start_retry")
        self.assertEqual(self.engine().step().kind, "instance_start_requested")
        self.assertEqual(self.engine().step().kind, "instance_start_waiting")
        self.assertEqual(self.fake.starts, ["token-1", "token-1"])
        self.assertEqual(self.fake.launches, [])
        self.clock += timedelta(minutes=11)
        self.fake.observations = ["stopped"]
        self.assertEqual(self.engine().step().kind, "instance_start_unverified")
        self.assertEqual(len(self.fake.starts), 2)

    def test_running_instance_is_never_automatically_started_again(self):
        self.failed_state(phase="created", ever_running=True)
        self.fake.observations = ["stopped"]
        self.assertEqual(self.engine().step().kind, "instance_start_unverified")
        self.assertEqual(self.fake.starts, [])
        self.assertEqual(self.fake.launches, [])

    def test_running_evidence_survives_notification_failure(self):
        self.failed_state(phase="created")
        def observe(*_):
            state = self.store.load()
            state["ever_running"] = True
            self.store.save(state)
            raise TimeoutError()
        self.fake.observe = observe
        self.assertEqual(self.engine().step().kind, "instance_check_retry")
        self.assertTrue(self.store.load()["ever_running"])
        self.fake.observe = lambda *_: "terminated"
        self.assertEqual(self.engine().step().kind, "failed_recovery_unverified")
        self.assertEqual(self.fake.launches, [])

    def test_request_is_persisted_before_first_send(self):
        def check(token):
            state = self.store.load()
            self.assertEqual(state["phase"], "pending")
            self.assertEqual(state["pending"]["token"], token)
        self.fake.on_launch = check
        self.assertEqual(self.engine().step().kind, "created")
        self.assertEqual(self.store.load()["phase"], "created")

    def test_lost_success_then_restart_reuses_same_token_without_duplicate(self):
        self.fake.outcomes = ["accepted_response_lost", "success"]
        self.fake.reconcile_visible = False
        self.assertEqual(self.engine().step().kind, "unknown_result")
        self.assertEqual(self.store.load()["phase"], "pending")
        self.assertEqual(self.engine().step().kind, "created")
        self.assertEqual([x[1] for x in self.fake.launches], ["token-1", "token-1"])
        self.assertEqual(len(self.fake.instances), 1)

    def test_lost_response_found_by_tag_does_not_launch_again(self):
        self.fake.outcomes = ["accepted_response_lost"]
        self.assertEqual(self.engine().step().kind, "unknown_result")
        self.assertEqual(self.engine().step().kind, "created")
        self.assertEqual(len(self.fake.launches), 1)

    def test_unknown_followed_by_capacity_keeps_original_token(self):
        self.fake.outcomes = [TimeoutError(), ProviderError(500, "InternalError", "Out of host capacity")]
        self.assertEqual(self.engine().step().kind, "unknown_result")
        self.assertEqual(self.engine().step().kind, "unknown_result")
        self.assertEqual(self.store.load()["pending"]["token"], "token-1")
        self.assertEqual([x[1] for x in self.fake.launches], ["token-1", "token-1"])

    def test_confirmed_capacity_failure_allows_new_request(self):
        self.fake.outcomes = [ProviderError(500, "InternalError", "Out of host capacity"), "success"]
        self.assertEqual(self.engine().step().kind, "out_of_capacity")
        self.assertEqual(self.store.load()["phase"], "ready")
        self.assertEqual(self.engine().step().kind, "created")
        self.assertEqual([x[1] for x in self.fake.launches], ["token-1", "token-2"])
        self.assertEqual(len(self.fake.instances), 1)

    def test_generic_capacity_word_does_not_prove_failure(self):
        self.fake.outcomes = [ProviderError(500, "InternalError", "capacity subsystem error")]
        self.assertEqual(self.engine().step().kind, "unknown_result")
        self.assertEqual(self.store.load()["phase"], "pending")

    def test_new_429_waits_but_429_in_recovery_never_rotates_token(self):
        self.fake.outcomes = [ProviderError(429), TimeoutError(), ProviderError(429, retry_after=220)]
        event = self.engine().step()
        self.assertEqual((event.kind, event.delay), ("rate_limited", 120))
        self.assertEqual(self.engine().step().kind, "unknown_result")
        event = self.engine().step()
        self.assertEqual((event.kind, event.delay), ("unknown_result", 220))
        self.assertEqual([x[1] for x in self.fake.launches], ["token-1", "token-2", "token-2"])

    def test_pending_request_expiry_stops_even_if_list_empty(self):
        self.fake.outcomes = [TimeoutError()]
        self.assertEqual(self.engine().step().kind, "unknown_result")
        self.clock += timedelta(hours=23)
        self.assertEqual(self.engine().step().kind, "token_expired_or_clock_changed")
        self.assertEqual(len(self.fake.launches), 1)

    def test_clock_going_back_stops(self):
        self.fake.outcomes = [TimeoutError()]
        self.engine().step()
        self.clock -= timedelta(seconds=1)
        self.assertEqual(self.engine().step().kind, "token_expired_or_clock_changed")
        self.assertEqual(len(self.fake.launches), 1)

    def test_invalidated_token_stops_without_creating_a_new_request(self):
        self.fake.outcomes = [TimeoutError(), ProviderError(409, "InvalidatedRetryToken")]
        self.assertEqual(self.engine().step().kind, "unknown_result")
        self.assertEqual(self.engine().step().kind, "token_invalidated")
        self.assertEqual(self.engine().step().kind, "halted")
        self.assertEqual([x[1] for x in self.fake.launches], ["token-1", "token-1"])

    def test_state_write_failure_after_success_preserves_pending_request(self):
        self.fake.reconcile_visible = False
        save = self.store.save
        def fail_created(state):
            if state["phase"] == "created":
                raise OSError("simulated disk failure")
            save(state)
        self.store.save = fail_created
        with self.assertRaises(OSError):
            self.engine().step()
        self.assertEqual(self.store.load()["phase"], "pending")
        self.store.save = save
        self.assertEqual(self.engine().step().kind, "created")
        self.assertEqual([x[1] for x in self.fake.launches], ["token-1", "token-1"])
        self.assertEqual(len(self.fake.instances), 1)

    def test_reconciliation_failure_never_sends(self):
        self.fake.outcomes = [TimeoutError()]
        self.engine().step()
        self.fake.reconcile_error = ProviderError(403, "NotAuthorized")
        self.assertEqual(self.engine().step().kind, "reconcile_failed")
        self.assertEqual(len(self.fake.launches), 1)

    def test_multiple_tagged_instances_stops(self):
        self.fake.outcomes = [TimeoutError()]
        self.engine().step()
        self.fake.instances = {"a": "instance-1", "b": "instance-2"}
        self.assertEqual(self.engine().step().kind, "multiple_task_instances")
        self.assertEqual(self.engine().step().kind, "halted")
        self.assertEqual(len(self.fake.launches), 1)

    def test_status_or_ssh_failure_never_recreates(self):
        self.assertEqual(self.engine().step().kind, "created")
        self.fake.observations = [ProviderError(429, retry_after=240), "waiting", "ssh_failed"]
        event = self.engine().step()
        self.assertEqual((event.kind, event.delay), ("instance_check_retry", 240))
        self.assertEqual(self.engine().step().kind, "instance_starting")
        self.assertEqual(self.engine().step().kind, "ssh_failed")
        self.assertEqual(self.engine().step().kind, "done")
        self.assertEqual(len(self.fake.launches), 1)

    def test_existing_instance_or_missing_permission_stops(self):
        self.fake.conflicts = ["other-instance"]
        self.assertEqual(self.engine().step().kind, "existing_instance")
        self.assertEqual(self.fake.launches, [])
        self.store.save(new_state(self.spec, "task-2"))
        self.fake.conflicts = ProviderError(403, "NotAuthorized")
        self.assertEqual(self.engine().step().kind, "preflight_failed")
        self.assertEqual(self.fake.launches, [])

    def test_changed_or_corrupt_state_cannot_launch(self):
        state = self.store.load()
        state["spec"]["ocpus"] = 8
        self.store.path.write_text(json.dumps(state), encoding="utf-8")
        with self.assertRaises(StateError):
            self.engine().step()
        self.store.path.write_text("{", encoding="utf-8")
        with self.assertRaises(StateError):
            self.engine().step()
        self.assertEqual(self.fake.launches, [])

    def test_actual_process_crash_after_acceptance_recovers_same_request(self):
        cloud_path = Path(self.tmp.name) / "fake-cloud.json"
        code = '''
import json, os, sys
from datetime import datetime, timezone
from pathlib import Path
from a1_core import Engine, StateStore
state_path, cloud_path, mode = map(str, sys.argv[1:])
cloud_path = Path(cloud_path)
class Cloud:
    def find_conflicts(self, *_): return []
    def find_task_instances(self, *_): return []  # Simulate delayed list visibility.
    def launch(self, spec, token):
        cloud = json.loads(cloud_path.read_text()) if cloud_path.exists() else {}
        if token not in cloud:
            cloud[token] = 'fake-instance'
            cloud_path.write_text(json.dumps(cloud))
        if mode == 'crash': os._exit(42)
        return cloud[token]
engine = Engine(StateStore(Path(state_path)), Cloud(),
                now=lambda: datetime(2026, 11, 29, tzinfo=timezone.utc),
                token_factory=lambda: 'same-token')
print(engine.step().kind)
'''
        base = [sys.executable, "-B", "-c", code, str(self.store.path), str(cloud_path)]
        crashed = subprocess.run(base + ["crash"], capture_output=True, timeout=15)
        self.assertEqual(crashed.returncode, 42)
        self.assertEqual(self.store.load()["phase"], "pending")
        resumed = subprocess.run(base + ["resume"], capture_output=True, timeout=15)
        self.assertEqual(resumed.returncode, 0)
        self.assertEqual(resumed.stdout.decode().strip(), "created")
        self.assertEqual(self.store.load()["phase"], "created")
        self.assertEqual(json.loads(cloud_path.read_text()), {"same-token": "fake-instance"})


if __name__ == "__main__":
    unittest.main()
