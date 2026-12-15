#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""optiklink_login 保活降级通道单测。

覆盖：
  1) /resources 返回 504 时，降级到面板库状态（panel_db），不判保活失败。
  2) 面板库显示 starting 且资源接口不可达 —— 直接发 restart。
  3) 面板库显示 running —— 如实报告「状态以面板为准」，动作 none。
  4) 面板库显示 offline —— 走 start 分支。

这些用例会 import optiklink_login，需要 requests / cloudscraper 可用；
缺包时跳过而不是报错退出（CI 上会装依赖）。
"""
import importlib
import os
import sys
import types
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

try:
    import optiklink_login as m
except Exception as e:                                    # pragma: no cover
    print(f"[跳过] 无法导入 optiklink_login: {e}")
    sys.exit(0)


class FakeResp:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload or {}

    def json(self):
        return self._payload


class FakeSession:
    """按 URL 决定返回。resources 永远 504（模拟节点 Wings 不可达）。"""

    def __init__(self, panel_state="running", resources_status=504):
        self.panel_state = panel_state
        self.resources_status = resources_status
        self.power_calls = []

    def get(self, url, headers=None, timeout=None):
        if url.endswith("/resources"):
            if self.resources_status == 200:
                return FakeResp(200, {"attributes": {"current_state": "running",
                                                     "resources": {"memory_bytes": 70 * 1024 ** 2,
                                                                   "cpu_absolute": 1.0}}})
            return FakeResp(self.resources_status)
        if "/api/client/servers/" in url:
            return FakeResp(200, {"attributes": {"current_state": self.panel_state}})
        raise AssertionError(f"unexpected url {url}")

    def post(self, url, headers=None, json=None, timeout=None):
        self.power_calls.append(json.get("signal"))
        return FakeResp(204)


def run_check(panel_state, resources_status=504):
    m.PANEL_API_KEY = "fake"
    m.PANEL_SERVER_ID = "srv1"
    m.SERVER_START_WAIT = 1
    m.STUCK_CHECK_ROUNDS = 1
    m.STUCK_CHECK_INTERVAL = 0
    m.PANEL_RETRY_TIMES = 2
    m.PANEL_RETRY_DELAY = 0
    s = FakeSession(panel_state, resources_status)
    res = m.check_and_start_server(s)
    return res, s


class TestFallback(unittest.TestCase):

    def test_running_falls_back_to_panel_db(self):
        res, s = run_check("running")
        self.assertNotIn("error", res, res)
        self.assertEqual(res["state_source"], "panel_db")
        self.assertEqual(res["status_before"], "running")
        self.assertEqual(res["action_taken"], "none")
        self.assertEqual(s.power_calls, [])

    def test_starting_with_dead_resources_triggers_restart(self):
        res, s = run_check("starting")
        self.assertNotIn("error", res, res)
        self.assertEqual(res["state_source"], "panel_db")
        self.assertEqual(res["action_taken"], "restart")
        self.assertIn("restart", s.power_calls)

    def test_offline_triggers_start(self):
        res, s = run_check("offline")
        self.assertNotIn("error", res, res)
        self.assertEqual(res["action_taken"], "start")
        self.assertIn("start", s.power_calls)

    def test_healthy_resources_uses_resources_source(self):
        res, s = run_check("running", resources_status=200)
        self.assertNotIn("error", res, res)
        self.assertEqual(res["state_source"], "resources")
        self.assertEqual(res["action_taken"], "none")

    def test_unknown_state_triggers_restart(self):
        res, s = run_check("unknown")
        self.assertNotIn("error", res, res)
        self.assertEqual(res["action_taken"], "restart")
        self.assertIn("restart", s.power_calls)

    def test_report_marks_panel_db_source(self):
        res, _ = run_check("running")
        report = m.build_report({"logged_in": True, "username": "u",
                                 "expire_date": "23.12.2026", "expire_note": "关键词邻近匹配",
                                 "running_servers": "1"}, res)
        self.assertIn("状态来源", report)
        self.assertIn("面板数据库", report)




class ZeroResourceSession(FakeSession):
    """资源接口正常返回，但容器没真跑：state=running 而内存 CPU 全 0。"""

    def __init__(self, panel_state="running"):
        super().__init__(panel_state, resources_status=200)

    def get(self, url, headers=None, timeout=None):
        if url.endswith("/resources"):
            return FakeResp(200, {"attributes": {"current_state": "running",
                                                 "resources": {"memory_bytes": 0,
                                                               "cpu_absolute": 0.0}}})
        return super().get(url, headers=headers, timeout=timeout)


class TestFakeRunning(unittest.TestCase):
    """面板报 running 但资源全 0 = 容器假运行，必须 restart。"""

    def _run(self):
        m.PANEL_API_KEY = "fake"
        m.PANEL_SERVER_ID = "srv1"
        m.SERVER_START_WAIT = 1
        m.STUCK_CHECK_ROUNDS = 1
        m.STUCK_CHECK_INTERVAL = 0
        m.PANEL_RETRY_TIMES = 2
        m.PANEL_RETRY_DELAY = 0
        s = ZeroResourceSession()
        res = m.check_and_start_server(s)
        return res, s

    def test_fake_running_triggers_restart(self):
        res, s = self._run()
        self.assertNotIn("error", res, res)
        self.assertEqual(res["state_source"], "resources")
        self.assertEqual(res["action_taken"], "restart")
        self.assertIn("restart", s.power_calls)

    def test_panel_db_running_is_not_treated_as_fake(self):
        # panel_db 兜底时 mem/cpu 恒为 0，不能误判成假运行
        res, s = run_check("running")
        self.assertEqual(res["state_source"], "panel_db")
        self.assertEqual(res["action_taken"], "none")
        self.assertEqual(s.power_calls, [])


class StoppingSession(FakeSession):
    """容器停在 stopping（停止中未完成）。"""

    def __init__(self, panel_state="stopping", resources_status=504):
        super().__init__(panel_state, resources_status)

    def get(self, url, headers=None, timeout=None):
        if url.endswith("/resources") and self.resources_status == 200:
            return FakeResp(200, {"attributes": {"current_state": self.panel_state,
                                                 "resources": {"memory_bytes": 0,
                                                               "cpu_absolute": 0.0}}})
        return super().get(url, headers=headers, timeout=timeout)


class TestStopping(unittest.TestCase):
    """stopping 不是在线状态，必须被拉起来，不能报「在线，无需启动」。"""

    def _run(self, panel_state="stopping", resources_status=504):
        m.PANEL_API_KEY = "fake"
        m.PANEL_SERVER_ID = "srv1"
        m.SERVER_START_WAIT = 1
        m.STUCK_CHECK_ROUNDS = 1
        m.STUCK_CHECK_INTERVAL = 0
        m.PANEL_RETRY_TIMES = 2
        m.PANEL_RETRY_DELAY = 0
        s = StoppingSession(panel_state, resources_status)
        return m.check_and_start_server(s), s

    def test_stopping_triggers_restart(self):
        res, s = self._run()
        self.assertNotIn("error", res, res)
        self.assertEqual(res["status_before"], "stopping")
        self.assertEqual(res["action_taken"], "restart")
        self.assertIn("restart", s.power_calls)

    def test_stopping_via_resources_triggers_restart(self):
        res, s = self._run("stopping", resources_status=200)
        self.assertNotIn("error", res, res)
        self.assertEqual(res["state_source"], "resources")
        self.assertEqual(res["action_taken"], "restart")
        self.assertIn("restart", s.power_calls)

    def test_stopping_report_shows_reason(self):
        res, _ = self._run()
        report = m.build_report({"logged_in": True, "username": "u",
                                 "expire_date": "23.12.2026", "expire_note": "",
                                 "running_servers": "1"}, res)
        self.assertIn("已自动重启", report)
        self.assertIn("stopping", report)


class FlakyPowerSession(FakeSession):
    """电源指令前 N 次返回 504，之后成功 —— 模拟瞬时抖动。"""

    def __init__(self, panel_state="unknown", resources_status=504, fail_times=1, fail_status=504):
        super().__init__(panel_state, resources_status)
        self.fail_times = fail_times
        self.fail_status = fail_status

    def post(self, url, headers=None, json=None, timeout=None):
        self.power_calls.append(json.get("signal"))
        if len(self.power_calls) <= self.fail_times:
            return FakeResp(self.fail_status)
        return FakeResp(204)


class TestPowerRetry(unittest.TestCase):
    """5xx 电源指令要重试；4xx 不重试。"""

    def _setup(self):
        m.PANEL_API_KEY = "fake"
        m.PANEL_SERVER_ID = "srv1"
        m.SERVER_START_WAIT = 1
        m.STUCK_CHECK_ROUNDS = 1
        m.STUCK_CHECK_INTERVAL = 0
        m.PANEL_RETRY_TIMES = 3
        m.PANEL_RETRY_DELAY = 0

    def test_504_is_retried_and_succeeds(self):
        self._setup()
        s = FlakyPowerSession(fail_times=1)
        res = m.check_and_start_server(s)
        self.assertNotIn("error", res, res)
        self.assertEqual(res["action_taken"], "restart")
        self.assertEqual(len(s.power_calls), 2)

    def test_persistent_504_reports_node_unreachable(self):
        self._setup()
        s = FlakyPowerSession(fail_times=99)
        res = m.check_and_start_server(s)
        self.assertIn("error", res)
        self.assertTrue(res.get("node_unreachable"), res)
        self.assertEqual(len(s.power_calls), 3)

    def test_4xx_is_not_retried(self):
        self._setup()
        s = FlakyPowerSession(fail_times=99, fail_status=422)
        res = m.check_and_start_server(s)
        self.assertIn("error", res)
        self.assertFalse(res.get("node_unreachable"), res)
        self.assertEqual(len(s.power_calls), 1)


class TestReportWording(unittest.TestCase):
    """报告要区分节点侧失联与脚本侧判定失败，并写明续期已完成。"""

    def test_node_unreachable_attribution(self):
        report = m.build_report({"logged_in": True, "username": "u",
                                 "expire_date": "23.12.2026", "expire_note": "",
                                 "running_servers": "1"},
                                {"skipped": False, "server_id": "srv1",
                                 "status_before": "unknown", "status_after": "unknown",
                                 "action_taken": "none", "state_source": "panel_db",
                                 "error": "电源指令失败 HTTP 504", "node_unreachable": True})
        self.assertIn("节点侧失联", report)
        self.assertNotIn("脚本侧判定失败", report)

    def test_script_side_attribution(self):
        report = m.build_report({"logged_in": True, "username": "u",
                                 "expire_date": "23.12.2026", "expire_note": "",
                                 "running_servers": "1"},
                                {"skipped": False, "server_id": "srv1",
                                 "status_before": "offline", "status_after": "offline",
                                 "action_taken": "none", "state_source": "resources",
                                 "error": "电源指令失败 HTTP 422"})
        self.assertIn("脚本侧判定失败", report)

    def test_renewal_line_present_on_login(self):
        report = m.build_report({"logged_in": True, "username": "u",
                                 "expire_date": "23.12.2026", "expire_note": "",
                                 "running_servers": "1"}, {"skipped": True})
        self.assertIn("续期", report)
        self.assertIn("已完成", report)

if __name__ == "__main__":
    unittest.main(verbosity=2)
