"""Package CLI entry point: ``python -m gvh ...``."""

from .campaign import main

if __name__ == "__main__":
    raise SystemExit(main())
