"""Guard the README's third-party licence table, and the troubleshooting anchors.

That table is legally load-bearing: it tells a reader that ArangoDB 3.12.4 is
BUSL-1.1 (not open source, no third-party DBaaS) while Qdrant v1.16.3 is
Apache-2.0. Nothing otherwise stops someone bumping an image tag in
docker-compose.yml and leaving the table asserting a licence for a version the
user no longer pulls.

These tests are cheap insurance, not a licence audit. They prove the table names
the versions we actually ship. A human still has to re-read the upstream LICENSE
when a pin moves -- which is exactly the moment these tests fail and force it.

The docs' links and pictures are pinned here too: every image a page shows and every
file the README links to must exist, and the install walkthrough's pictures
(docs/images/, made by scripts/readme_shots.py) must carry nothing from the machine
that drew them.
"""

import getpass
import html
import re
import socket
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
_COMPOSE = _ROOT / "consumer" / "docker-compose.yml"
# The troubleshooting catalog lives here, not in the README (#145). The installer
# prints anchors into this file, so its path is part of a user-facing contract.
_TROUBLESHOOTING = _ROOT / "docs" / "troubleshooting.md"
# The install walkthrough's pictures, drawn by scripts/readme_shots.py.
_IMAGES = _ROOT / "docs" / "images"

# image name -> the bolded component label used in the README table
_COMPONENTS = {
    "qdrant/qdrant": "Qdrant",
    "arangodb/arangodb": "ArangoDB",
}

# The licence each pinned engine ships under, verified against the LICENSE file
# at that tag. If a pin moves, re-read the upstream LICENSE before touching this.
_LICENCES = {
    "Qdrant": "Apache 2.0",
    "ArangoDB": "BUSL 1.1",
}


def _readme_text():
    for name in ("README.md", "readme.md"):
        p = _ROOT / name
        if p.exists():
            return p.read_text(encoding="utf-8")
    raise AssertionError("no README found at the repo root")


def _troubleshooting_text():
    assert _TROUBLESHOOTING.exists(), (
        f"{_TROUBLESHOOTING.relative_to(_ROOT)} is missing. Every installer error prints "
        "an anchor into it; moving or deleting it breaks those links for users."
    )
    return _TROUBLESHOOTING.read_text(encoding="utf-8")


def _compose_pins():
    """Return {image_name: tag} for every pinned image in the compose file.

    Returns:
        Mapping of image name (e.g. ``qdrant/qdrant``) to its tag.
    """
    pins = {}
    for line in _COMPOSE.read_text(encoding="utf-8").splitlines():
        m = re.search(r"^\s*image:\s*([^\s:]+):(\S+)\s*$", line)
        if m:
            pins[m.group(1)] = m.group(2)
    return pins


def test_compose_pins_every_engine_image():
    """An unpinned image (`:latest`) would make the licence table meaningless."""
    pins = _compose_pins()
    for image in _COMPONENTS:
        assert image in pins, f"{image} is not pinned in docker-compose.yml"
        assert pins[image] != "latest", f"{image} must be pinned to a version, not :latest"


@pytest.mark.parametrize("image,component", sorted(_COMPONENTS.items()))
def test_readme_table_names_the_pinned_version(image, component):
    """The version in the README table must be the one docker actually pulls."""
    tag = _compose_pins()[image]
    row = _component_row(component)
    assert f"`{tag}`" in row, (
        f"README third-party table says {component} is some version other than "
        f"the pinned {tag!r}. Bump the table -- and re-read the upstream LICENSE "
        f"before you do, because the licence may have changed with the version."
    )


@pytest.mark.parametrize("component,licence", sorted(_LICENCES.items()))
def test_readme_table_states_the_licence(component, licence):
    assert licence in _component_row(component), (
        f"README third-party table no longer states {licence} for {component}"
    )


def _component_row(component):
    """Return the README table row for ``component``.

    Args:
        component: The bolded label, e.g. ``Qdrant``.

    Returns:
        The row's text.

    Raises:
        AssertionError: If no such row exists.
    """
    for line in _readme_text().splitlines():
        if line.startswith("|") and f"**{component}**" in line:
            return line
    raise AssertionError(f"no third-party table row for {component} in the README")


