"""Offline security & structure lint for .github/workflows/*.yml.

Uses PyYAML when installed and falls back to a tiny stdlib-only YAML subset
parser so the checks always run offline with zero external dependencies.
Guards: pinned 40-hex action SHAs, minimal top-level and per-job permissions,
no secrets in the untrusted build job, and no ${{ }} interpolation inside run:.
"""
import re
import unittest
from pathlib import Path

try:
    import yaml as _pyyaml  # type: ignore[import-not-found]
except ImportError:
    _pyyaml = None

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"

KEY_RE = re.compile(r"^([A-Za-z0-9_.-]+):(?:\s+(.*)|\s*)$")
PINNED_ACTION_RE = re.compile(r"^actions/[A-Za-z0-9_.-]+@[0-9a-f]{40}$")
EXPR_RE = re.compile(r"\$\{\{.*?\}\}", re.DOTALL)
SECRET_REF_RE = re.compile(r"\bsecrets\.[A-Za-z_][A-Za-z0-9_]*")

ALLOWED_PERM_SCOPES = {"contents", "actions"}
ALLOWED_PERM_LEVELS = {"read", "write", "none"}
READ_ONLY_JOBS = {"test", "plan", "build"}


def _strip_inline_comment(s: str) -> str:
    """Strip an unquoted YAML `# ...` comment (must start string or follow whitespace)."""
    in_sq = False
    in_dq = False
    escaped = False
    for i, ch in enumerate(s):
        if escaped:
            escaped = False
            continue
        if in_dq:
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_dq = False
            continue
        if in_sq:
            if ch == "'":
                in_sq = False
            continue
        if ch == '"':
            in_dq = True
        elif ch == "'":
            in_sq = True
        elif ch == "#" and (i == 0 or s[i - 1].isspace()):
            return s[:i].rstrip()
    return s


def _is_single_quoted_token(s: str, quote: str) -> bool:
    if len(s) < 2 or s[0] != quote or s[-1] != quote:
        return False
    escaped = False
    for i in range(1, len(s) - 1):
        ch = s[i]
        if quote == '"' and escaped:
            escaped = False
            continue
        if quote == '"' and ch == "\\":
            escaped = True
            continue
        if ch == quote:
            return False
    return not escaped


def _split_flow_items(inner: str):
    items = []
    cur = []
    in_sq = False
    in_dq = False
    depth = 0
    for ch in inner:
        if in_dq:
            cur.append(ch)
            if ch == '"':
                in_dq = False
            continue
        if in_sq:
            cur.append(ch)
            if ch == "'":
                in_sq = False
            continue
        if ch == '"':
            in_dq = True
            cur.append(ch)
        elif ch == "'":
            in_sq = True
            cur.append(ch)
        elif ch in "[{":
            depth += 1
            cur.append(ch)
        elif ch in "]}":
            depth -= 1
            cur.append(ch)
        elif ch == "," and depth == 0:
            items.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    tail = "".join(cur).strip()
    if tail:
        items.append(tail)
    return items


def _parse_scalar(raw: str):
    s = raw.strip()
    if s == "{}":
        return {}
    if s == "[]":
        return []
    if s.startswith("[") and s.endswith("]"):
        return [_parse_scalar(x) for x in _split_flow_items(s[1:-1])]
    if s.startswith("{") and s.endswith("}"):
        out = {}
        for pair in _split_flow_items(s[1:-1]):
            k, sep, v = pair.partition(":")
            if not sep:
                raise ValueError(f"invalid flow mapping entry: {pair!r}")
            out[k.strip()] = _parse_scalar(v)
        return out
    if _is_single_quoted_token(s, '"') or _is_single_quoted_token(s, "'"):
        return s[1:-1]
    if s == "true":
        return True
    if s == "false":
        return False
    if s in ("null", "~", ""):
        return None
    if re.fullmatch(r"-?[0-9]+", s):
        return int(s)
    return s


def _next_nonempty(lines, idx: int) -> int:
    while idx < len(lines):
        stripped = lines[idx].lstrip(" ")
        if stripped and not stripped.startswith("#"):
            break
        idx += 1
    return idx


def _read_block_scalar(lines, idx: int, parent_indent: int):
    raw_lines = []
    block_indent = None
    while idx < len(lines):
        ln = lines[idx]
        if not ln.strip():
            raw_lines.append("")
            idx += 1
            continue
        ind = len(ln) - len(ln.lstrip(" "))
        if ind <= parent_indent:
            break
        if block_indent is None:
            block_indent = ind
        raw_lines.append(ln[min(ind, block_indent):])
        idx += 1
    while raw_lines and raw_lines[-1] == "":
        raw_lines.pop()
    return "\n".join(raw_lines), idx


