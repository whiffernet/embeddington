"""The install flow's answers: what the person chose, and which of it they changed."""

from __future__ import annotations


class Answers(dict):
    """Answers by question id (a plain ``dict[str, str]``) that remembers which were given.

    Attributes:
        given: The question ids the person changed on the choices screen, and those about
            Claude on Windows that it showed; every other answer is the plan's recommended
            default. The install flow passes both on, so a
            change the person rejected before is proposed again only for an answer given.
    """

    def __init__(self, values: dict[str, str], given: set[str] | None = None) -> None:
        """Create the answers.

        Args:
            values: ``{question id: answer}``.
            given: The ids that count as the person's own answers.
        """
        super().__init__(values)
        self.given: set[str] = set(given or ())
