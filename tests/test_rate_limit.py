"""Fixed-window limiter behavior with a controlled clock."""

import unittest

from app.core.rate_limit import FixedWindowRateLimiter


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class FixedWindowRateLimiterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock()
        self.limiter = FixedWindowRateLimiter(2, 60, clock=self.clock)

    def test_allows_up_to_limit_then_reports_remaining_wait(self) -> None:
        self.assertIsNone(self.limiter.hit("client"))
        self.clock.now += 10
        self.assertIsNone(self.limiter.hit("client"))
        self.assertEqual(self.limiter.hit("client"), 50)

    def test_window_resets_after_it_expires(self) -> None:
        self.limiter.hit("client")
        self.limiter.hit("client")
        self.clock.now += 60
        self.assertIsNone(self.limiter.hit("client"))

    def test_keys_are_counted_independently(self) -> None:
        self.limiter.hit("first")
        self.limiter.hit("first")
        self.assertIsNotNone(self.limiter.hit("first"))
        self.assertIsNone(self.limiter.hit("second"))

    def test_rejects_non_positive_configuration(self) -> None:
        for limit, window in ((0, 60), (1, 0), (-1, 60)):
            with self.subTest(limit=limit, window=window), self.assertRaises(ValueError):
                FixedWindowRateLimiter(limit, window)


if __name__ == "__main__":
    unittest.main()