def _parse_node(lines, idx: int, min_indent: int):
    idx = _next_nonempty(lines, idx)
    if idx >= len(lines):
        return None, idx
    ind = len(lines[idx]) - len(lines[idx].lstrip(" "))
    if ind < min_indent:
        return None, idx
    stripped = lines[idx][ind:]
    if stripped == "-" or stripped.startswith("- "):
        return _parse_seq(lines, idx, ind)
    return _parse_map_into({}, lines, idx, ind)


def _parse_seq(lines, idx: int, seq_indent: int):
    items = []
    while idx < len(lines):
        idx = _next_nonempty(lines, idx)
        if idx >= len(lines):
            break
        ind = len(lines[idx]) - len(lines[idx].lstrip(" "))
        if ind != seq_indent:
            break
        s = lines[idx][ind:]
        if not (s == "-" or s.startswith("- ")):
            break
        rest = s[2:] if s.startswith("- ") else ""
        item_indent = ind + 2
        rest_nc = _strip_inline_comment(rest).strip()
        if rest_nc == "":
            val, idx = _parse_node(lines, idx + 1, item_indent)
            items.append(val)
            continue
        m = KEY_RE.match(rest_nc)
        if m:
            k, v = m.group(1), (m.group(2) or "").strip()
            obj = {}
            if v in ("|", "|-", "|+", ">", ">-", ">+"):
                obj[k], idx = _read_block_scalar(lines, idx + 1, item_indent)
            elif v == "":
                nxt = _next_nonempty(lines, idx + 1)
                if nxt < len(lines) and (len(lines[nxt]) - len(lines[nxt].lstrip(" "))) > item_indent:
                    obj[k], idx = _parse_node(lines, nxt, item_indent + 1)
                else:
                    obj[k] = None
                    idx += 1
            else:
                obj[k] = _parse_scalar(v)
                idx += 1
            obj, idx = _parse_map_into(obj, lines, idx, item_indent)
            items.append(obj)
        else:
            items.append(_parse_scalar(rest_nc))
            idx += 1
    return items, idx


def _parse_map_into(mapping: dict, lines, idx: int, map_indent: int):
    while idx < len(lines):
        idx = _next_nonempty(lines, idx)
        if idx >= len(lines):
            break
        ind = len(lines[idx]) - len(lines[idx].lstrip(" "))
        if ind != map_indent:
            break
        raw = _strip_inline_comment(lines[idx][ind:]).strip()
        m = KEY_RE.match(raw)
        if not m:
            raise ValueError(f"invalid YAML mapping line {idx + 1}: {lines[idx]!r}")
        k, v = m.group(1), (m.group(2) or "").strip()
        if v in ("|", "|-", "|+", ">", ">-", ">+"):
            mapping[k], idx = _read_block_scalar(lines, idx + 1, map_indent)
        elif v == "":
            nxt = _next_nonempty(lines, idx + 1)
            if nxt < len(lines) and (len(lines[nxt]) - len(lines[nxt].lstrip(" "))) > map_indent:
                mapping[k], idx = _parse_node(lines, nxt, map_indent + 1)
            else:
                mapping[k] = None
                idx += 1
        else:
            mapping[k] = _parse_scalar(v)
            idx += 1
    return mapping, idx


def parse_yaml_stdlib(text: str):
    """Parse the GitHub Actions YAML subset using Python stdlib only."""
    lines = text.splitlines()
    for i, ln in enumerate(lines, start=1):
        if "\t" in ln[:len(ln) - len(ln.lstrip())]:
            raise ValueError(f"tab indentation not allowed in YAML (line {i})")
    doc, _ = _parse_node(lines, 0, 0)
    if not isinstance(doc, dict):
        raise ValueError("workflow document root must be a mapping")
    return doc


def parse_workflow(text: str):
    if _pyyaml is not None:
        doc = _pyyaml.safe_load(text)
        if not isinstance(doc, dict):
            raise ValueError("workflow document root must be a mapping")
        return doc
    return parse_yaml_stdlib(text)


