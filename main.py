"""Thin entrypoint for PixKura (蔵)."""
from pixkura.app import _global_excepthook, _optimized_sqlite_connect, main
from pixkura.ui.main_window import PixivManagerApp

if __name__ == "__main__":
    main()