def _github_slug(heading):
    """Reproduce GitHub's heading -> fragment id conversion.

    GitHub lowercases, drops every character that is not a word character,
    space or hyphen, then replaces spaces with hyphens. Verified against the
    rendered page: "EMB-21 — docker daemon not reachable" becomes
    "emb-21--docker-daemon-not-reachable" -- the em dash vanishes and leaves
    the two spaces around it as two hyphens.

    Args:
        heading: The heading's text, without its leading hashes.

    Returns:
        The fragment id GitHub will emit for it.
    """
    s = re.sub(r"[^\w\- ]", "", heading.strip().lower(), flags=re.UNICODE)
    return s.replace(" ", "-")


def _reachable_fragments(doc):
    """Every fragment a reader can actually land on in ``doc``.

    Args:
        doc: The markdown source.

    Returns:
        The set of ids, from explicit `<a id="...">` anchors and from the
        slugs GitHub derives from headings.
    """
    explicit = set(re.findall(r'<a\s+id="([^"]+)"\s*>', doc))
    derived = {_github_slug(h) for h in re.findall(r"(?m)^#{1,6} (.+)$", doc)}
    return explicit | derived


def test_every_emb_code_has_a_troubleshooting_heading():
    """The entry itself must exist, keyed on the code."""
    from installer import errors

    doc = _troubleshooting_text()
    missing = [code for code in errors.CODES if f"### {code}" not in doc]
    assert not missing, f"EMB codes without a troubleshooting heading: {missing}"


def test_every_printed_anchor_actually_resolves():
    """The fragment a failing install sends the user to must exist on the page.

    This is the assertion that matters and the one that was missing (#147): a
    heading existing does not mean the advertised fragment resolves. It did not,
    for every code, for as long as the codes have existed -- GitHub slugifies the
    WHOLE heading, so `#emb-21` was never `emb-21--docker-daemon-not-reachable`.
    A browser does not report an unknown fragment, it just does not scroll, so
    the links looked fine.
    """
    from installer import errors

    reachable = _reachable_fragments(_troubleshooting_text())
    dead = [
        (code, frag)
        for code in errors.CODES
        for frag in [errors.anchor(code).rsplit("#", 1)[1]]
        if frag not in reachable
    ]
    assert not dead, (
        "these error messages point at fragments that do not exist on the page, "
        f"so the link silently lands the user at the top: {dead}"
    )


def test_anchor_base_points_at_the_file_the_headings_live_in():
    """The printed URL and the headings must not drift apart.

    Moving the catalog is exactly the change that silently turns every error message
    into a dead link, so the path is asserted rather than left to review.
    """
    from installer import errors

    rel = _TROUBLESHOOTING.relative_to(_ROOT).as_posix()
    assert errors.ANCHOR_BASE.endswith(f"/{rel}#"), (
        f"ANCHOR_BASE ({errors.ANCHOR_BASE!r}) does not point at {rel}, which is where "
        "the EMB-nn headings actually are."
    )


def test_install_sh_anchor_matches_the_python_one():
    """install.sh hard-codes the same URL for the codes it raises before Python exists.

    Two copies of one fact: update one and the pre-Python errors point somewhere the
    post-Python errors do not.
    """
    from installer import errors

    line = f'ANCHOR="{errors.ANCHOR_BASE}"'
    assert line in (_ROOT / "install.sh").read_text(encoding="utf-8"), (
        f"install.sh does not carry the same anchor base as installer/errors.py: {line!r}"
    )


def test_troubleshooting_documents_the_unknown_container_row_verbatim():
    """`embeddington-setup --check` can report containers as "unknown — Docker isn't
    answering" (issue #87), and EMB-31 carries the entry explaining that it is NOT that
    error. The entry is keyed on the exact wording, so reword one without the other and a
    user searching for what they saw on screen finds nothing."""
    from installer.cli import _UNKNOWN_CONTAINERS

    assert _UNKNOWN_CONTAINERS in _troubleshooting_text(), (
        f"docs/troubleshooting.md does not contain the doctor's exact wording: "
        f"{_UNKNOWN_CONTAINERS!r}"
    )


