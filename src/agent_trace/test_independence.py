"""File-level evidence for who wrote tests, independent of validation status."""

from __future__ import annotations

from collections import defaultdict
import posixpath
import re
from typing import Any, Callable, Sequence

from .coverage_report import is_code_path, is_test_path
from .event_data import event_paths, is_edit
from .external_evidence import ExternalEvidence
from .models import TraceEvent
from .pr_comment import _is_apply_patch, _patch_targets, _unapplied_patches
from .redact import redact_value
from .runner_summary import _ANSI_RE, output_text
from .session_paths import absolute_cwd, normalise_path, session_cwd, shell_writes

_PYTEST = re.compile(r"(?:PASSED|FAILED) ([^\s:]+\.py)::\S+(?: - .*)?"
                     r"|([^\s:]+\.py)::\S+\s+(?:PASSED|FAILED)(?:\s+\[\s*\d+%\])?")
_JS = re.compile(r"(?:PASS|FAIL|✓|×)\s+(\S+\.[cm]?[jt]sx?)(?:\s+.*)?")
_GROUPS = ("existing", "same_session", "separate_session", "unknown")


def _relative(value: str, cwd: str = "") -> str:
    path = posixpath.normpath(normalise_path(value, cwd))
    if (path.startswith(("/", "../", "~")) or ":" in path or not path.isprintable()
            or not is_code_path(path) or redact_value(path) != path):
        return ""
    return path


def _package(path: str) -> tuple[str, str]:
    directory, name = posixpath.split(path)
    parts = [p for p in directory.split("/") if p not in {"test", "tests", "__tests__", "spec", "specs"}]
    if parts and parts[0] == "src":
        parts.pop(0)
    return "/".join(parts), posixpath.splitext(name)[1]


def _stem(path: str) -> str:
    name = posixpath.splitext(posixpath.basename(path))[0]
    return re.sub(r"(?:_test|_spec|\.test|\.spec|\.cy|Test|Tests|Spec)$", "", name.removeprefix("test_"))


class Independence:
    """Keep only normalized filenames, writer IDs and event order."""

    def _recorded_path(self, value: str, cwd: str) -> str:
        path = _relative(value, cwd)
        if not path:
            return ""
        matches = self._ending_with(path)
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1 and self._root and absolute_cwd(cwd):
            # Only the recorded package can disambiguate a shared suffix.
            # A directory outside this checkout stays absolute.
            package = normalise_path(cwd, self._root)
            if not absolute_cwd(package):
                candidate = posixpath.normpath(posixpath.join(package, path))
                return candidate if candidate in matches else ""
        return path

    def __init__(self, ending_with: Callable[[str], list[str]], root: str = "") -> None:
        self._ending_with = ending_with
        self._root = absolute_cwd(root)
        self.writers: dict[str, set[str]] = defaultdict(set)
        self.last_edit: dict[str, float] = {}
        self.ran: dict[str, dict[str, float]] = defaultdict(dict)

    def observe(self, session_id: str, events: Sequence[TraceEvent],
                results: dict[int, int], outcomes: dict[int, tuple[str, int | None, str]],
                runs: Sequence[dict[str, Any]]) -> None:
        cwd = session_cwd(events)
        unapplied = _unapplied_patches(events)
        for i, event in enumerate(events):
            if i in unapplied or (i in outcomes and outcomes[i][0] == "failed"):
                continue
            if _is_apply_patch(event):
                paths = _patch_targets(event)
            elif is_edit(event):
                paths = event_paths(event)
            else:
                paths = shell_writes(event, cwd)
            for value in paths:
                path = self._recorded_path(value, cwd)
                if not path:
                    continue
                self.writers[path].add(session_id)
                done = float(events[results.get(i, i)].timestamp)
                self.last_edit[path] = max(done, self.last_edit.get(path, done))

        for run in runs:
            i = run["call_index"]
            if run["kind"] != "test" or i not in results or run["outcome"] == "unknown":
                continue
            label = run["label"]
            paths = []
            selection = run["selection"]
            if label == "pytest" and selection and not selection.filters and run["outcome"] == "passed":
                if len(selection.targets) == 1:
                    paths.append(next(iter(selection.targets)).partition("::")[0])
            pattern = _PYTEST if label == "pytest" else _JS if label in {"jest", "vitest"} else None
            if pattern:
                for line in (output_text(events[results[i]]) or "").splitlines():
                    if len(line) <= 4096 and (match := pattern.fullmatch(_ANSI_RE.sub("", line).strip())):
                        paths.append(next(value for value in match.groups() if value))
            for value in paths:
                path = self._recorded_path(value, cwd or session_id)
                if path and is_test_path(path):
                    start = float(events[i].timestamp)
                    times = self.ran[path]
                    times[session_id] = max(start, times.get(session_id, start))

    def facts(self, changed_files: Sequence[str] | None, external: ExternalEvidence | None) -> dict[str, int]:
        changed = {_relative(p) for p in changed_files or ()} - {""}
        contributors: dict[str, set[str]] = defaultdict(set)
        for source in external.attributions if external else ():
            if source.read_error or source.truncated or source.malformed:
                continue
            for item in source.items:
                if item.ranges and item.path in changed:
                    contributors[item.path].add(item.contributor)
        packages: dict[tuple[str, str], set[str]] = defaultdict(set)
        exact: dict[tuple[tuple[str, str], str], set[str]] = defaultdict(set)
        by_stem: dict[tuple[str, str], set[str]] = defaultdict(set)
        tests = set(self.ran)
        for path in changed | self.writers.keys():
            if is_test_path(path):
                tests.add(path)
            else:
                packages[_package(path)].add(path)
                by_stem[_package(path)[1], _stem(path)].add(path)
                exact[_package(path), _stem(path)].add(path)
        groups = dict.fromkeys(_GROUPS, 0)
        for test in tests:
            package = _package(test)
            sources = exact.get((package, _stem(test)))
            if not sources and package[1] != ".go" and {"test", "tests", "__tests__"}.intersection(test.split("/")[:-1]):
                candidates = by_stem.get((package[1], _stem(test)), set())
                if len(candidates) == 1:
                    sources = candidates
            sources = sources or packages.get(package, set())
            authors = self.writers.get(test, set())
            group = "unknown"
            if not authors and test not in changed and changed_files is not None:
                group = "existing"
            elif sources and all(p in self.writers for p in sources):
                code = set().union(*(self.writers[p] for p in sources))
                if not authors and contributors.get(test) == {"human"}:
                    group = "separate_session"
                elif authors and not authors.intersection(code) and not contributors.get(test, set()) - {"ai"}:
                    group = "separate_session"
                elif len(authors) == 1 and authors == code and not contributors.get(test, set()) - {"ai"}:
                    started = self.ran.get(test, {}).get(next(iter(authors)))
                    if started is not None and started > max(self.last_edit[p] for p in sources | {test}):
                        group = "same_session"
            groups[group] += 1
        # Packet and review output must not expose filenames learned from runner logs.
        return groups if tests else {}
