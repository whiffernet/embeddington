"""Rich console helpers: the wizard's entire look-and-feel lives here.

Interactive input always flows through an injected input_fn (production: builtins.input
reading the /dev/tty that install.sh wired to stdin), so every prompt is unit-testable.
"""

from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.rule import Rule
from rich.table import Table
from rich.text import Text

from installer import errors
from installer.engine import display

BANNER = r"""
  ___ __  __ ___ ___ ___  ___ ___ _  _  ___ _____ ___  _  _
 | __|  \/  | _ ) __|   \|   \_ _| \| |/ __|_   _/ _ \| \| |
 | _|| |\/| | _ \ _|| |) | |) | || .` | (_ | | || (_) | .` |
 |___|_|  |_|___/___|___/|___/___|_|\_|\___| |_| \___/|_|\_|
"""

QUOTES = [
    "The Dude abides.",
    "Careful, man, there's a beverage here!",
    "New information has come to light, man.",
    "This is a very complicated case. A lotta ins, a lotta outs.",
    "Yeah, well, that's just, like, your opinion, man.",
]


def make_console():
    """Production console (auto-detects terminal capabilities)."""
    return Console()


def show_banner(console):
    """Print the ASCII banner, a plain-text name line, and a per-process rotating quote.

    Silent when EMBEDDINGTON_BANNER_SHOWN is set. install.sh shows the same banner as its
    very first output — before any check runs, so a piped install has something to look at
    immediately — and exports that flag into the wizard it execs, so the logo is not
    printed twice in one run. A wizard started on its own sees no flag and banners as
    usual.
    """
    import os

    if os.environ.get("EMBEDDINGTON_BANNER_SHOWN"):
        return

    console.print(f"[bold cyan]{BANNER}[/bold cyan]")
    console.print("  [bold]embeddington[/bold] — the knowledge graph that ties the room together")
    console.print(f'  [italic dim]"{QUOTES[os.getpid() % len(QUOTES)]}"[/italic dim]\n')


def rule(console, title):
    """Section divider."""
    draw_rule(console, f"[bold]{title}[/bold]")


def draw_rule(console, title):
    """A heading in a line across the terminal; a short line in a background run's output."""
    if getattr(console, "width", 0) >= display.UNBROKEN:
        console.print(Rule(title), width=display.RULE)
    else:
        console.rule(title)


def show_error(console, err):
    """Render a SetupError as the standard three-layer panel (friendly / fix / code+URL).

    A command that carries out the fix comes under the panel, whole and on a line of its own:
    inside, a long one is broken over rows with the border in between, and what a person
    copies is cut off. One the screen can't show as it is stays away (`display.copyable`).
    All of the error's text is shown as it is. It can name a folder, and `[...]` in a name
    is not markup. One that is only a warning (``err.warning``) is yellow, with ``!``.
    """
    mark, colour = ("!", "yellow") if err.warning else ("✗", "red")
    body = Text.assemble(
        f"{err.friendly}\n\n", ("Fix:", "bold"), f" {err.fix}\n\n", (errors.anchor(err.code), "dim")
    )
    title = f"[{colour}]{mark} {err.code}[/{colour}]"
    # As wide as its text in a background run's output, instead of as wide as the output.
    fill = console.width < display.UNBROKEN
    console.print(Panel(body, title=title, border_style=colour, expand=fill))
    command = display.copyable(err.fix_command)
    if command:
        console.print("The command, to copy:", style="dim")
        console.print(Text(command), soft_wrap=True)


def check_rows(console, rows):
    """Render preflight/doctor rows: (name, ok, detail).

    ``ok`` None (not checked) shows ``?``, and "warn" (fine to go on, but read it) ``!``.
    """
    table = Table(show_header=False, box=None, pad_edge=False)
    for name, ok, detail in rows:
        if ok is None or ok == "warn":
            mark = f"[yellow]{'?' if ok is None else '!'}[/yellow]"
        else:
            mark = "[green]✓[/green]" if ok else "[red]✗[/red]"
        table.add_row(mark, name, f"[dim]{escape(detail)}[/dim]")
    console.print(table)


def confirm(console, prompt, *, default=False, assume_yes=False, input_fn=input):
    """y/N (or Y/n) confirmation. assume_yes returns the default without reading input."""
    if assume_yes:
        return default
    # Escaped: Rich would otherwise parse a bare [y/N] as a markup tag and swallow it.
    suffix = r"\[Y/n]" if default else r"\[y/N]"
    console.print(f"{prompt} {suffix} ", end="")
    answer = input_fn().strip().lower()
    if not answer:
        return default
    return answer in ("y", "yes")


def typed_confirm(console, prompt, *, word="delete", input_fn=input):
    """Destructive confirmation: only typing `word` exactly returns True.

    Deliberately has NO assume_yes parameter — unattended data deletion is gated by the
    --really-delete-data flag at the call site, never by a generic yes.
    """
    console.print(f"{prompt}\n  Type [bold red]{word}[/bold red] to confirm: ", end="")
    return input_fn().strip() == word


def choose(console, prompt, options, *, default_key, assume_yes=False, input_fn=input):
    """Single-keypress menu. options = [(key, label), ...]; returns the chosen key."""
    if assume_yes:
        return default_key
    keys = [k for k, _ in options]
    while True:
        console.print(prompt)
        for key, label in options:
            marker = " (default)" if key == default_key else ""
            console.print(f"  [bold]{key}[/bold]  {label}{marker}")
        console.print("> ", end="")
        answer = input_fn().strip().lower()
        if not answer:
            return default_key
        if answer in keys:
            return answer
        console.print("[yellow]Didn't catch that, man — pick one of the letters.[/yellow]")