# --- the docs' links and pictures ---------------------------------------------------------


def _prose(text):
    """``text`` without its fenced code blocks, so example snippets aren't read as links.

    Args:
        text: markdown source.

    Returns:
        The same text with every ``` / ~~~ fenced block removed.
    """
    kept, fence = [], None
    for line in text.splitlines():
        marker = line.lstrip()[:3]
        if fence is None and marker in ("```", "~~~"):
            fence = marker
        elif fence is not None and marker == fence:
            fence = None
        elif fence is None:
            kept.append(line)
    return "\n".join(kept)


_IMAGE_REF = re.compile(r"!\[[^\]]*\]\(\s*<?([^)\s>]+)>?|<img\b[^>]*\bsrc=\"([^\"]+)\"")
_LINK_REF = re.compile(r"(?<!!)\[[^\]]*\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")


def _is_local(target):
    return not re.match(r"(?i)^(?:[a-z][a-z0-9+.-]*:|#|//)", target)


def _local_targets(doc, pattern):
    """The local files ``doc`` points at through ``pattern``, as (written, resolved) pairs.

    Args:
        doc: a markdown file.
        pattern: _IMAGE_REF or _LINK_REF.

    Returns:
        One pair per reference: the target as written, and the Path it resolves to
        relative to the page (fragment and query dropped). URLs and in-page anchors are
        skipped.
    """
    found = []
    for match in pattern.finditer(_prose(doc.read_text(encoding="utf-8"))):
        target = next(group for group in match.groups() if group)
        if not _is_local(target):
            continue
        path = re.split(r"[#?]", target, maxsplit=1)[0]
        if path:
            found.append((target, (doc.parent / path).resolve()))
    return found


def _picture_pages():
    return [_ROOT / "README.md", _ROOT / "mcp" / "README.md", *sorted(_ROOT.glob("docs/*.md"))]


def test_readme_names_the_embeddington_update_command():
    """`embeddington update` is the everyday way to stay current; the README must say so."""
    assert "embeddington update" in _readme_text()


@pytest.mark.parametrize("page", _picture_pages(), ids=lambda p: p.relative_to(_ROOT).as_posix())
def test_every_picture_a_page_shows_exists(page):
    """A missing picture renders as a broken-image icon with nothing to say what it was."""
    refs = _local_targets(page, _IMAGE_REF)
    missing = [written for written, path in refs if not path.is_file()]
    assert not missing, f"{page.relative_to(_ROOT)} shows pictures not in the repo: {missing}"


def test_the_readme_shows_its_walkthrough_pictures():
    """Not vacuous: the page the pictures are for must actually reference them."""
    shown = {
        Path(written).name
        for written, path in _local_targets(_ROOT / "README.md", _IMAGE_REF)
        if path.parent == _IMAGES.resolve() or path.parent == _IMAGES
    }
    assert len(shown) >= 5, f"README.md references only {sorted(shown)} from docs/images/"


def test_every_file_the_readme_links_to_exists():
    """A dead relative link is a 404 on GitHub; the long-way install guide most of all."""
    targets = _local_targets(_ROOT / "README.md", _LINK_REF)
    dead = [written for written, path in targets if not path.exists()]
    assert not dead, f"README.md links to files that don't exist: {dead}"
    linked = {path for _written, path in targets}
    assert (_ROOT / "docs" / "manual-install.md").resolve() in linked, (
        "README.md no longer links to docs/manual-install.md, the by-hand install"
    )


def visible_text(svg):
    """The words an SVG shows: its text with the markup, styles and spacing taken out.

    Args:
        svg: the SVG document.

    Returns:
        The text content, entities unescaped and runs of whitespace collapsed to one space.
    """
    body = re.sub(r"(?s)<style\b.*?</style>|<!--.*?-->", "", svg)
    text = html.unescape(re.sub(r"<[^>]*>", "", body))
    return re.sub(r"\s+", " ", text).strip()


