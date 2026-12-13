"""One guard for late results: is this widget still here, or is it being taken down? (R23)

A worker, timer or ``call_from_thread`` callback can land after its screen started closing.
When a screen is popped or dismissed, Textual removes its widgets children first and only
then the screen itself; in between, the screen still counts as attached (``is_attached`` is
True) while the widgets the callback looks for are already gone. ``still_here`` is the guard
every such callback on a screen that can close uses: attached AND not being taken down.

The control center's tabs keep plain ``is_attached``: their screen is the base of its mode
and is never popped, and quitting goes through ``App.exit``, which already makes
``is_attached`` False everywhere.
"""

from __future__ import annotations

from textual.dom import DOMNode


def still_here(node: DOMNode) -> bool:
    """Whether a late result for ``node`` may still touch it.

    Args:
        node: The screen or widget the result is for.

    Returns:
        True while ``node`` is attached and not being removed; False once its screen (or the
        node itself) has started closing, or the app is exiting.
    """
    # Textual 8.2.8 has no public flag for "being removed": App._prune sets the private
    # `_pruning` on the closing node and every node under it before it removes them, and
    # `is_attached` stays True until the node itself is detached. The public hooks miss
    # cases: overriding `dismiss` misses `App.pop_screen` and `switch_screen`, ScreenSuspend
    # also fires when a modal opens on top, and `screen_stack` holds only the current mode.
    # Read without a default, so a Textual that renames it fails every test loudly.
    return node.is_attached and not node._pruning
