"""``python -m installer.engine plan --json``: the install plan, for the launcher.

The launcher runs this before there is a clone or an ``embeddington`` command, with only
``rich`` installed, so it must not import ``installer.command`` or ``installer.cli``.
"""

import argparse
import sys
from pathlib import Path

from installer.engine import jsonout, plan
from installer.engine.context import EngineContext


def _build_parser():
    parser = argparse.ArgumentParser(prog="python -m installer.engine")
    sub = parser.add_subparsers(dest="verb", required=True)
    p = sub.add_parser("plan", help="print the read-only install plan")
    p.add_argument("--json", action="store_true", help="print one JSON document (the default)")
    p.add_argument("--launcher", action="store_true", help="plan a first install from the launcher")
    p.add_argument("--install-dir", metavar="PATH", help="ask about this folder instead")
    return parser


def main(argv=None, *, ctx=None):
    """Print the plan as one JSON document on stdout.

    Args:
        argv: Arguments after the program name (default: sys.argv).
        ctx: An EngineContext, injected in tests (default: the real one).

    Returns:
        The process exit code.
    """
    args = _build_parser().parse_args(argv)
    if ctx is None:
        root = Path(__file__).resolve().parents[2]
        ctx = EngineContext.production(root, json_mode=True)
    install_dir = Path(args.install_dir).expanduser() if args.install_dir else None
    doc = plan.build_install_plan(ctx, launcher=args.launcher, install_dir=install_dir)
    jsonout.emit(doc)
    return jsonout.EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