def lint_workflow_doc(doc: dict, source_name: str = "<workflow>"):
    """Return a list of security/policy violation strings for a parsed workflow."""
    errors = []

    if "permissions" not in doc:
        errors.append(f"{source_name}: missing top-level permissions: {{}}")
    elif doc["permissions"] != {}:
        errors.append(f"{source_name}: top-level permissions must be empty {{}}, got {doc['permissions']!r}")

    jobs = doc.get("jobs")
    if not isinstance(jobs, dict) or not jobs:
        errors.append(f"{source_name}: missing or empty jobs mapping")
        return errors

    for job_name, job in jobs.items():
        if not isinstance(job, dict):
            errors.append(f"{source_name}: job {job_name!r} must be a mapping")
            continue

        perms = job.get("permissions")
        if not isinstance(perms, dict) or not perms:
            errors.append(f"{source_name}: job {job_name!r} must declare explicit minimal permissions mapping")
        else:
            for scope, level in perms.items():
                if scope not in ALLOWED_PERM_SCOPES:
                    errors.append(f"{source_name}: job {job_name!r} requests unapproved scope {scope!r}")
                if level not in ALLOWED_PERM_LEVELS:
                    errors.append(f"{source_name}: job {job_name!r} has invalid permission level {level!r} for {scope!r}")
            if job_name in READ_ONLY_JOBS and perms != {"contents": "read"}:
                errors.append(
                    f"{source_name}: read-only job {job_name!r} must have permissions {{'contents': 'read'}}, got {perms!r}"
                )

        if job_name == "build":
            # Foreign PKGBUILD execution must never receive repository secrets.
            for val in _iter_strings(job):
                if SECRET_REF_RE.search(val):
                    errors.append(f"{source_name}: build job must not reference secrets ({val!r})")

        steps = job.get("steps")
        if not isinstance(steps, list) or not steps:
            errors.append(f"{source_name}: job {job_name!r} must have a non-empty steps list")
            continue

        for idx, step in enumerate(steps):
            if not isinstance(step, dict):
                errors.append(f"{source_name}: job {job_name!r} step {idx} must be a mapping")
                continue
            uses = step.get("uses")
            if uses is not None:
                if not isinstance(uses, str) or not PINNED_ACTION_RE.fullmatch(uses):
                    errors.append(
                        f"{source_name}: job {job_name!r} step {idx} uses unpinned or non-first-party action {uses!r}"
                    )
            run = step.get("run")
            if run is not None:
                if not isinstance(run, str):
                    errors.append(f"{source_name}: job {job_name!r} step {idx} run must be a string")
                else:
                    found = EXPR_RE.findall(run)
                    if found:
                        errors.append(
                            f"{source_name}: job {job_name!r} step {idx} interpolates ${{{{ }}}} inside run: {found!r}"
                        )
    return errors


