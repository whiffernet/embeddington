"""Guard the third-party licence table, the troubleshooting anchors, and the docs' links.

That table is legally load-bearing: it tells a reader that ArangoDB 3.12.4 is
BUSL-1.1 (not open source, no third-party DBaaS) while Qdrant v1.16.3 is
Apache-2.0. Nothing otherwise stops someone bumping an image tag in
docker-compose.yml and leaving the table asserting a licence for a version the
user no longer pulls.

These tests are cheap insurance, not a licence audit. They prove the table names
the versions we actually ship. A human still has to re-read the upstream LICENSE
when a pin moves -- which is exactly the moment these tests fail and force it.

The table lives in docs/licenses.md since the README became a landing page (#175).

The docs' links and pictures are pinned here too: every image a page shows must exist,
every relative link between the README, CONTRIBUTING.md, SECURITY.md and docs/ must land (anchor
included), the README must stay a landing page of 300 lines or fewer, and the install
walkthrough's pictures (docs/images/, made by scripts/readme_shots.py) must carry nothing
from the machine that drew them.

The README's "By the numbers" table is pinned to docs/release-counts.json, the counts
scripts/release_counts.py measured for each release, cell by cell.
"""

import ast
import getpass
import html
import json
import re
import socket
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
_COMPOSE = _ROOT / "consumer" / "docker-compose.yml"
# The troubleshooting catalog lives here, not in the README (#145). The installer
# prints anchors into this file, so its path is part of a user-facing contract.
_TROUBLESHOOTING = _ROOT / "docs" / "troubleshooting.md"
# The third-party licence table moved here from the README (#175).
_LICENSES = _ROOT / "docs" / "licenses.md"
# The install walkthrough's pictures, drawn by scripts/readme_shots.py.
_IMAGES = _ROOT / "docs" / "images"

# image name -> the bolded component label used in the licence table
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
def test_licence_table_names_the_pinned_version(image, component):
    """The version in the licence table must be the one docker actually pulls."""
    tag = _compose_pins()[image]
    row = _component_row(component)
    assert f"`{tag}`" in row, (
        f"docs/licenses.md third-party table says {component} is some version other than "
        f"the pinned {tag!r}. Bump the table -- and re-read the upstream LICENSE "
        f"before you do, because the licence may have changed with the version."
    )


@pytest.mark.parametrize("component,licence", sorted(_LICENCES.items()))
def test_licence_table_states_the_licence(component, licence):
    assert licence in _component_row(component), (
        f"docs/licenses.md third-party table no longer states {licence} for {component}"
    )


