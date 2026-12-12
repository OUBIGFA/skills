# -*- coding: utf-8 -*-
"""资源预算：最多使用本机 3/5 的 CPU 与内存，显式参数也被压到预算以内。"""
import os
import sys
import unittest
from argparse import Namespace

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))

from engine.resources import apply_budget, apply_cpu_limit, budget, current_resource_share, kernel_gomaxprocs


class TestBudget(unittest.TestCase):
    def test_share_is_capped_at_three_fifths(self):
        self.assertEqual(budget(share=1.0, cores=20, memory_gb=64), budget(share=0.6, cores=20, memory_gb=64))
        self.assertEqual(budget(cores=20, memory_gb=64), {"cores": 12, "browsers": 4, "alive_workers": 36})

    def test_memory_limits_browsers(self):
        self.assertEqual(budget(cores=20, memory_gb=2)["browsers"], 2)
        self.assertEqual(budget(cores=2, memory_gb=None)["browsers"], 1)

    def test_explicit_values_are_capped(self):
        args = Namespace(workers=16, alive_workers=200, resource_share=0.6)
        plan = apply_budget(args)
        self.assertEqual((args.workers, args.alive_workers), (plan["browsers"], plan["alive_workers"]))
        args = Namespace(workers=None, alive_workers=None, resource_share=0.6)
        apply_budget(args)
        self.assertGreaterEqual(args.workers, 1)

    def test_kernel_gomaxprocs_scales_with_cores(self):
        self.assertEqual(kernel_gomaxprocs(share=0.6, cores=20), 4)
        self.assertEqual(kernel_gomaxprocs(share=0.6, cores=8), 2)
        self.assertEqual(kernel_gomaxprocs(share=0.6, cores=2), 1)

    def test_apply_cpu_limit_updates_share_and_is_idempotent(self):
        if sys.platform != "win32":
            self.skipTest("Windows Job Object CPU cap test only runs on win32")
        self.assertTrue(apply_cpu_limit(0.6))
        self.assertEqual(current_resource_share(), 0.6)
        self.assertTrue(apply_cpu_limit(0.5))
        self.assertEqual(current_resource_share(), 0.5)
        self.assertTrue(apply_cpu_limit(0.6))
        self.assertEqual(current_resource_share(), 0.6)


if __name__ == "__main__":
    unittest.main()