def _iter_strings(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(k, str):
                yield k
            yield from _iter_strings(v)
    elif isinstance(obj, list):
        for item in obj:
            yield from _iter_strings(item)


class TestWorkflowLint(unittest.TestCase):
    def _workflow_files(self):
        files = sorted(
            p for p in WORKFLOWS_DIR.iterdir()
            if p.is_file() and p.suffix in (".yml", ".yaml")
        )
        self.assertTrue(files, f"no workflow YAML files found under {WORKFLOWS_DIR}")
        return files

    def test_workflows_parse_with_stdlib_and_optional_pyyaml(self):
        for wf in self._workflow_files():
            text = wf.read_text(encoding="utf-8")
            std_doc = parse_yaml_stdlib(text)
            self.assertIn("jobs", std_doc, wf.name)
            self.assertEqual(std_doc.get("permissions"), {}, wf.name)
            if _pyyaml is not None:
                py_doc = _pyyaml.safe_load(text)
                self.assertEqual(sorted(std_doc["jobs"].keys()), sorted(py_doc["jobs"].keys()), wf.name)
                for jname in std_doc["jobs"]:
                    self.assertEqual(
                        std_doc["jobs"][jname].get("permissions"),
                        py_doc["jobs"][jname].get("permissions"),
                        f"{wf.name}:{jname}",
                    )
                    std_steps = std_doc["jobs"][jname].get("steps", [])
                    py_steps = py_doc["jobs"][jname].get("steps", [])
                    self.assertEqual(len(std_steps), len(py_steps), f"{wf.name}:{jname}")
                    for ss, ps in zip(std_steps, py_steps):
                        self.assertEqual(ss.get("uses"), ps.get("uses"), f"{wf.name}:{jname}")
                        self.assertEqual(
                            (ss.get("run") or "").strip(),
                            (ps.get("run") or "").strip(),
                            f"{wf.name}:{jname}",
                        )

    def test_repo_workflows_pass_all_security_lint_checks(self):
        for wf in self._workflow_files():
            text = wf.read_text(encoding="utf-8")
            doc = parse_workflow(text)
            errors = lint_workflow_doc(doc, wf.name)
            self.assertEqual(errors, [], f"workflow lint violations in {wf.name}:\n" + "\n".join(errors))

            # Also verify stdlib parser catches the exact same zero-error verdict.
            std_errors = lint_workflow_doc(parse_yaml_stdlib(text), wf.name)
            self.assertEqual(std_errors, [], f"stdlib lint violations in {wf.name}:\n" + "\n".join(std_errors))

    def test_build_workflow_expected_jobs_and_pinned_actions(self):
        build_yml = WORKFLOWS_DIR / "build.yml"
        self.assertTrue(build_yml.is_file())
        doc = parse_yaml_stdlib(build_yml.read_text(encoding="utf-8"))
        jobs = doc["jobs"]
        self.assertEqual(set(jobs.keys()), {"keepalive", "test", "plan", "prune", "build", "publish"})
        self.assertEqual(jobs["plan"]["permissions"], {"contents": "read"})
        self.assertEqual(jobs["test"]["permissions"], {"contents": "read"})

        # Gate: without a passed test job only the hourly schedule may plan, and everything else needs plan.
        self.assertEqual(jobs["test"]["if"], "github.event_name != 'schedule'")
        self.assertEqual(jobs["plan"]["needs"], "test")
        self.assertIn("needs.test.result == 'success' || github.event_name == 'schedule'", jobs["plan"]["if"])
        for job in ("prune", "build", "publish"):
            self.assertIn("plan", jobs[job]["needs"])
            self.assertIn("!cancelled()", jobs[job]["if"])   # else skipped along with the skipped test job
            self.assertIn("needs.plan.result == 'success'", jobs[job]["if"])
        self.assertEqual(jobs["build"]["permissions"], {"contents": "read"})
        self.assertEqual(jobs["prune"]["permissions"], {"contents": "write"})
        self.assertEqual(jobs["publish"]["permissions"], {"contents": "write", "actions": "read"})

        uses_refs = [
            step["uses"]
            for job in jobs.values()
            for step in job["steps"]
            if "uses" in step
        ]
        self.assertGreaterEqual(len(uses_refs), 7)
        for ref in uses_refs:
            self.assertRegex(ref, PINNED_ACTION_RE)

    def test_lint_rejects_unpinned_actions_excessive_perms_secrets_and_run_interpolation(self):
        cases = [
            (
                "tag_pinned_action",
                "name: bad\npermissions: {}\njobs:\n  plan:\n    permissions:\n      contents: read\n    steps:\n"
                "      - uses: actions/checkout@v4\n",
                "unpinned",
            ),
            (
                "short_sha_action",
                "name: bad\npermissions: {}\njobs:\n  plan:\n    permissions:\n      contents: read\n    steps:\n"
                "      - uses: actions/checkout@3d3c42e\n",
                "unpinned",
            ),
            (
                "third_party_action",
                "name: bad\npermissions: {}\njobs:\n  plan:\n    permissions:\n      contents: read\n    steps:\n"
                "      - uses: evil/action@3d3c42e5aac5ba805825da76410c181273ba90b1\n",
                "non-first-party",
            ),
            (
                "missing_top_level_permissions",
                "name: bad\njobs:\n  plan:\n    permissions:\n      contents: read\n    steps:\n"
                "      - run: echo ok\n",
                "missing top-level permissions",
            ),
            (
                "top_level_write_all",
                "name: bad\npermissions: write-all\njobs:\n  plan:\n    permissions:\n      contents: read\n"
                "    steps:\n      - run: echo ok\n",
                "top-level permissions must be empty",
            ),
            (
                "build_job_contents_write",
                "name: bad\npermissions: {}\njobs:\n  build:\n    permissions:\n      contents: write\n"
                "    steps:\n      - run: echo ok\n",
                "read-only job 'build'",
            ),
            (
                "build_job_references_secret",
                "name: bad\npermissions: {}\njobs:\n  build:\n    permissions:\n      contents: read\n"
                "    steps:\n      - env:\n          K: ${{ secrets.GPG_PRIVATE_KEY }}\n        run: echo ok\n",
                "must not reference secrets",
            ),
            (
                "untrusted_interpolation_in_inline_run",
                "name: bad\npermissions: {}\njobs:\n  build:\n    permissions:\n      contents: read\n"
                "    steps:\n      - run: bash ./build.sh ${{ matrix.pkg.base }}\n",
                "interpolates",
            ),
            (
                "untrusted_interpolation_in_block_run",
                "name: bad\npermissions: {}\njobs:\n  plan:\n    permissions:\n      contents: read\n"
                "    steps:\n      - run: |\n          echo \"${{ github.event.head_commit.message }}\"\n",
                "interpolates",
            ),
        ]
        for label, yaml_text, expected_substr in cases:
            doc = parse_yaml_stdlib(yaml_text)
            errors = lint_workflow_doc(doc, label)
            self.assertTrue(errors, f"expected lint failure for {label}")
            self.assertTrue(
                any(expected_substr in err for err in errors),
                f"{label}: expected {expected_substr!r} in {errors!r}",
            )


if __name__ == "__main__":
    unittest.main()
