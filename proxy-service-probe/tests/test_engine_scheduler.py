# -*- coding: utf-8 -*-
"""服务检测线 / 测速线双线调度：资源互斥、静默任务、生产者计数与测速预留。"""
import os
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))

from engine.scheduler import SERVICE, SPEED, Job, LineScheduler


class TestScheduler(unittest.TestCase):
    def run_jobs(self, service_jobs, speed_jobs, service_workers=2, speed_workers=1):
        sched = LineScheduler(service_workers, speed_workers)
        sched.open_producer(SERVICE, SPEED)
        sched.start()
        for job in service_jobs:
            sched.add(SERVICE, job)
        for job in speed_jobs:
            sched.add(SPEED, job)
        sched.close_producer(SERVICE, SPEED)
        sched.join()
        return sched

    def recorder(self, log, name, node, seconds=0.05):
        def run():
            log.append((name, "start", time.monotonic()))
            time.sleep(seconds)
            log.append((name, "end", time.monotonic()))
        return Job(run, {node}, name=name)

    def spans(self, log):
        spans = {}
        for name, kind, when in log:
            spans.setdefault(name, {})[kind] = when
        return spans

    def test_same_node_never_serviced_and_speed_tested_at_once(self):
        log = []
        nodes = ["a", "b", "c"]
        self.run_jobs([self.recorder(log, f"svc-{n}", n) for n in nodes],
                      [self.recorder(log, f"spd-{n}", n) for n in nodes], service_workers=3)
        spans = self.spans(log)
        for n in nodes:
            svc, spd = spans[f"svc-{n}"], spans[f"spd-{n}"]
            self.assertTrue(svc["end"] <= spd["start"] or spd["end"] <= svc["start"], n)

    def test_speed_line_is_not_starved_by_service_workers(self):
        # 4 个节点、4 个服务工作线程：服务线不能把节点全部占住，测速线应立即拿到第一个节点
        log = []
        nodes = ["a", "b", "c", "d"]
        self.run_jobs([self.recorder(log, f"svc-{n}", n, 0.2) for n in nodes],
                      [self.recorder(log, f"spd-{n}", n, 0.02) for n in nodes], service_workers=4)
        spans = self.spans(log)
        first_speed = min(spans[f"spd-{n}"]["start"] for n in nodes)
        first_service_end = min(spans[f"svc-{n}"]["end"] for n in nodes)
        self.assertLess(first_speed, first_service_end)

    def test_quiet_job_waits_for_service_line(self):
        log = []
        sched = LineScheduler(1, 1)
        sched.open_producer(SERVICE, SPEED)
        sched.start()
        sched.add(SPEED, Job(lambda: log.append(("quiet", sched.service_finished())), {"x"}, quiet=True))
        sched.add(SERVICE, self.recorder(log, "svc", "y", 0.1))
        sched.close_producer(SERVICE, SPEED)
        sched.join()
        self.assertEqual([entry[:2] for entry in log], [("svc", "start"), ("svc", "end"), ("quiet", True)])

    def test_workers_wait_for_open_producer(self):
        done = []
        sched = LineScheduler(1, 1)
        sched.open_producer(SPEED)
        sched.start()
        time.sleep(0.05)
        sched.add(SPEED, Job(lambda: done.append("late"), {"n"}))
        sched.close_producer(SPEED)
        sched.join()
        self.assertEqual(done, ["late"])

    def test_speed_limit_can_be_raised_at_runtime(self):
        log = []
        sched = LineScheduler(0, 1, max_speed_workers=2)
        sched.open_producer(SPEED)
        sched.start()
        sched.add(SPEED, self.recorder(log, "a", "a", 0.15))
        sched.add(SPEED, self.recorder(log, "b", "b", 0.15))
        time.sleep(0.05)
        sched.set_speed_limit(2)  # a 仍在跑时放开到 2 路，b 应立即开测
        sched.close_producer(SPEED)
        sched.join()
        spans = self.spans(log)
        self.assertLess(spans["b"]["start"], spans["a"]["end"])

    def test_speed_limit_keeps_line_serial_by_default(self):
        log = []
        sched = LineScheduler(0, 1, max_speed_workers=3)
        sched.open_producer(SPEED)
        sched.start()
        for n in "abc":
            sched.add(SPEED, self.recorder(log, n, n, 0.03))
        sched.close_producer(SPEED)
        sched.join()
        spans = sorted(self.spans(log).values(), key=lambda s: s["start"])
        for prev, nxt in zip(spans, spans[1:]):
            self.assertLessEqual(prev["end"], nxt["start"])

    def test_quiet_job_runs_alone_on_speed_line(self):
        log = []
        sched = LineScheduler(0, 2, max_speed_workers=2)
        sched.open_producer(SPEED)
        sched.start()
        quiet = self.recorder(log, "quiet", "q", 0.1)
        quiet.quiet = True
        sched.add(SPEED, quiet)
        time.sleep(0.03)
        sched.add(SPEED, self.recorder(log, "other", "o", 0.02))
        sched.close_producer(SPEED)
        sched.join()
        spans = self.spans(log)
        self.assertGreaterEqual(spans["other"]["start"], spans["quiet"]["end"])

    def test_higher_priority_service_job_runs_first(self):
        order = []
        sched = LineScheduler(1, 0)
        sched.open_producer(SERVICE)
        sched.add(SERVICE, Job(lambda: order.append("low"), {"a"}))
        sched.add(SERVICE, Job(lambda: order.append("high"), {"b"}, priority=1))
        sched.start()
        sched.close_producer(SERVICE)
        sched.join()
        self.assertEqual(order, ["high", "low"])

    def test_job_exception_does_not_stop_line(self):
        done = []

        def boom():
            raise RuntimeError("x")
        jobs = [Job(boom, {"a"}), Job(lambda: done.append(1), {"b"})]
        self.run_jobs(jobs, [], service_workers=1)
        self.assertEqual(done, [1])
        self.assertIn("RuntimeError", jobs[0].error)


if __name__ == "__main__":
    unittest.main()
