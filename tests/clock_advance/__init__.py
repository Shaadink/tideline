"""Tests that move event time forward explicitly, never by sleeping.

Every timer in TIDELINE is an event-time timer, so a test that needs time to pass advances a
watermark rather than waiting. There is no ``sleep`` anywhere in this package (CONTRIBUTING.md).
"""
