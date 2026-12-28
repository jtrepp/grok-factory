"""Allow python3 -m grok_factory <plan|verify|run> ..."""

from grok_factory.factory import main

if __name__ == "__main__":
    raise SystemExit(main())
