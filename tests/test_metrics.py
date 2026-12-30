"""Checks the speed and cost sums against small examples worked out by hand."""

import unittest

from app import metrics


class MetricsTests(unittest.TestCase):
    def test_percentiles(self):
        times = [300, 100, 200, 400]
        self.assertEqual(metrics.find_percentile(times, 50), 200)
        self.assertEqual(metrics.find_percentile(times, 95), 400)
        self.assertEqual(metrics.find_percentile([], 50), 0)

    def test_cost_counts_thinking_as_output(self):
        call = {
            "model": "gemini-3.5-flash-lite",
            "input_tokens": 1_000_000,
            "output_tokens": 400_000,
            "thinking_tokens": 600_000,
        }
        totals = metrics.add_up_calls([call])
        # $0.30 for the input and $2.50 for the output.
        self.assertEqual(totals["cost_usd"], 2.8)
        self.assertEqual(totals["output_tokens"], 1_000_000)


if __name__ == "__main__":
    unittest.main()
