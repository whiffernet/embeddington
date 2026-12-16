"""Engine commands run only through ``ctx.run``, so a front-end can swap the runner."""

import ast
from pathlib import Path

ENGINE = Path(__file__).resolve().parents[3] / "installer" / "engine"

# (file, function) pairs allowed to call subprocess directly. _feed_stdin (the clipboard
# copy) feeds text to a clipboard tool on stdin, which the ctx.run seam cannot do.
ALLOWED_SUBPROCESS = {("bundle.py", "_feed_stdin")}


def _functions(tree):
    """Map each node to the name of its innermost enclosing function (None at module level)."""
    owner = {}

    def walk(node, current):
        for child in ast.iter_child_nodes(node):
            is_def = isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
            name = child.name if is_def else current
            owner[child] = name
            walk(child, name)

    owner[tree] = None
    walk(tree, None)
    return owner


def _is_runner_run_call(node):
    func = node.func
    if not (isinstance(func, ast.Attribute) and func.attr == "run"):
        return False
    target = func.value
    if isinstance(target, ast.Name):
        return target.id == "runner"
    return isinstance(target, ast.Attribute) and target.attr == "runner"


def _violations(path):
    tree = ast.parse(path.read_text(), filename=str(path))
    owner = _functions(tree)
    name = path.name
    found = []
    allowed_here = {fn for f, fn in ALLOWED_SUBPROCESS if f == name}
    for node in ast.walk(tree):
        where = f"{name}:{getattr(node, 'lineno', 0)}"
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "subprocess" and not allowed_here:
                    found.append(f"{where} imports subprocess")
        elif isinstance(node, ast.ImportFrom):
            if node.module == "subprocess" and not allowed_here:
                found.append(f"{where} imports from subprocess")
            if node.module == "installer.runner" and any(a.name == "run" for a in node.names):
                found.append(f"{where} imports installer.runner.run")
        elif isinstance(node, ast.Attribute):
            if isinstance(node.value, ast.Name) and node.value.id == "subprocess":
                if owner.get(node) not in allowed_here:
                    found.append(f"{where} uses subprocess.{node.attr} outside the allow-list")
            if isinstance(node.value, ast.Name) and node.value.id == "os" and node.attr == "system":
                found.append(f"{where} calls os.system")
        elif isinstance(node, ast.Call) and _is_runner_run_call(node):
            found.append(f"{where} calls runner.run directly")
    return found


def test_engine_runs_commands_only_through_ctx_run():
    found = [v for path in sorted(ENGINE.glob("*.py")) for v in _violations(path)]
    assert found == [], "engine modules must call ctx.run:\n" + "\n".join(found)


def test_the_scan_catches_direct_callers(tmp_path):
    bad = tmp_path / "bad.py"
    bad.write_text(
        "import subprocess\nfrom installer.runner import run\n"
        "def f():\n    runner.run(['x'])\n    installer.runner.run(['y'])\n"
    )
    assert len(_violations(bad)) == 4
