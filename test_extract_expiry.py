#!/usr/bin/env python3
"""单元测试：extract_expiry 的各种页面形态。

场景来自 OPT-EU 12-10~12-14 的真实 run 日志：
  - 12-10 关键词邻近匹配成功 -> 18.12.2026
  - 12-11 起关键词匹配失效，页面首个日期变成「当天」-> 报告一路显示 -1 天
"""
import os, sys, importlib.util, datetime

# 按本文件所在目录找 optiklink_login.py —— 写死 OPT-EU 的绝对路径时，
# 在 US/HK 仓库里跑测的其实还是 EU 那份代码。
_here = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("ol", os.path.join(_here, "optiklink_login.py"))
ol = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ol)

TODAY = datetime.date(2026, 12, 14)

cases = [
    ("旧版页面：expire 关键词紧邻日期",
     "<div>Service expire: 18.12.2026</div><div>Free plan</div>", "18.12.2026"),
    ("新版页面：当天日期排在前面（12-14 实际情形）",
     "<p>Today: 14.12.2026</p><div>Renews on 18.12.2026</div>", "18.12.2026"),
    ("新版页面：只剩当天日期，别的日期在远端",
     "<p>Today: 14.12.2026</p><p>Started 05.12.2026</p>", ""),
    ("ISO 格式",
     "<span>Expires 2026-12-18</span>", "18.12.2026"),
    ("YYYY.MM.DD 格式",
     "<span>Expiry date: 2026.12.18</span>", "18.12.2026"),
    ("过期日期（过去）应被忽略",
     "<p>Expired 01.12.2026</p>", ""),
    ("无日期",
     "<p>no dates here</p>", ""),
]

fail = 0
for name, html, want in cases:
    got, note = ol.extract_expiry(html, today=TODAY)
    ok = (got == want)
    fail += (not ok)
    print(("PASS" if ok else "FAIL"), "|", name, "| got=", repr(got), "want=", repr(want), "|", note)

# _norm_date 往返
for raw, want in [("11.12.2026","11.12.2026"), ("2026-12-11","11.12.2026"), ("2026.12.11","11.12.2026")]:
    got = ol._norm_date(raw)
    if got != want:
        fail += 1
        print("FAIL | _norm_date", raw, got, want)

# build_report 的天数计算：到期当天应为 0，不是 -1
# （真实场景：12-14 20:02 抓到的到期日是 14.12.2026，旧代码用时间戳相减去算成 -1）
# 日期取当天（UTC）—— 写死的日期过一天就变负数，测试天天假红
_today_utc = datetime.datetime.now(datetime.timezone.utc).date()
info = {"logged_in": True, "username": "u",
        "expire_date": _today_utc.strftime("%d.%m.%Y"), "expire_note": "x"}
rep = ol.build_report(info, {"skipped": True})
if "**剩余天数**: 0 天" not in rep:
    fail += 1
    print("FAIL | build_report 到期当天天数:", rep)
else:
    print("PASS | build_report 到期当天 = 0 天")

sys.exit(1 if fail else 0)
