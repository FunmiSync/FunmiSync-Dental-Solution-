"""Starting the workers: emails in a process of their own, apart from the clinics' work.

The owner's rule (2026-12-10): anything a person waits for at a screen (a sign-up code, a password
reset, an invite) goes out within seconds, however busy the clinics are. One worker did one job at
a time, so a code waited behind a clinic job that ran for minutes. `python -m
app.infrastructure.workers` now starts two processes and watches them: "emails" and "clinics".
"""
import signal
import subprocess
import sys
import unittest
from unittest.mock import MagicMock, patch

from runtime_support import configure_test_environment
configure_test_environment()

from app.infrastructure import queue as queues
from app.infrastructure.workers import __main__ as start
from rq import Queue


class FakeChild:
    """A started process: running until it is stopped, or until a test ends it."""

    def __init__(self, role, pid):
        self.role, self.pid = role, pid
        self.returncode = None
        self.signals = []
        self.ends_on_signal = True

    def poll(self):
        return self.returncode

    def send_signal(self, signum):
        self.signals.append(signum)
        if self.ends_on_signal:
            self.returncode = 0

    def terminate(self):
        self.send_signal(signal.SIGTERM)

    def wait(self, timeout=None):
        if self.returncode is None:
            raise subprocess.TimeoutExpired("worker", timeout)
        return self.returncode

    def kill(self):
        self.signals.append(signal.SIGKILL)
        self.returncode = -9


class SupervisorTestCase(unittest.TestCase):
    def setUp(self):
        self.children, self.handlers, self.started = {}, {}, []

        def popen(command, **options):
            role = command[-1]
            self.started.append((command, options))
            child = FakeChild(role, pid=100 + len(self.children))
            self.children[role] = child
            return child

        patches = [patch.object(start.subprocess, "Popen", side_effect=popen),
                   patch.object(start.signal, "signal", side_effect=lambda signum, handler: self.handlers.update({signum: handler})),
                   patch.object(start.time, "sleep", side_effect=self.tick)]
        for active in patches:
            active.start()
            self.addCleanup(active.stop)
        self.ticks = 0
        self.on_tick = lambda ticks: None

    def tick(self, _seconds):
        self.ticks += 1
        if self.ticks > 50:
            raise AssertionError("The supervisor never returned")
        self.on_tick(self.ticks)

    def deliver(self, signum):
        self.handlers[signum](signum, None)


class RoleTests(unittest.TestCase):
    def test_every_queue_is_served_by_exactly_one_process(self):
        served = [name for names in start.ROLES.values() for name in names]
        defined = sorted(value.name for value in vars(queues).values() if isinstance(value, Queue))
        self.assertEqual(sorted(served), defined)  # none forgotten, none served twice

    def test_emails_have_a_process_of_their_own_codes_first(self):
        self.assertEqual(start.ROLES["emails"], ["account_emails", "alert_emails"])
        self.assertEqual(start.ROLES["clinics"], ["appointments"])  # lines, first loads, the sweep, stuck actions

    def test_a_role_serves_its_queues_with_the_scheduler(self):
        for role, queues_served in start.ROLES.items():
            with self.subTest(role=role), patch("app.infrastructure.workers.line_worker.LineWorker") as line_worker, \
                    patch("redis.Redis.from_url") as redis:
                self.assertEqual(start.main([role]), 0)
                self.assertEqual(line_worker.call_args.args, (queues_served,))
                self.assertIs(line_worker.call_args.kwargs["connection"], redis.return_value)
                line_worker.return_value.work.assert_called_once_with(with_scheduler=True)

    def test_an_unknown_role_is_refused(self):
        with patch("app.infrastructure.workers.line_worker.LineWorker") as line_worker, \
                patch("sys.stderr"):
            self.assertEqual(start.main(["everything"]), 2)
            self.assertEqual(start.main(["emails", "clinics"]), 2)
        line_worker.assert_not_called()

    def test_no_role_starts_both_and_watches_them(self):
        with patch.object(start, "supervise", return_value=0) as supervise, patch.object(start.logging, "basicConfig"):
            self.assertEqual(start.main([]), 0)
        supervise.assert_called_once_with()


class SupervisorTests(SupervisorTestCase):
    def test_it_starts_one_process_per_role_each_in_a_session_of_its_own(self):
        self.on_tick = lambda ticks: self.deliver(signal.SIGTERM)
        self.assertEqual(start.supervise(), 0)
        self.assertEqual([command for command, _ in self.started],
                         [[sys.executable, "-m", "app.infrastructure.workers", "emails"],
                          [sys.executable, "-m", "app.infrastructure.workers", "clinics"]])
        # Ctrl+C in a terminal reaches only the supervisor, which passes it on once.
        self.assertTrue(all(options == {"start_new_session": True} for _, options in self.started))

    def test_a_stop_signal_is_passed_to_both_once_and_it_waits_for_both(self):
        def first_tick(ticks):
            if ticks == 1:
                self.children["clinics"].ends_on_signal = False  # finishing its job
                self.deliver(signal.SIGTERM)
            if ticks == 3:
                self.children["clinics"].returncode = 0  # its job done
        self.on_tick = first_tick
        self.assertEqual(start.supervise(), 0)
        self.assertEqual(self.ticks, 3)  # it waited for the clinics' job
        self.assertEqual({role: child.signals for role, child in self.children.items()},
                         {"emails": [signal.SIGTERM], "clinics": [signal.SIGTERM]})

    def test_ctrl_c_is_passed_on_as_it_came(self):
        self.on_tick = lambda ticks: self.deliver(signal.SIGINT)
        self.assertEqual(start.supervise(), 0)
        self.assertEqual({child.signals[0] for child in self.children.values()}, {signal.SIGINT})

    def test_one_stopping_on_its_own_stops_the_other_and_exits_with_an_error(self):
        # The host then restarts both: never half a worker that looks alive.
        def emails_crash(ticks):
            if ticks == 1:
                self.children["emails"].returncode = 1
        self.on_tick = emails_crash
        self.assertEqual(start.supervise(), 1)
        self.assertEqual(self.children["clinics"].signals, [signal.SIGTERM])  # asked to finish its job
        self.assertEqual(self.children["emails"].signals, [])

    def test_one_still_running_after_the_grace_is_ended(self):
        def clinics_crash(ticks):
            if ticks == 1:
                self.children["emails"].ends_on_signal = False  # stuck
                self.children["clinics"].returncode = 1
        self.on_tick = clinics_crash
        with patch.object(start, "STOP_GRACE", 0):
            self.assertEqual(start.supervise(), 1)
        self.assertEqual(self.children["emails"].signals, [signal.SIGTERM, signal.SIGKILL])

    def test_a_signal_while_they_start_stops_the_one_started_and_starts_no_more(self):
        original = start.subprocess.Popen.side_effect

        def popen_then_signal(command, **options):
            child = original(command, **options)
            self.deliver(signal.SIGTERM)  # the deploy's stop arrives as the first one starts
            return child
        start.subprocess.Popen.side_effect = popen_then_signal
        self.assertEqual(start.supervise(), 0)
        self.assertEqual(list(self.children), ["emails"])
        self.assertEqual(self.children["emails"].signals, [signal.SIGTERM])


if __name__ == "__main__":
    unittest.main()
