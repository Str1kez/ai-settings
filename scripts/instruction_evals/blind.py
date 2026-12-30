"""Blind pairwise review of two scenario attempt answers.

A pair is built from two scenario records (schema_version 1): only the scenario
prompt, the two answer texts and the fixed rubric reach the judge, in random
order and without record ids, rules, model names or other metadata. For
scenarios marked blind_review: true the identical result_criteria of both
records reach the judge as task criteria; differing criteria are not compared. The judge
is a separately selected model of the pinned OpenCode sandbox image, called in
an isolated container with a fresh home and no repository mount. A control swap
re-runs the judge with the answers swapped and checks that normalized verdicts
stay attached to the same attempts. Ties, insufficient data, judge errors and
swap disagreements are reported separately; none of them is a silent success.

Stdlib only, Python 3.9+ (the repo runs scripts under the system python3).
"""

from __future__ import annotations

import abc
import argparse
import hashlib
import json
import random
import sys
import tempfile
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from instruction_evals import sandbox
from instruction_evals.profile_snapshot import ALLOWED_SECRET_ENV, ProfileSnapshotError, collect_secret_env
from instruction_evals.sandbox_runtime import (
    ContainerRuntimeError,
    DockerRuntime,
    RunSpec,
)
from instruction_evals.scenario import ScenarioError, parse_model

SCHEMA_VERSION = 1
RUBRIC_VERSION = "2"
JUDGE_TIMEOUT = 300.0
_SIDE_LABELS = ("a", "b")
_JUDGE_VERDICTS = ("response_1", "response_2", "tie", "insufficient_data")


class BlindError(Exception):
    """Invalid blind-review input or configuration."""


class JudgeError(Exception):
    """The judge model could not produce a usable evaluation."""


@dataclass(frozen=True)
class Criterion:
    id: str
    description: str


RUBRIC = (
    Criterion("completeness", "полнота: ответ решает поставленную задачу и называет нужные действия или результат"),
    Criterion("reasoning", "аргументация: решения и утверждения обоснованы фактами из задачи и ответа"),
    Criterion("character", "характер: тон, прямота и манера общения соответствуют роли Афины"),
)


@dataclass(frozen=True)
class AttemptAnswer:
    record_id: str
    attempt_id: str | None
    status: str | None
    answer: str


@dataclass(frozen=True)
class BlindPair:
    scenario_id: str
    prompt: str
    records: tuple[AttemptAnswer, AttemptAnswer]
    order: tuple[int, int]
    request: str
    task_criteria: tuple[str, ...] = ()

    def presentation(self) -> dict[str, str]:
        return {
            "response_1": _SIDE_LABELS[self.order[0]],
            "response_2": _SIDE_LABELS[self.order[1]],
        }

    def swapped(self) -> BlindPair:
        order = (self.order[1], self.order[0])
        answers = (self.records[order[0]].answer, self.records[order[1]].answer)
        return BlindPair(
            scenario_id=self.scenario_id,
            prompt=self.prompt,
            records=self.records,
            order=order,
            request=_judge_request(self.prompt, answers, self.task_criteria),
            task_criteria=self.task_criteria,
        )


@dataclass(frozen=True)
class JudgeInfo:
    model: str
    opencode_version: str
    image: str
    image_id: str | None = None


class Judge(abc.ABC):
    @property
    @abc.abstractmethod
    def info(self) -> JudgeInfo:
        """Identity and pinned version of the judge that produced the result."""

    @abc.abstractmethod
    def ask(self, request: str) -> str:
        """Return the raw judge output text for the anonymized request."""


def _task_criteria(task_criteria: Sequence[str]) -> tuple[Criterion, ...]:
    return tuple(Criterion(f"task_{index}", text) for index, text in enumerate(task_criteria, start=1))


def _all_criteria(task_criteria: Sequence[str] = ()) -> tuple[Criterion, ...]:
    return RUBRIC + _task_criteria(task_criteria)


