#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Turnstile 取令牌重试逻辑单测。

覆盖：
  1) 第一次点击就放行 —— 只点 1 次就返回令牌。
  2) 前两轮拿不到、第三轮拿到 —— 返回令牌，点击数正确。
  3) 一张 widget 被判死 —— 点满 TURNSTILE_MAX_RETRY 次后返回 ""（调用方据此换新 widget）。
  4) 整条登录流程：Turnstile 失败会重走一次 Discord 授权（新 code），第二次成功。
"""
import importlib
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

try:
    import optiklink_login as m
except Exception as e:                                    # pragma: no cover
    print(f"[跳过] 无法导入 optiklink_login: {e}")
    sys.exit(0)


class FakeSB:
    """execute_script 返回预设序列的令牌，uc_gui_click_captcha 记点击次数。"""

    def __init__(self, tokens):
        self.tokens = list(tokens)
        self.clicks = 0

    def uc_gui_click_captcha(self):
        self.clicks += 1

    def execute_script(self, script):
        if script is m.TURNSTILE_TOKEN_JS:
            return self.tokens.pop(0) if self.tokens else ""
        return ""


class TestTurnstileRetry(unittest.TestCase):
    def setUp(self):
        self._sleep, self._step = m.time.sleep, m.TURNSTILE_POLL_STEP
        self._click = m.click_turnstile_checkbox
        self._cdp_click = m.cdp_click_turnstile
        self._shot = m.dump_turnstile_shot
        m.time.sleep = lambda *_a, **_k: None
        m.TURNSTILE_POLL_STEP = 0
        # 真实点击走 seleniumbase 坐标 API（测试环境没装），这里换成假点击
        m.click_turnstile_checkbox = lambda sb: (sb.uc_gui_click_captcha(), True)[1]
        m.cdp_click_turnstile = lambda sb, *_a, **_k: (sb.uc_gui_click_captcha(), True)[1]
        m.dump_turnstile_shot = lambda *_a, **_k: None

    def tearDown(self):
        m.time.sleep, m.TURNSTILE_POLL_STEP = self._sleep, self._step
        m.click_turnstile_checkbox = self._click
        m.cdp_click_turnstile = self._cdp_click
        m.dump_turnstile_shot = self._shot

    def test_first_click_success(self):
        good = "t" * 773
        sb = FakeSB([good])
        self.assertEqual(m.turnstile_click_until_token(sb), good)
        self.assertEqual(sb.clicks, 1)

    def test_success_on_third_round(self):
        good = "t" * 773
        sb = FakeSB([""] * 20 + [good])          # 前两轮每轮 10 次轮询全空
        self.assertEqual(m.turnstile_click_until_token(sb), good)
        self.assertEqual(sb.clicks, 3)

    def test_dead_widget_gives_up_after_max_retry(self):
        sb = FakeSB([])
        self.assertEqual(m.turnstile_click_until_token(sb), "")
        self.assertEqual(sb.clicks, m.TURNSTILE_MAX_RETRY)


class TestFlowRetry(unittest.TestCase):
    """browser_login 抛「Turnstile 令牌未获取」时，main 要重走一次 Discord 授权。"""

    def test_flow_retried_once_with_new_code(self):
        calls = {"oauth": 0, "browser": 0}
        orig = (m.discover_oauth_params, m.discord_authorize, m.browser_login,
                m.create_session, m.check_dashboard_html, m.check_and_start_server,
                m.save_expiry, m.tg_send, m.build_report)

        def fake_oauth(_s):
            calls["oauth"] += 1
            return {"client_id": "c"}

        def fake_authorize(_s, _p):
            return f"https://optiklink.com/login?code=CODE{calls['oauth']}"

        def fake_browser(url):
            calls["browser"] += 1
            if calls["browser"] == 1:
                raise RuntimeError("Turnstile 令牌未获取")
            self.assertIn("CODE2", url)          # 第二次必须用新 code
            return "<html>ok</html>", "https://optiklink.net/"

        m.discover_oauth_params = fake_oauth
        m.discord_authorize = fake_authorize
        m.browser_login = fake_browser
        m.create_session = lambda: object()
        m.check_dashboard_html = lambda html, url: {"logged_in": True, "username": "u",
                                                    "expire_date": "29.12.2026",
                                                    "expire_note": "", "running_servers": "1"}
        m.check_and_start_server = lambda _s: {"skipped": True}
        m.save_expiry = lambda *_a, **_k: None
        m.tg_send = lambda *_a, **_k: True
        m.build_report = lambda *_a, **_k: "report"
        m.time.sleep = lambda *_a, **_k: None
        try:
            m.main()
        except SystemExit as e:
            self.fail(f"main() 不该退出: code={e.code}")
        finally:
            (m.discover_oauth_params, m.discord_authorize, m.browser_login,
             m.create_session, m.check_dashboard_html, m.check_and_start_server,
             m.save_expiry, m.tg_send, m.build_report) = orig
        self.assertEqual(calls["oauth"], 2)
        self.assertEqual(calls["browser"], 2)


class TestScriptsCdpSafe(unittest.TestCase):
    """sb.open() 重载后 execute_script 切到 CDP 模式：只认「最后一行是 return <expr>」的多行脚本。

    单行 `var e=...;return ...;` 在 CDP 里直接 SyntaxError: Illegal return statement
    （12-22 重载后的真实故障）；IIFE 写法在 WebDriver 模式下又返回 None。
    所以 JS 一律多行、return 独占最后一行。
    """

    def test_last_line_is_trailing_return(self):
        for name in ("TURNSTILE_TOKEN_JS", "MATH_VALUE_JS", "TURNSTILE_DIAG_JS",
                     "TURNSTILE_BOX_JS", "TURNSTILE_RECT_JS"):
            js = getattr(m, name)
            lines = [l for l in js.strip().splitlines() if l.strip()]
            self.assertTrue(lines[-1].startswith("return "), name)
            # 顶层 return 只能有最后一行那一个（map 回调里的 return 不算）
            top_level = [l for l in lines if l.startswith("return ")]
            self.assertEqual(len(top_level), 1, name)

    def test_diag_regex_has_single_backslash(self):
        self.assertIn("/\\s+/g", m.TURNSTILE_DIAG_JS)


class TestClickGuard(unittest.TestCase):
    def test_skip_click_when_widget_not_rendered(self):
        """widget 还是 0x0（iframe 没渲染）时绝不能点 —— 下面就是提交按钮。"""

        class SB:
            clicks = 0

            def execute_script(self, _js):
                return "0x0"

            def uc_gui_click_captcha(self):
                SB.clicks += 1

        sb = SB()
        self.assertFalse(m.click_turnstile_checkbox(sb))
        self.assertEqual(SB.clicks, 0)


class TestCdpClick(unittest.TestCase):
    def test_cdp_click_skips_unrendered_widget(self):
        class SB:
            def execute_script(self, _js):
                return "0x0"
        self.assertFalse(m.cdp_click_turnstile(SB()))


class TestDiag(unittest.TestCase):
    def test_diag_survives_none(self):
        class SB:
            def execute_script(self, _js):
                return None
        self.assertIn("diag 读取失败", m.turnstile_diag(SB()))

    def test_diag_masks_code_param(self):
        class SB:
            def execute_script(self, _js):
                return '{"text": "login?code=SECRET&iss=discord"}'
        out = m.turnstile_diag(SB())
        self.assertNotIn("SECRET", out)
        self.assertIn("code=***", out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
