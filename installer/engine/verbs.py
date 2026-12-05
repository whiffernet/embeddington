"""Handlers for the engine's ``embeddington`` verbs (argparse namespace -> exit code)."""

from installer.engine import cards, jsonout


def errors_verb(args, ctx):
    """Show recent error cards from the errors journal, newest first.

    Args:
        args: Parsed arguments; ``json`` selects the JSON document.
        ctx: The EngineContext.

    Returns:
        Exit code 0.
    """
    found = cards.recent_cards(ctx.state_dir())
    if getattr(args, "json", False):
        jsonout.emit({"schema": 1, "kind": "errors", "errors": found})
        return jsonout.EXIT_OK
    if not found:
        ctx.console.print("No errors recorded.")
        return jsonout.EXIT_OK
    for c in found:
        ctx.console.print(f"{c['code']}  {c['at']}  {c['summary']}", markup=False, highlight=False)
    return jsonout.EXIT_OK
