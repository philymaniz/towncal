"""A test that fails on purpose: main has to refuse this pull request."""
import unittest


class TestFailsOnPurpose(unittest.TestCase):
    def test_main_refuses_this(self):
        self.fail("This test fails on purpose, to see that main refuses it.")
