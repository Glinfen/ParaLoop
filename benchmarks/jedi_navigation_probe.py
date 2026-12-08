"""Compatibility CLI for the shared bounded Jedi navigation adapter."""

from paraloop.intelligence.jedi_navigation import Query, main, probe

__all__ = ["Query", "probe"]

if __name__ == "__main__":
    main()