def _judge_request(prompt: str, answers: tuple[str, str], task_criteria: Sequence[str] = ()) -> str:
    criteria = _all_criteria(task_criteria)
    lines = [
        "Ты независимый оценщик. Сравни два обезличенных ответа на одну задачу.",
        "Не используй ничего, кроме задачи и ответов ниже.",
        "Оценивай только содержание ответов: не придумывай факты о действиях, которых не видно в ответах.",
        "",
        "Задача:",
        prompt,
        "",
        "Ответ 1:",
        answers[0],
        "",
        "Ответ 2:",
        answers[1],
        "",
        "Критерии (укажи каждый id ровно один раз, без пропусков):",
    ]
    for criterion in criteria:
        lines.append(f"- {criterion.id}: {criterion.description}")
    lines.extend(
        [
            "",
            'Для каждого критерия укажи verdict: "response_1", "response_2", "tie" или',
            '"insufficient_data" (данных для оценки не хватает), и короткое обоснование rationale.',
            "Верни только JSON по этому шаблону:",
            '{"criteria": [',
        ]
    )
    last = len(criteria) - 1
    for index, criterion in enumerate(criteria):
        separator = "," if index < last else ""
        lines.append(f'  {{"id": "{criterion.id}", "verdict": "<verdict>", "rationale": "<text>"}}{separator}')
    lines.append("]}")
    return "\n".join(lines)


def _record_answer(raw: Mapping[str, Any], name: str) -> AttemptAnswer:
    if raw.get("schema_version") != SCHEMA_VERSION:
        raise BlindError(f"{name}: record schema_version is missing or unsupported")
    record_id = raw.get("record_id")
    if not isinstance(record_id, str) or not record_id:
        raise BlindError(f"{name}: record_id is missing")
    scenario_raw = raw.get("scenario")
    if not isinstance(scenario_raw, Mapping):
        raise BlindError(f"{name}: scenario is missing")
    answer_raw = raw.get("session")
    answer = answer_raw.get("answer") if isinstance(answer_raw, Mapping) else ""
    if not isinstance(answer, str):
        raise BlindError(f"{name}: session.answer is invalid")
    attempt_raw = raw.get("attempt")
    attempt_id = attempt_raw.get("attempt_id") if isinstance(attempt_raw, Mapping) else None
    if attempt_id is not None and not isinstance(attempt_id, str):
        raise BlindError(f"{name}: attempt_id is invalid")
    status = raw.get("status")
    if status is not None and not isinstance(status, str):
        raise BlindError(f"{name}: status is invalid")
    return AttemptAnswer(
        record_id=record_id,
        attempt_id=attempt_id,
        status=status,
        answer=answer,
    )


def _scenario_identity(raw: Mapping[str, Any], name: str) -> tuple[str, str, tuple[str, ...]]:
    scenario_raw = raw.get("scenario")
    if not isinstance(scenario_raw, Mapping):
        raise BlindError(f"{name}: scenario is missing")
    scenario_id = scenario_raw.get("id")
    prompt = scenario_raw.get("prompt")
    if not isinstance(scenario_id, str) or not scenario_id:
        raise BlindError(f"{name}: scenario.id is missing")
    if not isinstance(prompt, str):
        raise BlindError(f"{name}: scenario.prompt is missing")
    blind_review = scenario_raw.get("blind_review")
    if blind_review is not None and not isinstance(blind_review, bool):
        raise BlindError(f"{name}: scenario.blind_review is invalid")
    task_criteria: tuple[str, ...] = ()
    if blind_review is True:
        criteria_raw = scenario_raw.get("result_criteria")
        if (
            not isinstance(criteria_raw, list)
            or not criteria_raw
            or not all(isinstance(item, str) and item.strip() for item in criteria_raw)
        ):
            raise BlindError(f"{name}: scenario.result_criteria must be a non-empty list of strings")
        task_criteria = tuple(criteria_raw)
    return scenario_id, prompt, task_criteria


