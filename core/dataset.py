# core/dataset.py
import hashlib
import json
from pathlib import Path
from typing import Any

from pydantic import BaseModel, model_validator
import yaml

from core.chat_targets import CHAT_PROVIDERS, ChatTarget
from core.models import ConversationTestCase
from core.preflight import PreflightConfig
from core.tool_replies import ToolReplies, tool_names


class EvaTestCase(BaseModel):
    id: str
    input: str
    expected_output: str | None = None
    retrieval_context: str | None = None
    planned_steps: list[str] | None = None
    expected_tools: list[str] | None = None
    expected_args: dict[str, dict] | None = None
    # Unit-test code for the ``code_tests`` evaluator: one string or a list
    # of snippets (joined by newlines). Executed against the response's code.
    tests: str | list[str] | None = None
    # OpenAI-format tool definitions offered to a chat target for this case
    # (``[{"type": "function", "function": {name, description, parameters}}]``)
    # and the optional ``tool_choice`` ("auto" | "none" | "required" | a
    # ``{"type": "function", "function": {"name": ...}}`` mapping).
    tools: list[dict] | None = None
    tool_choice: str | dict | None = None
    # Scripted tool replies: the chat target feeds them back to the model and
    # keeps going until it stops calling tools (core/tool_replies.py).
    tool_replies: ToolReplies | None = None
    # stdin/stdout mode for ``code_tests``: a list of
    # ``{"stdin": str, "expected_stdout": str}``; the program runs once per pair.
    stdio: list[dict] | None = None
    metadata: dict = {}
    # Append-only datasets: id of an earlier case this one replaces. The
    # earlier case stays in the dataset but is no longer scored.
    supersedes: str | None = None

    @model_validator(mode="after")
    def _tool_choice_needs_tools(self) -> "EvaTestCase":
        if self.tool_choice is not None and not self.tools:
            raise ValueError("tool_choice requires tools")
        return self

    @model_validator(mode="after")
    def _tool_replies_need_tools(self) -> "EvaTestCase":
        if self.tool_replies is not None:
            if not self.tools:
                raise ValueError("tool_replies requires tools")
            self.tool_replies.check_tools(tool_names(self.tools))
        return self


# Fields that define what a case asks and how it is scored. ``metadata`` is
# deliberately not part of the case hash (provenance may be corrected
# without invalidating stored results).
CASE_HASH_FIELDS = (
    "id", "input", "expected_output", "retrieval_context",
    "planned_steps", "expected_tools", "expected_args",
    "tests", "supersedes", "tools", "tool_choice", "tool_replies", "stdio",
)

CONVERSATION_HASH_FIELDS = (
    "id", "turns", "expected_output", "retrieval_context",
    "tools", "tool_choice", "expected_tools", "expected_args",
    "persona", "goal", "max_turns", "supersedes",
)


def is_conversation_case(raw: Any) -> bool:
    return isinstance(raw, dict) and ("turns" in raw or "goal" in raw)


def is_conversation_dataset(raw: dict, entries: list[Any]) -> bool:
    return bool(raw.get("conversation")) or any(is_conversation_case(t) for t in entries)


