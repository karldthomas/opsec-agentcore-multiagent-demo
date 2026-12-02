"""Compatibility entry point for :mod:`cloudformation.orchestrate`."""

from cloudformation.orchestrate import *
from cloudformation.orchestrate import main


if __name__ == "__main__":
    raise SystemExit(main())
