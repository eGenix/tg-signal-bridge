"""Run the helper CLI via `python -m tg_signal_bridge`."""

from .cli import app

if __name__ == "__main__":
    app(prog_name="tgsb")
