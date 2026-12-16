"""Offline tests for publishers/registry.py, Clash YAML parity, and repository hygiene."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from ref_downloader.config import DEFAULT_PUBLISHER_BYPASS_DOMAINS
from ref_downloader.publishers.registry import (
    detect_platform,
    detect_publisher,
    shorten_journal,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_detect_publisher_member_id_priority_and_subbrands():
    """Crossref member_id takes precedence and disambiguates sub-brands."""
    # SpringerNature member 297 disambiguates Nature / BMC / Palgrave / Springer
    assert detect_publisher("10.1038/s41586-024-00001-1", "Nature", member_id="297") == "nature"
    assert detect_publisher("10.1186/s12915-020-0001-1", "BMC Biology", member_id="297") == "bmc"
    assert detect_publisher("10.1057/s41599-020-0001-1", "Palgrave", member_id="297") == "palgrave"
    assert detect_publisher("10.1007/s12274-020-0001-1", "Nano Research", member_id="297") == "springer"
    # AIP member 317 disambiguates AVS 10.1116
    assert detect_publisher("10.1116/6.0001234", "J. Vac. Sci. Technol. A", member_id="317") == "avs"
    assert detect_publisher("10.1063/5.0001234", "Applied Physics Letters", member_id="317") == "aip"
    # IOP member 266 disambiguates ECS 10.1149
    assert detect_publisher("10.1149/1945-7111/ab1234", "J. Electrochem. Soc.", member_id="266") == "ecs"
    # Member ID rescues unknown/non-standard DOI prefixes
    assert detect_publisher("10.99999/custom", "Unknown Journal", member_id="311") == "wiley"
    assert detect_publisher("10.99999/custom", "Unknown Journal", member_id="316") == "acs"
    assert detect_publisher("10.99999/custom", "Unknown Journal", member_id="78") == "elsevier"
    # Preprint DOI prefix takes priority over parent society member_id (e.g. ACS member 316 on ChemRxiv)
    assert detect_publisher("10.26434/chemrxiv.15000484/v1", member_id="316") == "chemrxiv"
    assert detect_publisher("10.1021/jacs.5c05017", member_id="316") == "acs"


@pytest.mark.parametrize(
    ("doi", "journal", "expected"),
    [
        # P0/P1 regression: anti-hijacking for bare "science", "matter", "electrochem"
        ("10.1093/nsr/nwac001", "National Science Review", "oup"),
        ("10.99999/nsr", "National Science Review", "unknown"),
        ("10.1360/s11426-020-0001-1", "Science China Chemistry", "sciengine"),
        ("10.99999/scichina", "Science China Chemistry", "unknown"),
        ("10.3390/condmat1010001", "Condensed Matter", "mdpi"),
        ("10.99999/condmat", "Condensed Matter", "unknown"),
        ("10.5796/electrochemistry.20-00001", "Electrochemistry", "ecsj"),
        ("10.99999/electrochem", "Electrochemistry", "unknown"),
        ("10.99999/jmca", "Journal of Materials Chemistry A", "unknown"),
        # Canonical exact journal matches still work when prefix is unknown
        ("10.99999/nat", "Nature Energy", "nature"),
        ("10.99999/jacs", "Journal of the American Chemical Society", "acs"),
        ("10.99999/angew", "Angewandte Chemie International Edition", "wiley"),
        ("10.99999/jms", "Journal of Membrane Science", "elsevier"),
        ("10.99999/jps", "Journal of Power Sources", "elsevier"),
        ("10.99999/sci", "Science", "science"),
        ("10.99999/sciadv", "Science Advances", "science"),
        ("10.99999/ccs", "CCS Chemistry", "ccs"),
        ("10.99999/matter", "Matter", "elsevier"),
        ("10.99999/jes", "Journal of the Electrochemical Society", "ecs"),
    ],
)
def test_detect_publisher_anti_hijack_and_canonical_journals(doi: str, journal: str, expected: str):
    assert detect_publisher(doi, journal=journal) == expected


@pytest.mark.parametrize(
    ("publisher", "doi", "url", "expected_platform"),
    [
        ("acs", "10.1021/jacs.5c05017", "", "silverchair"),
        ("oup", "10.1093/nsr/nwac001", "", "silverchair"),
        ("wiley", "10.1002/adma.202100001", "", "atypon"),
        ("ccs", "10.31635/ccschem.024.2024001", "", "atypon"),
        ("elsevier", "10.1016/j.jpowsour.2020.228001", "", "elsevier"),
        ("nature", "10.1038/s41586-024-00001-1", "", "springer"),
        ("iop", "10.1088/1361-6528/ab1234", "", "iop"),
        ("ieee", "10.1109/TPEL.2020.123456", "", "ieee"),
        ("arxiv", "10.48550/arXiv.2401.00001", "", "oa_preprints"),
        ("sciengine", "10.1360/tb-2020-0001", "", "ojs_cn"),
        ("aps", "10.1103/PhysRevLett.120.010101", "", "longtail"),
        ("", "", "https://ieeexplore.ieee.org/document/12345", "ieee"),
        ("", "", "https://www.sciencedirect.com/science/article/pii/S1", "elsevier"),
    ],
)
def test_detect_platform_9_families(publisher: str, doi: str, url: str, expected_platform: str):
    assert detect_platform(publisher=publisher, doi=doi, url=url) == expected_platform


def test_shorten_journal_known_and_fallback():
    assert shorten_journal("Nature Energy") == "NatEnergy"
    assert shorten_journal("Journal of the American Chemical Society") == "JACS"
    assert shorten_journal("National Science Review") == "NatlSciRev"
    assert shorten_journal("") == "Unknown"


def test_clash_yaml_snippet_valid_and_covers_core_publishers():
    yaml_path = REPO_ROOT / "docs" / "clash" / "ref-downloader-academic-direct.yaml"
    assert yaml_path.is_file()
    lines = yaml_path.read_text(encoding="utf-8").splitlines()
    assert any(line.strip() == "payload:" for line in lines)

    domains: set[str] = set()
    for line in lines:
        m = re.match(r"^\s*-\s*DOMAIN-SUFFIX,([A-Za-z0-9.-]+)\s*$", line)
        if m:
            domains.add(m.group(1).lower())

    assert len(domains) >= 50
    for required in (
        "doi.org",
        "sciencedirect.com",
        "wiley.com",
        "acs.org",
        "rsc.org",
        "springer.com",
        "nature.com",
        "iop.org",
        "ieeexplore.ieee.org",
        "aps.org",
        "science.org",
    ):
        assert required in domains

    # Every domain in the Clash snippet should match DEFAULT_PUBLISHER_BYPASS_DOMAINS
    default_set = {d.lower() for d in DEFAULT_PUBLISHER_BYPASS_DOMAINS}
    assert default_set.issubset(domains)


def test_repo_has_zero_personal_or_institutional_leaks():
    """Verify tracked source/config/doc/test files contain zero personal paths, emails, or hardcoded SSO leaks."""
    import tomllib

    # Generic structural leak detectors (no real personal/university literals embedded)
    win_user_re = re.compile(
        r"[A-Za-z]:\\\\?Users\\\\?(?!(?:YourName|you|<USER>|<you>|user|example|runner|admin|alice|bob)\b)[A-Za-z0-9._-]+",
        re.IGNORECASE,
    )
    drive_path_re = re.compile(
        r"(?<![A-Za-z])[DEF]:\\\\?(?!(?:YourName|<)[A-Za-z0-9_<>.]*)[A-Za-z0-9_\u4e00-\u9fff]",
        re.IGNORECASE,
    )
    edu_cn_host_re = re.compile(r"\b[a-z0-9-]+\.[a-z0-9-]+\.edu\.cn\b", re.IGNORECASE)
    personal_email_re = re.compile(
        r"\b[A-Za-z0-9._%+-]+@(?:gmail|qq|163|126|outlook|hotmail|icloud)\.com\b",
        re.IGNORECASE,
    )

    scan_roots = [
        REPO_ROOT / "src",
        REPO_ROOT / "docs",
        REPO_ROOT / "skills" / "ref-downloader",
        REPO_ROOT / "benchmarks",
        REPO_ROOT / "tests",
        REPO_ROOT / "pyproject.toml",
        REPO_ROOT / "README.md",
        REPO_ROOT / "README.zh.md",
        REPO_ROOT / "SECURITY.md",
        REPO_ROOT / "CONTRIBUTING.md",
    ]
    files_to_scan: list[Path] = []
    for root in scan_roots:
        if root.is_file():
            files_to_scan.append(root)
        elif root.is_dir():
            for p in root.rglob("*"):
                if (
                    p.is_file()
                    and "__pycache__" not in p.parts
                    and not p.name.endswith(".local.toml")
                    and p.name != "alpine.min.js"
                    and p.suffix in {".py", ".toml", ".yaml", ".yml", ".md", ".html"}
                ):
                    files_to_scan.append(p)

    violations: list[str] = []
    for path in files_to_scan:
        rel = path.relative_to(REPO_ROOT).as_posix()
        text = path.read_text(encoding="utf-8", errors="ignore")
        for label, rx in (
            ("win_user_path", win_user_re),
            ("local_drive_path", drive_path_re),
            ("edu_cn_host", edu_cn_host_re),
            ("personal_email", personal_email_re),
        ):
            m = rx.search(text)
            if m:
                violations.append(f"{rel}: [{label}] matched {m.group(0)!r}")

    assert violations == []

    # Verify config.example.toml ships with clean neutral defaults
    example_cfg = tomllib.loads((REPO_ROOT / "skills" / "ref-downloader" / "config.example.toml").read_text(encoding="utf-8"))
    assert example_cfg["crossref"]["mailto"] == "your.email@example.com"
    assert example_cfg["zotero"]["db_path"] == ""
    assert example_cfg["zotero"]["storage_dir"] == ""
    assert example_cfg["zotero"]["base_attachment_path"] == ""
    for key in ("auth_hosts", "auth_url_fragments", "auth_page_titles", "auth_loading_titles", "ignored_access_dois"):
        assert example_cfg["institution"][key] == []
    assert example_cfg["user"]["verified_no_si_dois"] == []

    # Regression guard: .gitignore must never accidentally ignore src/ref_downloader/export/manifest.py
    gitignore_lines = [
        ln.strip()
        for ln in (REPO_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
        if ln.strip() and not ln.strip().startswith("#")
    ]
    assert "manifest.*" not in gitignore_lines
    assert (REPO_ROOT / "src" / "ref_downloader" / "export" / "manifest.py").is_file()


def test_no_undefined_names_across_src():
    """AST static check ensuring zero undefined runtime names (NameError traps) in src/ref_downloader/."""
    import ast
    import builtins

    builtin_names = set(dir(builtins)) | {
        "__name__",
        "__file__",
        "__doc__",
        "__package__",
        "__spec__",
        "__all__",
        "__builtins__",
        "__annotations__",
    }

    def _target_names(node: ast.AST) -> set[str]:
        names: set[str] = set()
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, (ast.Tuple, ast.List)):
            for elt in node.elts:
                names |= _target_names(elt)
        elif isinstance(node, ast.Starred):
            names |= _target_names(node.value)
        return names

    def _collect_scope_bindings(stmts: list[ast.stmt]) -> set[str]:
        bound: set[str] = set()
        stack: list[ast.AST] = list(stmts)
        while stack:
            cur = stack.pop()
            if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                bound.add(cur.name)
                continue
            if isinstance(cur, ast.Import):
                for alias in cur.names:
                    bound.add(alias.asname or alias.name.split(".", 1)[0])
            elif isinstance(cur, ast.ImportFrom):
                for alias in cur.names:
                    if alias.name != "*":
                        bound.add(alias.asname or alias.name)
            elif isinstance(cur, ast.Assign):
                for t in cur.targets:
                    bound |= _target_names(t)
            elif isinstance(cur, ast.AnnAssign):
                if cur.value is not None:
                    bound |= _target_names(cur.target)
            elif isinstance(cur, ast.AugAssign):
                bound |= _target_names(cur.target)
            elif isinstance(cur, (ast.For, ast.AsyncFor)):
                bound |= _target_names(cur.target)
                stack.extend(cur.body + cur.orelse)
            elif isinstance(cur, (ast.With, ast.AsyncWith)):
                for item in cur.items:
                    if item.optional_vars is not None:
                        bound |= _target_names(item.optional_vars)
                stack.extend(cur.body)
            elif isinstance(cur, ast.ExceptHandler):
                if cur.name:
                    bound.add(cur.name)
                stack.extend(cur.body)
            elif isinstance(cur, ast.Try):
                stack.extend(cur.body + cur.orelse + cur.finalbody)
                for h in cur.handlers:
                    stack.append(h)
            elif isinstance(cur, ast.If):
                stack.extend(cur.body + cur.orelse)
            elif isinstance(cur, ast.While):
                stack.extend(cur.body + cur.orelse)
            elif isinstance(cur, ast.Match):
                for case in cur.cases:
                    stack.extend(case.body)
            elif isinstance(cur, ast.NamedExpr):
                bound.add(cur.target.id)
            if isinstance(cur, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.Return, ast.Expr, ast.If, ast.While, ast.For, ast.AsyncFor)):
                for child in ast.walk(cur):
                    if isinstance(child, ast.NamedExpr):
                        bound.add(child.target.id)
        return bound

    def _check_block(
        stmts: list[ast.stmt],
        enclosing_scopes: list[set[str]],
        local_bound: set[str],
        rel_path: str,
        errors: list[str],
        *,
        future_annotations: bool,
        is_class_body: bool = False,
    ) -> None:
        visible = set(builtin_names) | local_bound
        for sc in enclosing_scopes:
            visible |= sc

        def _visit_expr(node: Optional[ast.AST], scope_vars: set[str]) -> None:
            if node is None:
                return
            if isinstance(node, ast.Name):
                if isinstance(node.ctx, ast.Load) and node.id not in scope_vars:
                    errors.append(f"{rel_path}:{node.lineno}: undefined name {node.id!r}")
                return
            if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
                comp_vars = set(scope_vars)
                for idx, gen in enumerate(node.generators):
                    _visit_expr(gen.iter, scope_vars if idx == 0 else comp_vars)
                    comp_vars |= _target_names(gen.target)
                    for if_expr in gen.ifs:
                        _visit_expr(if_expr, comp_vars)
                if isinstance(node, ast.DictComp):
                    _visit_expr(node.key, comp_vars)
                    _visit_expr(node.value, comp_vars)
                else:
                    _visit_expr(node.elt, comp_vars)
                return
            if isinstance(node, ast.Lambda):
                lam_vars = set(scope_vars)
                for d in node.args.defaults:
                    _visit_expr(d, scope_vars)
                for d in node.args.kw_defaults:
                    _visit_expr(d, scope_vars)
                for a in node.args.posonlyargs + node.args.args + node.args.kwonlyargs:
                    lam_vars.add(a.arg)
                if node.args.vararg:
                    lam_vars.add(node.args.vararg.arg)
                if node.args.kwarg:
                    lam_vars.add(node.args.kwarg.arg)
                _visit_expr(node.body, lam_vars)
                return
            if isinstance(node, ast.NamedExpr):
                _visit_expr(node.value, scope_vars)
                return
            for child in ast.iter_child_nodes(node):
                _visit_expr(child, scope_vars)

        def _visit_stmt(stmt: ast.stmt) -> None:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for dec in stmt.decorator_list:
                    _visit_expr(dec, visible)
                for d in stmt.args.defaults:
                    _visit_expr(d, visible)
                for d in stmt.args.kw_defaults:
                    _visit_expr(d, visible)
                if not future_annotations:
                    for a in stmt.args.posonlyargs + stmt.args.args + stmt.args.kwonlyargs:
                        _visit_expr(a.annotation, visible)
                    _visit_expr(stmt.returns, visible)
                fn_params = {a.arg for a in stmt.args.posonlyargs + stmt.args.args + stmt.args.kwonlyargs}
                if stmt.args.vararg:
                    fn_params.add(stmt.args.vararg.arg)
                if stmt.args.kwarg:
                    fn_params.add(stmt.args.kwarg.arg)
                fn_local = fn_params | _collect_scope_bindings(stmt.body)
                next_enclosing = enclosing_scopes if is_class_body else (enclosing_scopes + [local_bound])
                _check_block(
                    stmt.body,
                    next_enclosing,
                    fn_local,
                    rel_path,
                    errors,
                    future_annotations=future_annotations,
                )
            elif isinstance(stmt, ast.ClassDef):
                for dec in stmt.decorator_list:
                    _visit_expr(dec, visible)
                for base in stmt.bases:
                    _visit_expr(base, visible)
                for kw in stmt.keywords:
                    _visit_expr(kw.value, visible)
                cls_local = _collect_scope_bindings(stmt.body)
                next_enclosing = enclosing_scopes if is_class_body else (enclosing_scopes + [local_bound])
                _check_block(
                    stmt.body,
                    next_enclosing,
                    cls_local,
                    rel_path,
                    errors,
                    future_annotations=future_annotations,
                    is_class_body=True,
                )
            elif isinstance(stmt, ast.AnnAssign):
                if not future_annotations:
                    _visit_expr(stmt.annotation, visible)
                _visit_expr(stmt.value, visible)
            elif isinstance(stmt, (ast.Import, ast.ImportFrom, ast.Global, ast.Nonlocal, ast.Pass, ast.Break, ast.Continue)):
                return
            elif isinstance(stmt, ast.For):
                _visit_expr(stmt.iter, visible)
                for s in stmt.body + stmt.orelse:
                    _visit_stmt(s)
            elif isinstance(stmt, ast.AsyncFor):
                _visit_expr(stmt.iter, visible)
                for s in stmt.body + stmt.orelse:
                    _visit_stmt(s)
            elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                for item in stmt.items:
                    _visit_expr(item.context_expr, visible)
                for s in stmt.body:
                    _visit_stmt(s)
            elif isinstance(stmt, ast.If):
                _visit_expr(stmt.test, visible)
                for s in stmt.body + stmt.orelse:
                    _visit_stmt(s)
            elif isinstance(stmt, ast.While):
                _visit_expr(stmt.test, visible)
                for s in stmt.body + stmt.orelse:
                    _visit_stmt(s)
            elif isinstance(stmt, ast.Try):
                for s in stmt.body + stmt.orelse + stmt.finalbody:
                    _visit_stmt(s)
                for h in stmt.handlers:
                    _visit_expr(h.type, visible)
                    for s in h.body:
                        _visit_stmt(s)
            elif isinstance(stmt, ast.Match):
                _visit_expr(stmt.subject, visible)
                for case in stmt.cases:
                    _visit_expr(case.guard, visible)
                    for s in case.body:
                        _visit_stmt(s)
            else:
                for child in ast.iter_child_nodes(stmt):
                    _visit_expr(child, visible)

        for s in stmts:
            _visit_stmt(s)

    src_root = REPO_ROOT / "src" / "ref_downloader"
    errors: list[str] = []
    py_files = sorted(src_root.rglob("*.py"))
    assert len(py_files) >= 20

    for py_file in py_files:
        text = py_file.read_text(encoding="utf-8")
        tree = ast.parse(text, filename=str(py_file))
        future_ann = any(
            isinstance(n, ast.ImportFrom) and n.module == "__future__" and any(a.name == "annotations" for a in n.names)
            for n in tree.body
        )
        mod_bound = _collect_scope_bindings(tree.body)
        rel = py_file.relative_to(REPO_ROOT).as_posix()
        _check_block(tree.body, [], mod_bound, rel, errors, future_annotations=future_ann)

    assert errors == []

