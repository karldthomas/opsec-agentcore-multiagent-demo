"""Compatibility entry point for the canonical SAM-only adapter."""

from cloudformation.sam_deploy import *
from cloudformation.sam_deploy import main


if __name__ == "__main__":
    raise SystemExit(main())