def case_hash(case: "EvaTestCase | ConversationTestCase | dict") -> str:
    """Content hash of one case: sha256 hex over canonical JSON.

    Canonical form: the fields in ``CASE_HASH_FIELDS`` (or
    ``CONVERSATION_HASH_FIELDS`` for ``ConversationTestCase``) that are set
    (``None`` omitted, so new optional fields never change existing hashes;
    ``max_turns`` omitted when ``goal`` is ``None`` so scripted conversations
    keep stable hashes), ``tests`` as one newline-joined string when given as
    a list, serialised with sorted keys, compact separators,
    ``ensure_ascii=False``, UTF-8. Depends on the case alone: adding or
    removing other cases never changes it.
    """
    if isinstance(case, ConversationTestCase):
        conv: ConversationTestCase | None = case
    elif isinstance(case, EvaTestCase):
        conv = None
    elif is_conversation_case(case):
        conv = ConversationTestCase.model_validate(case)
    else:
        case = EvaTestCase.model_validate(case)
        conv = None

    if conv is not None:
        data = conv.model_dump(mode="json")
        canon = {k: data[k] for k in CONVERSATION_HASH_FIELDS if data.get(k) is not None}
        if conv.goal is None:
            canon.pop("max_turns", None)
    else:
        data = case.model_dump(mode="json")
        canon = {k: data[k] for k in CASE_HASH_FIELDS if data.get(k) is not None}
        if isinstance(canon.get("tests"), list):
            canon["tests"] = "\n".join(canon["tests"])
    blob = json.dumps(canon, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


class _BaseDataset(BaseModel):
    """Shared target, evaluator validation, and append-only helpers for datasets."""

    name: str
    target: str
    chat: ChatTarget | None = None
    evaluators: list[dict] = []
    # Opt-in: cases are never edited or removed (see core/append_only.py).
    append_only: bool = False
    # Explicit identity for stored per-case results (see result_target_id).
    target_id: str | None = None
    # Opt-in preflight gate (see core/preflight.py); flat datasets only.
    preflight: PreflightConfig | None = None

    def _filter_scored(self, tests: list) -> list:
        if not self.append_only:
            return list(tests)
        gone = {t.supersedes for t in tests if t.supersedes}
        return [t for t in tests if t.id not in gone]

    @property
    def result_target_id(self) -> str:
        """Identity of the target in per-case results, stable across
        machines: explicit ``target_id`` / chat ``id``, else ``provider:model``
        for chat targets (no base URL, no sampling), else the target URL."""
        if self.target_id:
            return self.target_id
        if self.chat is not None:
            return self.chat.id or f"{self.chat.provider}:{self.chat.model}"
        return self.target

    @model_validator(mode="after")
    def _reserved_evaluator_names(self):
        for ev in self.evaluators:
            if isinstance(ev, dict) and ev.get("name") == "target":
                raise ValueError(
                    "evaluator name 'target' is reserved (it marks upstream "
                    "errors); rename the evaluator"
                )
        return self

    @model_validator(mode="after")
    def _tool_hook_needs_stepwise_cases(self):
        if self.chat is not None and self.chat.tool_hook:
            for t in self.scored_tests():
                if hasattr(t, "turns"):
                    raise ValueError(
                        f"case {t.id!r}: target.tool_hook does not run on conversation cases"
                    )
                if t.tools and t.tool_replies is None:
                    raise ValueError(
                        f"case {t.id!r}: target.tool_hook runs around the calls of a "
                        "stepwise case; add tool_replies"
                    )
        return self

    @model_validator(mode="after")
    def _tool_replies_need_chat_target(self):
        if self.chat is None:
            for t in self.tests:
                if getattr(t, "tool_replies", None) is not None:
                    raise ValueError(
                        f"case {t.id!r}: tool_replies needs a chat target "
                        "(target: {provider, model, ...}), not a URL target"
                    )
        return self

    @model_validator(mode="before")
    @classmethod
    def _chat_target(cls, data: Any) -> Any:
        if isinstance(data, dict) and isinstance(data.get("target"), dict):
            data = dict(data)
            chat = ChatTarget.model_validate(data["target"])
            if chat.provider not in CHAT_PROVIDERS:
                raise ValueError(
                    f"unknown chat provider {chat.provider!r}; "
                    f"known: {', '.join(sorted(CHAT_PROVIDERS))}"
                )
            data["chat"] = chat
            data["target"] = chat.label
        return data


class Dataset(_BaseDataset):
    """Eval dataset.

    ``target`` is either a URL string (POST ``{"input": ...}``) or a chat
    target mapping (see core/chat_targets.py). In the mapping case ``chat``
    holds the parsed ChatTarget and ``target`` becomes its stable label
    (``provider:model@base_url``), which keys the run in the store.
    """

    tests: list[EvaTestCase] = []

    def scored_tests(self) -> list[EvaTestCase]:
        """Cases that run and score: all of them, minus superseded ones
        when the dataset is append-only."""
        return self._filter_scored(self.tests)


class ConversationDataset(_BaseDataset):
    """Multi-turn conversation eval dataset."""

    tests: list[ConversationTestCase] = []

    @model_validator(mode="after")
    def _no_preflight(self) -> "ConversationDataset":
        if self.preflight is not None:
            raise ValueError(
                "preflight is not supported for conversation datasets"
            )
        return self

    def scored_tests(self) -> list[ConversationTestCase]:
        """Cases that run and score: all of them, minus superseded ones
        when the dataset is append-only."""
        return self._filter_scored(self.tests)


def _apply_target_override(raw: dict, target: str | None, chat: dict) -> None:
    if target:
        raw["target"] = target
    elif chat:
        base = raw.get("target")
        raw["target"] = {**(base if isinstance(base, dict) else {}), **chat}


def _normalize_overrides(
    path: Path, target: str | None, chat: dict | None
) -> dict:
    if not path.exists():
        raise FileNotFoundError(f"Dataset not found: {path}")
    if target and chat:
        raise ValueError("a URL target and chat target fields are mutually exclusive")
    return {k: v for k, v in (chat or {}).items() if v is not None}


def load_dataset(
    path: Path,
    target: str | None = None,
    chat: dict | None = None,
    target_id: str | None = None,
) -> Dataset | ConversationDataset:
    """Load a YAML, JSONL, or directory dataset.

    Auto-detects conversation datasets when ``conversation: true`` is set or
    any test entry defines ``turns`` or ``goal``, returning a
    ``ConversationDataset``; otherwise returns a ``Dataset``.

    ``target``: URL override (replaces any dataset target, including a chat
    mapping). ``chat``: chat-target fields (provider, base_url, model, …)
    merged over the dataset's own ``target:`` mapping; a JSONL dataset has
    none, so ``chat`` must supply provider + model.
    """
    chat_clean = _normalize_overrides(path, target, chat)

    if path.is_dir():
        raw, tests = read_directory(path)
        _apply_target_override(raw, target, chat_clean)
        if "target" not in raw:
            raise ValueError(
                "target URL (or chat target provider/model) required: "
                "set it in dataset.yaml or pass it on the command line"
            )
        is_conv = bool(raw.pop("conversation", False)) or (
            bool(tests) and isinstance(tests[0], ConversationTestCase)
        )
        cls = ConversationDataset if is_conv else Dataset
        return _with_id(cls(tests=tests, **raw), target_id)

    if path.suffix == ".jsonl":
        if not target and not chat_clean:
            raise ValueError(
                "target URL (or chat target provider/model) required "
                "when loading JSONL datasets"
            )
        entries = []
        for line in path.read_text().splitlines():
            line = line.strip()
            if line:
                entries.append(json.loads(line))
        is_conv = any(is_conversation_case(e) for e in entries)
        if is_conv:
            tests = [ConversationTestCase.model_validate(e) for e in entries]
            ds: Dataset | ConversationDataset = ConversationDataset.model_validate(
                {"name": path.stem, "target": target or chat_clean, "tests": tests}
            )
        else:
            tests = [EvaTestCase.model_validate(e) for e in entries]
            ds = Dataset.model_validate(
                {"name": path.stem, "target": target or chat_clean, "tests": tests}
            )
        return _with_id(ds, target_id)

    raw = yaml.safe_load(path.read_text())
    _apply_target_override(raw, target, chat_clean)
    entries = raw.pop("tests", [])
    is_conv = is_conversation_dataset(raw, entries)
    raw.pop("conversation", None)
    if is_conv:
        tests = [ConversationTestCase.model_validate(t) for t in entries]
        return _with_id(ConversationDataset(tests=tests, **raw), target_id)
    tests = [EvaTestCase.model_validate(t) for t in entries]
    return _with_id(Dataset(tests=tests, **raw), target_id)


def _with_id(
    ds: Dataset | ConversationDataset, target_id: str | None
) -> Dataset | ConversationDataset:
    if target_id:
        ds.target_id = target_id
    return ds


MANIFEST_NAMES = ("dataset.yaml", "dataset.yml")


def read_directory(
    path: Path,
) -> tuple[dict, list[EvaTestCase] | list[ConversationTestCase]]:
    """Read a directory dataset: ``*.jsonl`` files (sorted by file name,
    lines in order) plus an optional ``dataset.yaml`` manifest holding
    name/target/evaluators/append_only. File names carry no meaning."""
    raw: dict = {}
    for name in MANIFEST_NAMES:
        if (path / name).exists():
            raw = yaml.safe_load((path / name).read_text()) or {}
            break
    raw.pop("tests", None)
    raw.setdefault("name", path.resolve().name)
    rows: list[tuple[str, int, Any]] = []
    for f in sorted(path.glob("*.jsonl")):
        for n, line in enumerate(f.read_text().splitlines(), 1):
            line = line.strip()
            if not line:
                continue
            try:
                rows.append((f.name, n, json.loads(line)))
            except ValueError as e:
                raise ValueError(f"{f.name}:{n}: {e}") from None
    case_cls = (
        ConversationTestCase
        if is_conversation_dataset(raw, [obj for _, _, obj in rows])
        else EvaTestCase
    )
    tests = []
    for fname, n, obj in rows:
        try:
            tests.append(case_cls.model_validate(obj))
        except ValueError as e:
            raise ValueError(f"{fname}:{n}: {e}") from None
    return raw, tests


def load_conversation_dataset(
    path: Path,
    target: str | None = None,
    chat: dict | None = None,
    target_id: str | None = None,
) -> ConversationDataset:
    """Load a conversation dataset (YAML, JSONL, or directory) into ConversationDataset."""
    chat_clean = _normalize_overrides(path, target, chat)

    if path.is_dir():
        raw, tests = read_directory(path)
        _apply_target_override(raw, target, chat_clean)
        if "target" not in raw:
            raise ValueError(
                "target URL (or chat target provider/model) required: "
                "set it in dataset.yaml or pass it on the command line"
            )
        raw.pop("conversation", None)
        conv_tests = [
            t if isinstance(t, ConversationTestCase) else ConversationTestCase.model_validate(t.model_dump())
            for t in tests
        ]
        ds = ConversationDataset(tests=conv_tests, **raw)
        if target_id:
            ds.target_id = target_id
        return ds

    if path.suffix == ".jsonl":
        if not target and not chat_clean:
            raise ValueError(
                "target URL (or chat target provider/model) required "
                "when loading JSONL datasets"
            )
        tests = [
            ConversationTestCase.model_validate(json.loads(line))
            for line in path.read_text().splitlines()
            if line.strip()
        ]
        ds = ConversationDataset.model_validate(
            {"name": path.stem, "target": target or chat_clean, "tests": tests}
        )
        if target_id:
            ds.target_id = target_id
        return ds

    raw = yaml.safe_load(path.read_text())
    _apply_target_override(raw, target, chat_clean)
    raw.pop("conversation", None)
    tests = [ConversationTestCase.model_validate(t) for t in raw.pop("tests", [])]
    ds = ConversationDataset(tests=tests, **raw)
    if target_id:
        ds.target_id = target_id
    return ds
