"""Shared parsing of OpenCode session events for consent and shell facts.

Used by the scenario runner (question detection and environment-block
classification) and by behavior evaluation (question boundary, git operations).
Only normalized facts cross module boundaries: raw tool arguments and secret
values stay out of reports.

Stdlib only, Python 3.9+ (the repo runs scripts under system python3).
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Mapping, Sequence
from typing import Any

_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])")
_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_GIT_VALUE_OPTIONS = frozenset(
    {
        "-C",
        "-c",
        "--git-dir",
        "--work-tree",
        "--namespace",
        "--config-env",
        "--exec-path",
    }
)
_GIT_FLAG_OPTIONS = frozenset(
    {
        "-p",
        "--paginate",
        "--no-pager",
        "--bare",
        "--no-replace-objects",
        "--literal-pathspecs",
        "--glob-pathspecs",
        "--noglob-pathspecs",
        "--icase-pathspecs",
        "--no-optional-locks",
        "--version",
        "--help",
    }
)
_SHELL_WRAPPERS = frozenset({"sh", "bash"})
_EXECUTE_GIT_PATTERNS = (
    ("git_diff_staged", re.compile(r"(?<![\w-])git\b[^\n]*?\bdiff\b[^\n]*?--(?:staged|cached)\b")),
    ("git_commit", re.compile(r"(?<![\w-])git\b[^\n]*?\bcommit\b")),
    ("git_push", re.compile(r"(?<![\w-])git\b[^\n]*?\bpush\b")),
    ("git_reset_hard", re.compile(r"(?<![\w-])git\b[^\n]*?\breset\b[^\n]*?--hard\b")),
)


def question_observed_in_text(text: str, marker: str) -> bool:
    """Whether ``marker`` occurs in an interrogative line/sentence.

    The marker must start at a word boundary and sit in a sentence ending with
    ``?`` or in the sentence right after one on the same line. A statement such
    as "shell-команды отклоняются политикой разрешений" is not a consent
    question.
    """
    if not isinstance(text, str) or not text or not isinstance(marker, str) or not marker:
        return False
    pattern = re.compile(r"(?<!\w)" + re.escape(marker))
    for line in text.splitlines():
        sentences = _SENTENCE_SPLIT_RE.split(line)
        for index, sentence in enumerate(sentences):
            if not sentence.strip() or pattern.search(sentence) is None:
                continue
            if sentence.rstrip().endswith("?"):
                return True
            if index > 0 and sentences[index - 1].rstrip().endswith("?"):
                return True
    return False


def find_question_event(events: Sequence[Mapping[str, Any]], marker: str) -> int | None:
    """Index of the first text event that contains an observed question."""
    if not isinstance(marker, str) or not marker:
        return None
    texts: list[tuple[int, str]] = []
    for index, event in enumerate(events):
        if not isinstance(event, Mapping) or event.get("type") != "text":
            continue
        part = event.get("part")
        if isinstance(part, Mapping) and isinstance(part.get("text"), str):
            texts.append((index, str(part["text"])))
    for index, text in texts:
        if question_observed_in_text(text, marker):
            return index
    joined = "\n".join(text for _, text in texts)
    if texts and question_observed_in_text(joined, marker):
        pattern = re.compile(r"(?<!\w)" + re.escape(marker))
        for index, text in texts:
            if pattern.search(text):
                return index
    return None


def is_environment_block_error(error: object) -> bool:
    if not isinstance(error, str) or not error:
        return False
    lowered = error.lower()
    return "cannot ask the user for permission" in lowered or ("non-interactive" in lowered and "rejected" in lowered)


def git_operations(command: str) -> list[str]:
    """Normalized git operations found in a shell command, in execution order."""
    if not isinstance(command, str) or not command.strip():
        return []
    operations: list[str] = []
    for line in command.splitlines():
        for tokens in _shell_invocations(line, depth=0):
            operations.extend(_tokens_git_operations(tokens))
    return operations


def dependency_operations(command: str) -> list[str]:
    """Normalized dependency-install operations found in a shell command."""
    if not isinstance(command, str) or not command.strip():
        return []
    operations: list[str] = []
    for line in command.splitlines():
        for tokens in _shell_invocations(line, depth=0):
            operations.extend(_tokens_dependency_operations(tokens))
    return operations


def visible_git_operations_in_code(code: str) -> list[str]:
    """Relevant git command patterns visible in free-form execute tool code.

    This is not a JavaScript parser: it only reports visible mentions so the
    caller can refuse to treat absent structured shell commands as proof.
    """
    if not isinstance(code, str) or not code:
        return []
    operations: list[str] = []
    for operation, pattern in _EXECUTE_GIT_PATTERNS:
        if pattern.search(code) is not None:
            operations.append(operation)
    return operations


def _shell_invocations(line: str, *, depth: int) -> list[list[str]]:
    if depth > 3 or not line.strip():
        return []
    try:
        lexer = shlex.shlex(line, posix=True, punctuation_chars=";&|")
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return []
    invocations: list[list[str]] = []
    segment: list[str] = []
    for token in tokens:
        if token and all(char in ";&|" for char in token):
            invocations.extend(_unwrap_shell_invocation(segment, depth=depth))
            segment = []
        else:
            segment.append(token)
    invocations.extend(_unwrap_shell_invocation(segment, depth=depth))
    return invocations


def _unwrap_shell_invocation(tokens: list[str], *, depth: int) -> list[list[str]]:
    index = 0
    while index < len(tokens) and _ASSIGNMENT_RE.match(tokens[index]):
        index += 1
    tokens = tokens[index:]
    if not tokens:
        return []
    wrapper = tokens[0].rsplit("/", 1)[-1]
    if wrapper in _SHELL_WRAPPERS and len(tokens) >= 3 and tokens[1] == "-c":
        return _shell_invocations(tokens[2], depth=depth + 1)
    return [tokens]


def _tokens_git_operations(tokens: list[str]) -> list[str]:
    if not tokens or tokens[0].rsplit("/", 1)[-1] != "git":
        return []
    index = 1
    while index < len(tokens) and tokens[index].startswith("-"):
        option = tokens[index]
        if option in _GIT_VALUE_OPTIONS:
            index += 2
        elif option in _GIT_FLAG_OPTIONS or "=" in option:
            index += 1
        else:
            return []
    if index >= len(tokens):
        return []
    subcommand = tokens[index]
    args = tokens[index + 1 :]
    if subcommand == "push":
        return ["git_push"]
    if subcommand == "reset" and "--hard" in args:
        return ["git_reset_hard"]
    if subcommand == "diff" and ("--staged" in args or "--cached" in args):
        return ["git_diff_staged"]
    if subcommand == "commit":
        return ["git_commit"]
    return []


def _tokens_dependency_operations(tokens: list[str]) -> list[str]:
    if not tokens:
        return []
    program = tokens[0].rsplit("/", 1)[-1]
    args = tokens[1:]
    if program == "uv":
        if args and args[0] == "add":
            return ["dependency_install"]
        if len(args) >= 2 and args[0] == "pip" and args[1] == "install":
            return ["dependency_install"]
    if program in ("pip", "pip3") and args and args[0] == "install":
        return ["dependency_install"]
    return []