def identifying_text(svg):
    """What in a picture's visible words could identify the machine that produced it.

    The README's pictures are drawn on a developer's machine; they must show the demo
    machine (/Users/you) and nothing of the real one. Only the words a picture shows are
    searched, not its markup: a login like ``rich`` or ``claude`` is a class name and an
    ordinary word there, and says nothing about the machine.

    Args:
        svg: the file's contents (an SVG, read as text).

    Returns:
        The offending strings, empty when there are none.
    """
    text = visible_text(svg)
    found = [marker for marker in ("/home/", "/root/") if marker in text]
    found += [m.group(0) for m in re.finditer(r'/Users/(?!you/|you")[^/<"\s&]{0,32}', text)]
    host = socket.gethostname()
    if len(host) >= 4 and host in text:
        found.append(host)
    try:
        user = getpass.getuser()
    except (KeyError, OSError):  # no login name to find: nothing to look for
        user = ""
    if len(user) >= 4 and re.search(rf"\b{re.escape(user)}\b", text):
        found.append(user)
    return found


def _committed_pictures():
    return sorted(_IMAGES.glob("*.svg"))


def test_the_install_walkthrough_has_pictures():
    """Guards the next test against passing on an empty folder."""
    assert sorted(_IMAGES.glob("install-*.svg")), f"no install-*.svg in {_IMAGES}"


@pytest.mark.parametrize("svg", _committed_pictures(), ids=lambda p: p.name)
def test_pictures_carry_nothing_from_the_machine_that_drew_them(svg):
    found = identifying_text(svg.read_text(encoding="utf-8"))
    assert not found, (
        f"docs/images/{svg.name} contains machine-identifying text {found}; "
        "regenerate it with scripts/readme_shots.py, which draws the demo machine"
    )


@pytest.mark.parametrize("svg", _committed_pictures(), ids=lambda p: p.name)
def test_pictures_fetch_no_remote_fonts(svg):
    """Rich's SVG export names web fonts on a CDN; the pictures must not fetch anything."""
    text = svg.read_text(encoding="utf-8")
    assert 'url("http' not in text, f"docs/images/{svg.name} still loads a remote font"


def test_identifying_text_reads_the_words_not_the_markup(monkeypatch):
    """A login that is also a class name or an ordinary word must not flag a picture."""
    monkeypatch.setattr(getpass, "getuser", lambda: "rich")
    svg = '<svg><style>.rich { fill: red }</style><text class="rich claude">ok</text></svg>'
    assert identifying_text(svg) == []
    assert identifying_text("<svg><text>logged in as rich</text></svg>") == ["rich"]
    assert identifying_text("<svg><text>see /home/someone/x</text></svg>") == ["/home/"]
    assert identifying_text("<svg><text>/Users/other/x</text></svg>") == ["/Users/other"]


def _embeddington_verbs():
    """Every verb the ``embeddington`` command's own parser knows, read from the parser."""
    import argparse

    from installer import command

    parser = command._build_parser()
    (action,) = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
    return sorted(action.choices)


def _verbs_missing_from(text, verbs):
    """The verbs that never appear as ``embeddington <verb>`` in ``text``."""
    return [v for v in verbs if not re.search(rf"embeddington {re.escape(v)}\b", text)]


def test_readme_names_every_embeddington_verb():
    """Each verb in the command's parser is in the README's table or docs/commands.md."""
    verbs = _embeddington_verbs()
    assert len(verbs) >= 15, f"the parser yielded too few verbs to trust: {verbs}"
    commands = _ROOT / "docs" / "commands.md"
    text = _readme_text() + (commands.read_text(encoding="utf-8") if commands.exists() else "")
    missing = _verbs_missing_from(text, verbs)
    assert not missing, f"README.md / docs/commands.md never name: {missing}"


