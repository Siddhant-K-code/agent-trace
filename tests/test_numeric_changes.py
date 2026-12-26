"""Numeric and time-zone warning facts from completed edit evidence."""

from __future__ import annotations

import json
import unittest

from agent_trace.numeric_changes import numeric_changes


class TestNumericChanges(unittest.TestCase):
    def test_requested_patterns(self):
        examples = [
            ("src/price.py", "x = float(value)", "x = Decimal(value)", "number-type"),
            ("src/Price.java", "double amount = 0;", "BigDecimal amount;", "number-type"),
            ("db/migrate.sql", "price FLOAT", "price NUMERIC(12,2)", "number-type"),
            ("src/price.ts", 'price = Number("3.2")', "price = raw", "number-type"),
            ("src/price.ts", "price = parseFloat(raw)", "price = raw", "number-type"),
            ("src/price.ts", "price = Math.round(value)", "price = value", "rounding"),
            ("src/price.py", "price = amount.quantize(q, ROUND_HALF_EVEN)", "price = amount", "rounding"),
            ("src/Price.java", "price.setScale(2, RoundingMode.HALF_UP);", "price;", "rounding"),
            ("db/query.sql", "SELECT ROUND(price, 2)", "SELECT price", "rounding"),
            ("src/price.ts", "price.toFixed(2)", "price", "rounding"),
            ("src/price.py", "price = int(value * 1000)", "price = int(value)", "scale"),
            ("src/time.py", "now = datetime.now()", "now = earlier", "time-zone"),
            ("src/time.py", "now = datetime.utcnow()", "now = earlier", "time-zone"),
            ("src/time.py", "offset = ZoneInfo(zone)", "offset = None", "time-zone"),
            ("src/time.py", "offset = pytz.timezone(zone)", "offset = None", "time-zone"),
            ("src/time.py", "next_day = now + timedelta(days=1)", "next_day = now", "time-zone"),
            ("src/time.js", 'when = new Date("2026-10-11T12:00:00")', "when = raw", "time-zone"),
            (".env", "TZ=UTC", "MODE=dev", "time-zone"),
        ]
        for path, new, old, rule in examples:
            with self.subTest(path=path, rule=rule, new=new):
                facts = numeric_changes(path, f"@@ -4 +4 @@\n-{old}\n+{new}")
                self.assertIn({"file": path, "start_line": 4, "end_line": 4, "rule": rule}, facts)
                self.assertNotIn(new, json.dumps(facts))

    def test_context_removed_and_invalid_hunks_ignored(self):
        self.assertEqual(numeric_changes("x.py", "@@ -1,2 +1 @@\n round(x)\n-float(y)"), [])
        self.assertEqual(numeric_changes("x.py", "@@ -1 +1,2 @@\n-a\n+round(x)"), [])
        self.assertEqual(numeric_changes("x.py", "@@ -1 +1 @@\n-a\n+round([REDACTED])"), [])
        self.assertEqual(numeric_changes("x.py", "@@ -1 +1 @@\n-a\n+# round(x)"), [])
        self.assertEqual(numeric_changes("x.js", '@@ -1 +1 @@\n-a\n+new Date("2026-01-01T12:00Z")'), [])
        self.assertEqual(numeric_changes("x.py", "@@ -1 +1 @@\n-a\n+datetime.now(tz=timezone.utc)"), [])

    def test_ranges_and_path_filter(self):
        diff = "@@ -3 +3,3 @@\n-x\n+round(a)\n+round(b)\n+normal(c)"
        self.assertEqual(numeric_changes("src/a.py", diff, ("src/**",)), [
            {"file": "src/a.py", "start_line": 3, "end_line": 4, "rule": "rounding"},
        ])
        for path in ("other/a.py", "src/a.md"):
            self.assertEqual(numeric_changes(path, diff, ("src/**",)), [])

    def test_number_switch_does_not_cross_hunks(self):
        diff = "@@ -1 +1 @@\n-Decimal(x)\n+y\n@@ -5 +5 @@\n-z\n+float(x)"
        self.assertEqual(numeric_changes("x.py", diff), [])

    def test_adjacent_conversion(self):
        diff = "@@ -1 +1,2 @@\n-x\n+value = int(raw)\n+price = value / 100"
        self.assertEqual(numeric_changes("x.py", diff), [
            {"file": "x.py", "start_line": 2, "end_line": 2, "rule": "scale"},
        ])