def _component_row(component):
    """Return the licence table row for ``component``, from docs/licenses.md.

    Args:
        component: The bolded label, e.g. ``Qdrant``.

    Returns:
        The row's text.

    Raises:
        AssertionError: If no such row exists.
    """
    assert _LICENSES.exists(), f"{_LICENSES.relative_to(_ROOT)} is missing"
    for line in _LICENSES.read_text(encoding="utf-8").splitlines():
        if line.startswith("|") and f"**{component}**" in line:
            return line
    raise AssertionError(f"no third-party table row for {component} in docs/licenses.md")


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

    Headings inside fenced code blocks are not headings (a shell comment such as
    ``# run from: repo root`` makes no anchor), and GitHub numbers a repeated slug:
    the second "Usage" heading on a page is ``usage-1``.

    Args:
        doc: The markdown source.

    Returns:
        The set of ids, from explicit `<a id="...">` / `<a name="...">` anchors and
        from the slugs GitHub derives from headings.
    """
    prose = _prose(doc)
    found = set(re.findall(r'<a\s+(?:id|name)="([^"]+)"', prose))
    seen: dict[str, int] = {}
    for heading in re.findall(r"(?m)^#{1,6}[ \t]+(.+?)[ \t]*$", prose):
        slug = _github_slug(heading)
        repeats = seen.get(slug, 0)
        found.add(slug if repeats == 0 else f"{slug}-{repeats}")
        seen[slug] = repeats + 1
    return found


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


# --- the README is a landing page, and every link between the pages lands (#175) ----------

_HREF = re.compile(r"<a\b[^>]*\bhref=\"([^\"]+)\"")


def _linked_pages():
    """The pages whose relative links must resolve: the README, CONTRIBUTING.md,
    SECURITY.md and docs/."""
    return [
        _ROOT / "README.md",
        _ROOT / "CONTRIBUTING.md",
        _ROOT / "SECURITY.md",
        *sorted(_ROOT.glob("docs/*.md")),
    ]


def _dead_links(page, root=_ROOT):
    """The relative links in ``page`` that land nowhere.

    A link is dead when the file it names does not exist, when it resolves outside
    ``root`` (on GitHub there is nothing above the repo, whatever this machine has
    there), or when its ``#anchor`` names no heading and no explicit anchor in the
    markdown page it points at (a bare ``#anchor`` points into ``page`` itself). URLs
    are skipped, and so is anything in a fenced code block.

    Args:
        page: a markdown file.
        root: the repository the page belongs to.

    Returns:
        The dead targets, as written, in the order they appear.
    """
    prose = _prose(page.read_text(encoding="utf-8"))
    targets = [m.group(1) for m in _LINK_REF.finditer(prose)] + _HREF.findall(prose)
    dead = []
    for target in targets:
        if re.match(r"(?i)^(?:[a-z][a-z0-9+.-]*:|//)", target):
            continue
        path, _, fragment = target.partition("#")
        path = path.split("?", 1)[0]
        resolved = (page.parent / path).resolve() if path else page.resolve()
        if not resolved.is_relative_to(root.resolve()) or not resolved.exists():
            dead.append(target)
        elif fragment and resolved.suffix == ".md":
            if fragment not in _reachable_fragments(resolved.read_text(encoding="utf-8")):
                dead.append(target)
    return dead


@pytest.mark.parametrize("page", _linked_pages(), ids=lambda p: p.relative_to(_ROOT).as_posix())
def test_every_relative_link_resolves(page):
    """A dead link is a 404; a dead anchor is worse, because the page opens at the top and
    nothing says the section the reader was sent to is gone."""
    assert page.is_file(), f"{page.relative_to(_ROOT)} is missing"
    dead = _dead_links(page)
    assert not dead, f"{page.relative_to(_ROOT)} links to nothing: {dead}"


def test_the_link_check_goes_red_on_a_dead_link(tmp_path):
    """Not vacuous: a missing file, a missing anchor and a missing in-page anchor are each
    caught, while good links, URLs and fenced examples are left alone."""
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "target.md").write_text(
        '# Target\n\n## The ArangoDB bit\n\n<a id="emb-99"></a>\n<a name="old-name"></a>\n',
        encoding="utf-8",
    )
    page = tmp_path / "page.md"
    page.write_text(
        "[a](docs/target.md) [b](docs/target.md#the-arangodb-bit) [c](docs/target.md#emb-99)\n"
        "[d](docs/target.md#old-name) [e](#here) [f](https://github.com/ServiceNow/ServiceNowDocs)\n"
        "\n## Here\n\n"
        "[g](docs/missing.md) [h](docs/target.md#no-such-heading) [i](#nowhere)\n"
        "```\n[fenced](docs/also-missing.md)\n# not-a-heading\n```\n"
        "[j](#not-a-heading)\n",
        encoding="utf-8",
    )
    assert _dead_links(page, root=tmp_path) == [
        "docs/missing.md",
        "docs/target.md#no-such-heading",
        "#nowhere",
        "#not-a-heading",
    ]


def test_a_link_out_of_the_repo_is_dead_even_when_the_file_is_there(tmp_path):
    """M-11: `../outside.md` resolves on this machine, but on GitHub there is no above."""
    repo = tmp_path / "repo"
    (repo / "docs").mkdir(parents=True)
    (tmp_path / "outside.md").write_text("# Outside\n", encoding="utf-8")
    (repo / "inside.md").write_text("# Inside\n", encoding="utf-8")
    page = repo / "docs" / "page.md"
    page.write_text("[in](../inside.md) [out](../../outside.md)\n", encoding="utf-8")
    assert _dead_links(page, root=repo) == ["../../outside.md"]


def test_a_repeated_heading_gets_a_numbered_anchor():
    """GitHub numbers repeats, so the second "Usage" is #usage-1; the first stays #usage."""
    assert {"usage", "usage-1"} <= _reachable_fragments("## Usage\n\ntext\n\n## Usage\n")


def test_a_bare_hash_line_makes_no_anchor():
    """M-11: a lone "##" is not a heading, so the line after it is not one either."""
    assert _reachable_fragments("##\nPhantom heading text\n") == set()
    assert _reachable_fragments("## Real\t\n") == {"real"}


def test_readme_shows_how_flags_reach_the_piped_installer():
    """`curl … | bash --plan --json` fails: bash reads `--plan` as its own option. The
    unattended bullet is read by CI, scripts and Claude, which copy it literally."""
    assert "bash -s -- --plan --json" in _readme_text()


def test_readme_is_a_landing_page():
    """#175: the README answers what a new user needs; reference material lives in docs/."""
    lines = len(_readme_text().splitlines())
    assert lines <= 300, (
        f"README.md is {lines} lines; the landing page fits in 300. Move reference "
        "material to a page under docs/ and leave one line that links to it."
    )


def _product_text():
    """What the product shows a person or their Claude: the installer, the updater, the
    scripts, and the shipped slash commands. (mcp/ is synced from elsewhere.)"""
    files = [
        *sorted((_ROOT / "installer").rglob("*.py")),
        *sorted((_ROOT / "consumer").rglob("*.py")),
        *sorted((_ROOT / "scripts").glob("*.py")),
        *sorted((_ROOT / ".claude" / "commands").glob("*.md")),
    ]
    return {path: path.read_text(encoding="utf-8") for path in files}


def test_product_messages_name_pages_that_exist():
    """A message that sends someone to docs/<page>.md is a promise that the page is there."""
    named = {
        (path.relative_to(_ROOT).as_posix(), page)
        for path, text in _product_text().items()
        for page in re.findall(r"\bdocs/[\w-]+\.md\b", text)
    }
    assert named, "no product message names a page under docs/; the check found nothing"
    missing = sorted((src, page) for src, page in named if not (_ROOT / page).is_file())
    assert not missing, f"product messages name pages that don't exist: {missing}"


_README_SECTION = re.compile(r"(?i)\b(?:see|in) the README\b|\bthe README's\b")


def _shown_text(path, text):
    """The parts of a product file a person or their Claude can be shown.

    A shipped slash command is shown whole. In Python that is the string literals
    (implicitly joined pieces count as one, and f-strings count by their fixed text),
    leaving out docstrings and comments: they talk to whoever reads the source.

    Args:
        path: the file.
        text: its contents.

    Returns:
        The shown strings.
    """
    if path.suffix != ".py":
        return [text]
    tree = ast.parse(text)
    docstrings = {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
        and node.body
        and isinstance(node.body[0], ast.Expr)
        and isinstance(node.body[0].value, ast.Constant)
        and isinstance(node.body[0].value.value, str)
    }
    return [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and id(node) not in docstrings
    ]


def _readme_section_pointers(path, text):
    """The shown strings in ``path`` that send someone to a section of the README."""
    return [s for s in _shown_text(path, text) if _README_SECTION.search(s)]


def test_no_product_message_sends_anyone_to_a_readme_section():
    """The README is a landing page (#175): its sections move, so messages name the page."""
    pointing = sorted(
        path.relative_to(_ROOT).as_posix()
        for path, text in _product_text().items()
        if _readme_section_pointers(path, text)
    )
    assert not pointing, f"these still send people to a section of the README: {pointing}"


def test_the_readme_section_guard_goes_red_on_a_planted_message(tmp_path):
    """Not vacuous: a message is caught in each phrasing, split across implicitly joined
    strings or inside an f-string, while a docstring and a comment saying it are not."""
    source = (
        '"""Module docstring: see the README for the layout."""\n'
        "\n"
        "def fail(n):\n"
        '    """In the README: the install section, says the docstring."""\n'
        "    # see the README for why\n"
        '    raise SetupError("EMB-99", "x", "Fix it, then see the "\n'
        '                     "README for the rest.")\n'
        "\n"
        "\n"
        'NOTE = f"{1} things are in the README\'s Configuration section"\n'
        'TIP = "Look in the README under Flags"\n'
    )
    found = _readme_section_pointers(tmp_path / "planted.py", source)
    assert sorted(found) == [
        " things are in the README's Configuration section",
        "Fix it, then see the README for the rest.",
        "Look in the README under Flags",
    ], found
    md = "Run it, then see the README for what's next.\n"
    assert _readme_section_pointers(tmp_path / "planted.md", md) == [md]


def _docs_links_in_product():
    """Every (page, section) a product message links to through ``errors.docs_url``."""
    return sorted(
        {
            (path.relative_to(_ROOT).as_posix(), page, section)
            for path, text in _product_text().items()
            for page, section in re.findall(
                r"docs_url\(\s*['\"]([\w.-]+)['\"]\s*,\s*['\"]([\w-]+)['\"]\s*\)", text
            )
        }
    )


def test_product_links_into_docs_land_on_a_heading():
    """M-8: a message printed from any folder names the page by URL, and the URL's anchor
    must exist, or the page opens at the top and the section looks gone."""
    from installer import errors

    assert errors.ANCHOR_BASE == errors.DOCS_BASE + "troubleshooting.md#"
    links = _docs_links_in_product()
    assert len(links) >= 2, f"too few docs_url() links found to trust the check: {links}"
    dead = [
        (src, page, section)
        for src, page, section in links
        if not (_ROOT / "docs" / page).is_file()
        or section not in _reachable_fragments((_ROOT / "docs" / page).read_text(encoding="utf-8"))
    ]
    assert not dead, f"product messages link to sections that don't exist: {dead}"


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
    """Each verb in the command's parser is named in the README or docs/commands.md."""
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


def test_configuration_md_gives_the_state_folder_in_the_order_the_code_reads_it():
    """M-9: EMBEDDINGTON_HOME, then $XDG_DATA_HOME/embeddington, then the default.

    The order is written once, in configuration.md's state-directory section; the
    other pages link there (#175)."""
    from consumer import state_paths

    home = Path("/h")
    assert state_paths.resolve_state_dir(
        {"EMBEDDINGTON_HOME": "/e", "XDG_DATA_HOME": "/x"}, home
    ) == Path("/e")
    assert state_paths.resolve_state_dir({"XDG_DATA_HOME": "/x"}, home) == Path("/x/embeddington")
    page = (_ROOT / "docs" / "configuration.md").read_text(encoding="utf-8")
    section = page[page.index("## The state directory") :]
    text = " ".join(section[: section.index("\n## ")].split())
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


def test_emb_12_names_both_cache_folders():
    """#184: --plan's downloads follow $XDG_CACHE_HOME, as docs/commands.md says."""
    section = _section(_troubleshooting_text(), "EMB-12")
    assert "`~/.cache/embeddington`" in section
    assert "`$XDG_CACHE_HOME/embeddington`" in section


def test_emb_73_says_the_launcher_refuses_another_users_home():
    """#184: the launcher expands ~ only to your own home and stops on ~name/."""
    launcher = (_ROOT / "install.sh").read_text(encoding="utf-8")
    assert "another user's home" in launcher
    section = _section(_troubleshooting_text(), "EMB-73")
    assert "`~name/`" in section and "`~/`" in section


def test_commands_md_says_what_to_check_in_a_bundle_before_sharing():
    """#184: the bundle's masking is pattern matching, so the entry lists the shapes it
    can't catch, plainly and without promising a fix. #187: the bundle now hides the URL
    credentials run.log hides, so those shapes are off the list; the URL shapes left show
    in run.log too, and the entry links there."""
    text = _commands_text()  # all whitespace folded, so a phrase that wraps still matches
    entry = text[text.index("- `embeddington bundle`") :]
    entry = entry[: entry.index("- `embeddington uninstall`")]
    assert "Check it before you share it." in entry
    for shape in (
        "opens a `{` and the value sits on a later line",
        "split across two lines",
        "base64",
        "a name that doesn't look secret",
        "a password with a space in it",
        "a token with a raw `/` in it",
        "(troubleshooting.md#the-run-log)",
    ):
        assert shape in entry, shape
    for hidden_now in ("another `@` further on", "glued to the end of another"):
        assert hidden_now not in entry, hidden_now
    for promise in ("will be", "future", "soon", "planned"):
        assert promise not in entry.lower(), promise


def test_troubleshooting_says_what_the_run_log_masking_can_catch():
    """#184: run.log's masking is pattern matching, and some credentials read as part of
    a URL. The page says which, and what to do, instead of "nothing secret goes in it",
    and that the launcher's own lines count a password's length in bytes."""
    text = " ".join(_troubleshooting_text().split())
    assert "Nothing secret goes in it" not in text
    for shape in (
        "a password must not hold a space or an `@` with a `/` somewhere after it, a"
        " password longer than 256 characters must not hold `://` or start with `//`, and"
        " a user name or token must not hold a `/`",
        "The lines `install.sh` writes itself, such as the environment bootstrap, count"
        " those 256 in bytes, not characters",
        "such a password can show while still under 256 characters",
        "Percent-encode those characters",
        "or look the file over before you send it",
    ):
        assert shape in text, shape


def test_readme_points_at_the_bundle_check_list():
    """#184: the landing page says the bundle is masked; it links the list of what the
    masking can't catch, which lives under the verbs in docs/commands.md."""
    readme = " ".join(_readme_text().split())
    assert (
        "secrets masked, to paste into your Claude"
        " ([check it before you share it](docs/commands.md#the-verbs))" in readme
    )
    assert "Check it before you share it." in (_ROOT / "docs" / "commands.md").read_text()


# --- the README's per-release counts (issue 179) ----------------------------------------

_RELEASE_COUNTS = _ROOT / "docs" / "release-counts.json"

# Each row of the README's "By the numbers" table, and the field of docs/release-counts.json
# it shows. The labels are pinned as written, so a row can't drift to a different metric.
_COUNT_ROWS = {
    "Vectors (Qdrant chunks, `bge-m3`, 1024-dim)": "points",
    "Entities (graph nodes)": "entities",
    "Relationships / triples (graph edges)": "edges",
    "Entity types": "entity_types",
    "Relationship predicates": "predicates",
    "Avg. relationships per entity": "relationships_per_entity",
}


def _cells(line):
    """The cells of one Markdown table row, stripped."""
    return [cell.strip() for cell in line.strip().strip("|").split("|")]


def _counts_table(readme):
    """The "By the numbers" table: its release columns, and {row label: [cell, ...]}.

    Args:
        readme: the README's text.

    Returns:
        (the column headings after the first, in order; each data row's cells by label).

    Raises:
        AssertionError: the section or its table is missing.
    """
    assert "## By the numbers" in readme, "README.md has no '## By the numbers' section"
    section = readme[readme.index("## By the numbers") :]
    section = section[: section.index("\n## ")]
    lines = [line for line in section.splitlines() if line.lstrip().startswith("|")]
    assert len(lines) >= 3, "the 'By the numbers' section has no table"
    header, rule, *rows = lines
    assert set(rule.replace("|", "").strip()) <= set("-: "), f"not a table rule: {rule!r}"
    columns = [_plain(cell) for cell in _cells(header)[1:]]
    return columns, {_cells(row)[0]: _cells(row)[1:] for row in rows}


def _plain(cell):
    """A cell without its emphasis or its "about" tilde: ``**77,488**`` -> ``77,488``."""
    return cell.replace("*", "").replace("~", "").strip()


def _shown(field, value):
    """How the README writes a measured value: counts with thousands commas, the average as is."""
    return str(value) if field == "relationships_per_entity" else f"{value:,}"


def _count_mismatches(readme, measured):
    """Every way the README's table differs from the measured counts (empty when it matches).

    Args:
        readme: the README's text.
        measured: docs/release-counts.json's ``releases`` object.

    Returns:
        (the mismatches as sentences, how many cells were compared).
    """
    columns, rows = _counts_table(readme)
    problems = []
    if sorted(c.lower() for c in columns) != sorted(measured):
        problems.append(f"the columns are {columns}, the measured releases {sorted(measured)}")
    if sorted(rows) != sorted(_COUNT_ROWS):
        problems.append(f"the rows are {sorted(rows)}, expected {sorted(_COUNT_ROWS)}")
    compared = 0
    for label, cells in rows.items():
        field = _COUNT_ROWS.get(label)
        if field is None:
            continue
        if len(cells) != len(columns):
            problems.append(f"row {label!r} has {len(cells)} cells for {len(columns)} columns")
            continue
        for column, cell in zip(columns, cells, strict=True):
            release = measured.get(column.lower())
            if release is None:
                continue
            compared += 1
            want = _shown(field, release[field])
            if _plain(cell) != want:
                problems.append(f"{column} {label}: README says {cell!r}, measured {want}")
    return problems, compared


def test_readme_release_counts_match_the_measured_file():
    """Issue 179: one column per release, every cell the count scripts/release_counts.py
    measured on real data and wrote to docs/release-counts.json."""
    measured = json.loads(_RELEASE_COUNTS.read_text(encoding="utf-8"))["releases"]
    assert len(measured) >= 3, f"docs/release-counts.json measures too few releases: {measured}"
    problems, compared = _count_mismatches(_readme_text(), measured)
    assert not problems, "README 'By the numbers' disagrees with docs/release-counts.json:\n" + (
        "\n".join(problems)
    )
    assert compared == len(measured) * len(_COUNT_ROWS), f"only {compared} cells were compared"


# --- the single-release feed's last day (issue 179) -------------------------------------
# docs/updates.md is the date's home; the README and the CHANGELOG name it too. Moving the
# date is a find-and-replace, and this keeps one copy from being missed.
_LAST_DAY = re.compile(r"stops updating on\W{0,3}(\d{4}-\d{2}-\d{2})")
_LAST_DAY_PAGES = ("README.md", "CHANGELOG.md", "docs/updates.md")


def _last_days():
    """Map each date the docs give as the single-release feed's last day to its pages."""
    pages = [_ROOT / "README.md", _ROOT / "CHANGELOG.md", *sorted((_ROOT / "docs").glob("*.md"))]
    found = {}
    for page in pages:
        for match in _LAST_DAY.finditer(page.read_text(encoding="utf-8")):
            found.setdefault(match.group(1), set()).add(page.relative_to(_ROOT).as_posix())
    return found


def test_the_single_release_feeds_last_day_is_one_date_everywhere():
    found = _last_days()
    naming = set().union(*found.values()) if found else set()
    missing = sorted(set(_LAST_DAY_PAGES) - naming)
    assert not missing, f"these pages don't name the single-release feed's last day: {missing}"
    assert len(found) == 1, f"the docs give more than one last day: {found}"