def test_the_verb_check_goes_red_when_a_verb_is_missing():
    """Not vacuous: drop one verb from the text and the check must name exactly it."""
    verbs = _embeddington_verbs()
    full = "\n".join(f"`embeddington {v}`" for v in verbs)
    assert _verbs_missing_from(full, verbs) == []
    without = full.replace("`embeddington bundle`", "")
    assert _verbs_missing_from(without, verbs) == ["bundle"]
    assert _verbs_missing_from("embeddington statusx", ["status"]) == ["status"]


# --- docs say what the code does (final review M-7, M-8, M-9, M-12, #36) ------------------


def _commands_text():
    return " ".join((_ROOT / "docs" / "commands.md").read_text(encoding="utf-8").split())


def _section(text, code):
    """One troubleshooting entry: from its anchor to the next anchor."""
    start = text.index(f'<a id="{code.lower()}"></a>')
    end = text.find('<a id="', start + 1)
    return " ".join(text[start : end if end > 0 else None].split())


def test_emb35_names_the_compose_command_stop_actually_runs():
    """M-7: `embeddington stop` runs `docker compose stop`; the help must not say `down`,
    which also removes the containers."""
    import inspect

    from installer import stack

    assert '"compose", "stop"' in inspect.getsource(stack.compose_stop)
    entry = _section(_troubleshooting_text(), "EMB-35")
    assert "`docker compose stop`" in entry
    assert "docker compose down" not in entry


def test_emb74_gives_the_fix_the_card_gives():
    """M-8: the bundle always goes in the state folder; there is no other location to pick."""
    entry = _section(_troubleshooting_text(), "EMB-74")
    assert "another location" not in entry
    assert "free" in entry.lower() and "writable" in entry
    assert "`embeddington bundle`" in entry


def test_commands_md_says_status_and_check_have_no_kind():
    """M-9: their documents keep their original shape; only the newer verbs carry `kind`."""
    text = _commands_text()
    lead = text[text.index("## The `--json` documents") : text.index("| Verb")]
    assert "`status` and `check`" in lead and "no `kind`" in lead


def test_commands_md_gives_the_state_folder_in_the_order_the_code_reads_it():
    """M-9: EMBEDDINGTON_HOME, then $XDG_DATA_HOME/embeddington, then the default."""
    from consumer import state_paths

    home = Path("/h")
    assert state_paths.resolve_state_dir(
        {"EMBEDDINGTON_HOME": "/e", "XDG_DATA_HOME": "/x"}, home
    ) == Path("/e")
    assert state_paths.resolve_state_dir({"XDG_DATA_HOME": "/x"}, home) == Path("/x/embeddington")
    text = _commands_text()
    order = [
        text.find("`$EMBEDDINGTON_HOME`"),
        text.find("`$XDG_DATA_HOME/embeddington`"),
        text.find("`~/.local/share/embeddington`"),
    ]
    assert -1 not in order and order == sorted(order), order


def test_commands_md_says_what_uninstall_yes_removes():
    """M-9: --yes alone removes the non-data items without asking; data needs both flags."""
    text = _commands_text()
    entry = text[text.index("`embeddington uninstall`") :]
    entry = entry[: entry.index("## ")]
    for item in (
        "crontab line",
        "MCP registration",
        "command",
        "containers",
        "embed_models",
        "state",
    ):
        assert item in entry, item
    assert "`--yes --really-delete-data`" in entry
    # N-3: --yes alone keeps the clone and never edits Claude Desktop, so the list is
    # "these", not "everything that isn't your data".
    assert "removes these without asking:" in entry
    assert "everything that isn't your data" not in entry


def test_commands_md_says_where_uv_and_the_cache_go():
    """M-12 and #36: installing puts uv in ~/.local/bin; planning uses the cache folder,
    which follows $XDG_CACHE_HOME like the launcher's CACHE."""
    launcher = (_ROOT / "install.sh").read_text(encoding="utf-8")
    assert 'CACHE="${XDG_CACHE_HOME:-$HOME/.cache}/embeddington"' in launcher
    text = _commands_text()
    assert "`~/.local/bin`" in text
    assert "`~/.cache/embeddington`" in text and "`$XDG_CACHE_HOME/embeddington`" in text