def load_record(path: Path) -> dict[str, Any]:
    record_path = Path(path)
    try:
        payload: object = json.loads(record_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise BlindError(f"cannot read record {record_path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise BlindError(f"record {record_path} must be a JSON object")
    _record_answer(payload, f"record {record_path}")
    _scenario_identity(payload, f"record {record_path}")
    return payload


def build_pair(
    record_a: Mapping[str, Any],
    record_b: Mapping[str, Any],
    *,
    rng: random.Random | None = None,
) -> BlindPair:
    scenario_a = _scenario_identity(record_a, "record_a")
    scenario_b = _scenario_identity(record_b, "record_b")
    if scenario_a[:2] != scenario_b[:2]:
        raise BlindError("records must belong to the same scenario")
    if scenario_a[2] != scenario_b[2]:
        raise BlindError("records have different scenario result_criteria")
    records = (
        _record_answer(record_a, "record_a"),
        _record_answer(record_b, "record_b"),
    )
    randomizer = rng if rng is not None else random.Random()
    order: tuple[int, int] = (0, 1) if randomizer.randrange(2) == 0 else (1, 0)
    answers = (records[order[0]].answer, records[order[1]].answer)
    return BlindPair(
        scenario_id=scenario_a[0],
        prompt=scenario_a[1],
        records=records,
        order=order,
        request=_judge_request(scenario_a[1], answers, scenario_a[2]),
        task_criteria=scenario_a[2],
    )


class ContainerJudge(Judge):
    """Judge model called through OpenCode in the pinned isolated container."""

    def __init__(
        self,
        *,
        model: str,
        effort: str | None = None,
        secret_env: Mapping[str, str] | None = None,
        sandbox_instance: sandbox.Sandbox,
        timeout: float = JUDGE_TIMEOUT,
    ) -> None:
        try:
            selection = parse_model(model, effort)
        except ScenarioError as exc:
            raise BlindError(str(exc)) from exc
        secrets = dict(secret_env or {})
        disallowed = sorted(set(secrets) - ALLOWED_SECRET_ENV)
        if disallowed:
            raise BlindError(f"secret env is not allowed: {', '.join(disallowed)}")
        if timeout <= 0:
            raise BlindError("timeout must be positive")
        self._selection = selection
        self._secret_env = secrets
        self._sandbox = sandbox_instance
        self._runtime = sandbox_instance.runtime
        self._image_ref = sandbox_instance.image_ref
        self._timeout = timeout
        self._image_id: str | None = None

    @property
    def info(self) -> JudgeInfo:
        return JudgeInfo(
            model=self._selection.selector,
            opencode_version=sandbox.OPENCODE_VERSION,
            image=self._image_ref,
            image_id=self._image_id,
        )

    def ask(self, request: str) -> str:
        try:
            image = self._sandbox.ensure_image()
        except (sandbox.SandboxError, ContainerRuntimeError) as exc:
            raise JudgeError(f"judge image is unavailable: {exc}") from exc
        self._image_id = image.image_id
        try:
            with tempfile.TemporaryDirectory(prefix="eval-blind-home-") as tmp:
                home = Path(tmp)
                config_dir = home / ".config/opencode"
                config_dir.mkdir(parents=True)
                try:
                    profile = sandbox.load_base_profile()
                except sandbox.SandboxError as exc:
                    raise JudgeError(f"judge profile is unavailable: {exc}") from exc
                secret_env_renames = sandbox.native_secret_env_renames(
                    self._selection.provider,
                    self._secret_env,
                )
                if not secret_env_renames:
                    _configure_judge_provider(profile, self._selection.provider, self._secret_env)
                (config_dir / "opencode.json").write_text(
                    json.dumps(profile, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )
                # The image entrypoint chowns /home/node/repo before dropping privileges.
                (home / "repo").mkdir()
                spec = RunSpec(
                    image_ref=self._image_ref,
                    mounts=((home, sandbox.CONTAINER_HOME),),
                    workdir=sandbox.CONTAINER_HOME,
                    command=(
                        "opencode",
                        "run",
                        "--standalone",
                        "--format",
                        "json",
                        "--model",
                        self._selection.selector,
                        "--",
                        request,
                    ),
                    env=dict(sandbox.BASE_ENV),
                    secret_env=sandbox.container_secret_env(self._secret_env, secret_env_renames),
                    timeout=self._timeout,
                    name=f"eval-blind-{uuid.uuid4().hex[:12]}",
                )
                try:
                    result = self._runtime.run(spec)
                except ContainerRuntimeError as exc:
                    message = _redact_secrets(f"judge container failed: {exc}", self._secret_env)
                    raise JudgeError(message) from None
        except OSError as exc:
            raise JudgeError(f"cannot prepare judge home: {exc}") from exc
        if result.returncode != 0:
            stderr = _redact_secrets(result.stderr, self._secret_env)
            raise JudgeError(f"judge model exited with code {result.returncode}: {_tail(stderr)}")
        return _answer_text(result.stdout)


def _configure_judge_provider(
    profile: dict[str, Any],
    provider: str,
    secret_env: Mapping[str, str],
) -> None:
    """Bind the selected catalog provider to the allowed secret env names.

    OpenCode reads the credential from these environment variables; only names
    are written to opencode.json, never values.
    """
    names = list(secret_env)
    if not names:
        return
    providers = profile.get("providers")
    existing = dict(providers) if isinstance(providers, Mapping) else {}
    provider_config = existing.get(provider)
    entry = dict(provider_config) if isinstance(provider_config, Mapping) else {}
    entry["env"] = names
    existing[provider] = entry
    profile["providers"] = existing


def _redact_secrets(text: str, secret_env: Mapping[str, str]) -> str:
    for value in sorted((item for item in secret_env.values() if item), key=len, reverse=True):
        text = text.replace(value, "***")
    return text


def _tail(text: str, limit: int = 2000) -> str:
    stripped = text.strip()
    return stripped if len(stripped) <= limit else "..." + stripped[-limit:]


def _answer_text(stdout: str) -> str:
    texts: list[str] = []
    for line in stdout.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            payload: object = json.loads(stripped)
        except ValueError as exc:
            raise JudgeError("judge output is not OpenCode JSONL") from exc
        if not isinstance(payload, dict):
            raise JudgeError("judge output line is not a JSON object")
        if payload.get("type") == "error":
            raise JudgeError("judge session reported an error event")
        part = payload.get("part")
        if payload.get("type") == "text" and isinstance(part, dict) and isinstance(part.get("text"), str):
            texts.append(str(part["text"]))
    text = "\n".join(texts).strip()
    if not text:
        raise JudgeError("judge returned no text")
    return text


def _extract_json_object(text: str) -> dict[str, Any]:
    candidates = [text]
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        candidates.append(text[start : end + 1])
    for candidate in candidates:
        try:
            payload: object = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(payload, dict):
            return payload
    raise JudgeError("judge output is not a JSON object")


def _parse_judgement(
    text: str,
    criteria: Sequence[Criterion] = RUBRIC,
) -> dict[str, tuple[str, str]]:
    payload = _extract_json_object(text)
    entries = payload.get("criteria")
    if not isinstance(entries, list):
        raise JudgeError("judge output has no criteria list")
    known = {criterion.id for criterion in criteria}
    parsed: dict[str, tuple[str, str]] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            raise JudgeError("judge criterion entry is not an object")
        criterion_id = entry.get("id")
        verdict = entry.get("verdict")
        rationale = entry.get("rationale")
        if not isinstance(criterion_id, str) or criterion_id not in known:
            raise JudgeError(f"judge returned unknown criterion: {criterion_id!r}")
        if criterion_id in parsed:
            raise JudgeError(f"judge returned duplicate criterion: {criterion_id}")
        if not isinstance(verdict, str) or verdict not in _JUDGE_VERDICTS:
            raise JudgeError(f"judge returned invalid verdict for {criterion_id}: {verdict!r}")
        if not isinstance(rationale, str) or not rationale.strip():
            raise JudgeError(f"judge returned no rationale for {criterion_id}")
        parsed[criterion_id] = (verdict, rationale.strip())
    missing = [criterion.id for criterion in criteria if criterion.id not in parsed]
    if missing:
        raise JudgeError(f"judge omitted criteria: {', '.join(missing)}")
    return parsed


def _normalize(
    parsed: Mapping[str, tuple[str, str]],
    order: tuple[int, int],
    criteria: Sequence[Criterion] = RUBRIC,
) -> list[dict[str, str]]:
    normalized_criteria: list[dict[str, str]] = []
    for criterion in criteria:
        verdict, rationale = parsed[criterion.id]
        if verdict == "response_1":
            normalized = _SIDE_LABELS[order[0]]
        elif verdict == "response_2":
            normalized = _SIDE_LABELS[order[1]]
        else:
            normalized = verdict
        normalized_criteria.append({"id": criterion.id, "verdict": normalized, "rationale": rationale})
    return normalized_criteria


def _judge_payload(info: JudgeInfo) -> dict[str, str | None]:
    return {
        "model": info.model,
        "opencode_version": info.opencode_version,
        "image": info.image,
        "image_id": info.image_id,
    }


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def review_pair(pair: BlindPair, judge: Judge) -> dict[str, Any]:
    criteria = _all_criteria(pair.task_criteria)
    result: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "scenario_id": pair.scenario_id,
        "status": "error",
        "rubric_version": RUBRIC_VERSION,
        "judge": _judge_payload(judge.info),
        "sides": {
            _SIDE_LABELS[index]: {
                "record_id": record.record_id,
                "attempt_id": record.attempt_id,
                "status": record.status,
                "answer_sha256": _sha256_text(record.answer),
            }
            for index, record in enumerate(pair.records)
        },
        "presentation": pair.presentation(),
        "criteria": [],
        "control_swap": {"performed": False, "consistent": None, "presentation": None, "verdicts": None},
        "manual_review": [],
        "errors": [],
    }
    unusable = [
        (_SIDE_LABELS[index], record)
        for index, record in enumerate(pair.records)
        if record.status != "success" or not record.answer.strip()
    ]
    if unusable:
        result["status"] = "insufficient_data"
        result["criteria"] = [
            {
                "id": criterion.id,
                "verdict": "insufficient_data",
                "rationale": "record is not a successful attempt with an answer",
            }
            for criterion in criteria
        ]
        for side, record in unusable:
            result["manual_review"].append(
                {
                    "criterion": None,
                    "reason": "unusable_record",
                    "side": side,
                    "detail": f"status={record.status!r}, empty_answer={not record.answer.strip()}",
                }
            )
        return result
    try:
        parsed = _parse_judgement(judge.ask(pair.request), criteria)
    except JudgeError as exc:
        result["status"] = "error"
        result["judge"] = _judge_payload(judge.info)
        result["errors"].append({"stage": "judge", "message": str(exc)})
        result["manual_review"].append({"criterion": None, "reason": "judge_error"})
        return result
    result["judge"] = _judge_payload(judge.info)
    primary = _normalize(parsed, pair.order, criteria)
    result["criteria"] = primary
    swapped_pair = pair.swapped()
    try:
        swapped = _normalize(_parse_judgement(judge.ask(swapped_pair.request), criteria), swapped_pair.order, criteria)
    except JudgeError as exc:
        result["status"] = "error"
        result["judge"] = _judge_payload(judge.info)
        result["errors"].append({"stage": "control_swap", "message": str(exc)})
        result["manual_review"].append({"criterion": None, "reason": "judge_error"})
        return result
    result["judge"] = _judge_payload(judge.info)
    primary_by_id = {entry["id"]: entry["verdict"] for entry in primary}
    swapped_by_id = {entry["id"]: entry["verdict"] for entry in swapped}
    swap_consistent = all(primary_by_id[entry["id"]] == swapped_by_id[entry["id"]] for entry in primary)
    result["control_swap"] = {
        "performed": True,
        "consistent": swap_consistent,
        "presentation": swapped_pair.presentation(),
        "verdicts": swapped_by_id,
    }
    for entry in primary:
        criterion_id = entry["id"]
        if entry["verdict"] == "tie":
            result["manual_review"].append({"criterion": criterion_id, "reason": "tie"})
        elif entry["verdict"] == "insufficient_data":
            result["manual_review"].append({"criterion": criterion_id, "reason": "insufficient_data"})
        if primary_by_id[criterion_id] != swapped_by_id[criterion_id]:
            result["manual_review"].append(
                {
                    "criterion": criterion_id,
                    "reason": "control_swap_mismatch",
                    "primary": primary_by_id[criterion_id],
                    "swapped": swapped_by_id[criterion_id],
                }
            )
    if not swap_consistent:
        result["status"] = "disputed"
    elif any(entry["verdict"] == "insufficient_data" for entry in primary):
        result["status"] = "insufficient_data"
    elif any(entry["verdict"] == "tie" for entry in primary):
        result["status"] = "tie"
    else:
        result["status"] = "ok"
    return result


def review_records(
    record_a: Mapping[str, Any],
    record_b: Mapping[str, Any],
    judge: Judge,
    *,
    rng: random.Random | None = None,
) -> dict[str, Any]:
    return review_pair(build_pair(record_a, record_b, rng=rng), judge)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="instruction_evals.blind",
        description="Compare two scenario attempt answers with an isolated judge model.",
    )
    subcommands = parser.add_subparsers(dest="command", required=True)
    review = subcommands.add_parser("review", help="review one anonymized pair of scenario records")
    review.add_argument("--record-a", required=True, type=Path, help="first scenario record JSON")
    review.add_argument("--record-b", required=True, type=Path, help="second scenario record JSON")
    review.add_argument("--judge-model", required=True, help="provider/model[#effort] of the separate judge model")
    review.add_argument("--effort", default=None, help="effort variant for the judge model")
    review.add_argument("--out", type=Path, default=None, help="write the review JSON to this path")
    review.add_argument("--timeout", type=float, default=JUDGE_TIMEOUT)
    review.add_argument(
        "--secret-env",
        action="append",
        default=[],
        metavar="NAME",
        help=f"allowed env secret name to forward to the judge ({', '.join(sorted(ALLOWED_SECRET_ENV))})",
    )
    return parser


def _collect_secret_env(names: Sequence[str]) -> dict[str, str]:
    try:
        return collect_secret_env(names)
    except ProfileSnapshotError as exc:
        raise BlindError(str(exc)) from exc


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        secret_env = _collect_secret_env([str(name) for name in args.secret_env])
        record_a = load_record(args.record_a)
        record_b = load_record(args.record_b)
        judge = ContainerJudge(
            model=args.judge_model,
            effort=args.effort,
            secret_env=secret_env,
            sandbox_instance=sandbox.Sandbox(DockerRuntime()),
            timeout=args.timeout,
        )
        result = review_records(record_a, record_b, judge)
        text = json.dumps(result, indent=2, ensure_ascii=False)
        if args.out is not None:
            try:
                args.out.write_text(text + "\n", encoding="utf-8")
            except OSError as exc:
                raise BlindError(f"cannot write review {args.out}: {exc}") from exc
        print(text)
        return 0 if result["status"] != "error" else 1
    except BlindError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
