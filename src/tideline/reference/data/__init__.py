"""Bundled reference datasets.

A real package rather than a bare directory, so ``importlib.resources.files`` can find the data
in an installed wheel and not only in a source checkout. Without this file the port and zone
datasets load on a developer's machine and vanish in CI, which is the worst of both worlds.
"""
