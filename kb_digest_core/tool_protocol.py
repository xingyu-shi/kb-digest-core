"""Unified declarative JSON-action tool protocol shared across search and agentic digest.

Replaces ad-hoc action-name guessing heuristics with:
- Strict field & type validation (including rejecting `bool` for `int` and catching typoed keys)
- Multi-action batching per turn (`{"actions": [{"action": ...}, ...]}`)
- Deterministic structured repair messages for 1-shot schema repair retries
- Prompt & JSON-Schema rendering helpers so future native-tool adapters reuse the same specs
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

BENIGN_META_KEYS = frozenset({"thought", "reasoning", "note", "comment"})

_JSON_TYPE_NAMES: dict[type, str] = {
    str: "string",
    int: "integer",
    float: "number",
    bool: "boolean",
    list: "array",
    dict: "object",
}


def _matches_types(value: Any, expected_types: tuple[type, ...]) -> bool:
    if isinstance(value, bool):
        return bool in expected_types
    return isinstance(value, expected_types)


def _format_types(expected_types: tuple[type, ...]) -> str:
    return " | ".join(_JSON_TYPE_NAMES.get(t, t.__name__) for t in expected_types)


@dataclass(frozen=True)
class FieldSpec:
    name: str
    types: tuple[type, ...]
    required: bool = False
    description: str = ""
    default: Any = None
    non_empty: bool = False
    item_types: tuple[type, ...] = ()
    json_schema: dict[str, Any] | None = None


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    fields: tuple[FieldSpec, ...] = ()
    example: str = ""

    def validate(self, raw_obj: dict[str, Any], *, label: str = "action") -> tuple[ToolCall | None, list[str]]:
        errors: list[str] = []
        spec_by_name = {f.name: f for f in self.fields}
        allowed_keys = set(spec_by_name) | {"action"} | BENIGN_META_KEYS

        unknown = sorted(k for k in raw_obj if k not in allowed_keys)
        if unknown:
            errors.append(
                f"{label} ({self.name}): unknown field(s) {unknown}; allowed: {sorted(spec_by_name)}"
            )

        args: dict[str, Any] = {}
        for f in self.fields:
            if f.name not in raw_obj or raw_obj[f.name] is None:
                if f.required:
                    errors.append(f"{label} ({self.name}): missing required field '{f.name}'")
                elif f.default is not None:
                    args[f.name] = list(f.default) if isinstance(f.default, list) else (
                        dict(f.default) if isinstance(f.default, dict) else f.default
                    )
                continue
            val = raw_obj[f.name]
            if not _matches_types(val, f.types):
                errors.append(
                    f"{label} ({self.name}): field '{f.name}' must be {_format_types(f.types)}, got {type(val).__name__}"
                )
                continue
            if f.non_empty:
                if isinstance(val, str) and not val.strip():
                    errors.append(f"{label} ({self.name}): field '{f.name}' must be non-empty")
                    continue
                if isinstance(val, list) and len(val) == 0:
                    errors.append(f"{label} ({self.name}): field '{f.name}' must be a non-empty array")
                    continue
            if f.item_types and isinstance(val, list):
                bad_idx = [idx for idx, item in enumerate(val) if not _matches_types(item, f.item_types)]
                if bad_idx:
                    errors.append(
                        f"{label} ({self.name}): field '{f.name}' items at index {bad_idx[:4]} "
                        f"must be {_format_types(f.item_types)}"
                    )
                    continue
            args[f.name] = val

        if errors:
            return None, errors
        return ToolCall(action=self.name, args=args, raw=raw_obj), []

    def to_json_schema(self) -> dict[str, Any]:
        props: dict[str, Any] = {}
        req: list[str] = []
        for f in self.fields:
            if f.json_schema is not None:
                schema = dict(f.json_schema)
                if f.description and "description" not in schema:
                    schema["description"] = f.description
            else:
                t_list = [_JSON_TYPE_NAMES.get(t, t.__name__) for t in f.types]
                schema = {"type": t_list[0] if len(t_list) == 1 else t_list}
                if f.description:
                    schema["description"] = f.description
                if f.non_empty and f.types == (str,):
                    schema["minLength"] = 1
                if f.item_types and list in f.types:
                    it = [_JSON_TYPE_NAMES.get(t, t.__name__) for t in f.item_types]
                    schema["items"] = {"type": it[0] if len(it) == 1 else it}
                if f.non_empty and f.types == (list,):
                    schema["minItems"] = 1
            props[f.name] = schema
            if f.required:
                req.append(f.name)
        return {
            "name": self.name,
            "description": self.description,
            "parameters": {
                "type": "object",
                "properties": props,
                "required": req,
                "additionalProperties": False,
            },
        }


@dataclass(frozen=True)
class ToolLoopBudgets:
    max_steps: int = 6
    per_turn_timeout: float = 20.0
    deadline_seconds: float = 120.0
    max_actions_per_turn: int = 3
    max_noop_streak: int = 2
    send_retries: int = 2


@dataclass(frozen=True)
class ToolExecutionResult:
    observation: str
    progress_delta: int = 1
    detail: str = ""
    is_finish: bool = False
    finish_payload: dict[str, Any] | None = None
    images: list[dict[str, str]] = field(default_factory=list)


@dataclass(frozen=True)
class ToolCall:
    action: str
    args: dict[str, Any]
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ParsedTurn:
    calls: list[ToolCall]
    errors: list[str]
    truncated_actions: int = 0

    @property
    def ok(self) -> bool:
        return bool(self.calls) and not self.errors


class ToolRegistry:
    """Ordered registry of JSON-action `ToolSpec`s with strict turn parsing & repair prompting."""

    def __init__(self, specs: tuple[ToolSpec, ...] | list[ToolSpec] = ()):
        self._specs: dict[str, ToolSpec] = {}
        for s in specs:
            self.register(s)

    def register(self, spec: ToolSpec) -> ToolRegistry:
        self._specs[spec.name] = spec
        return self

    def subset(self, *names: str) -> ToolRegistry:
        return ToolRegistry([self._specs[n] for n in names if n in self._specs])

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(self._specs.keys())

    def parse_turn(self, raw_data: Any, *, max_actions: int = 3) -> ParsedTurn:
        if not isinstance(raw_data, dict):
            return ParsedTurn([], [f"Top-level JSON must be an object, got {type(raw_data).__name__}."])

        has_single = "action" in raw_data
        has_batch = "actions" in raw_data
        if has_single and has_batch:
            return ParsedTurn([], ['Specify either "action" OR "actions", never both.'])

        if has_batch:
            extra_top = sorted(k for k in raw_data if k not in ({"actions"} | BENIGN_META_KEYS))
            if extra_top:
                return ParsedTurn(
                    [],
                    [f'Top-level batch object has unknown field(s) {extra_top}; only "actions" is allowed.'],
                )
            raw_list = raw_data.get("actions")
            if not isinstance(raw_list, list) or len(raw_list) == 0:
                return ParsedTurn([], ['Field "actions" must be a non-empty array of action objects.'])
            cap = max(1, int(max_actions))
            truncated = max(0, len(raw_list) - cap)
            calls: list[ToolCall] = []
            errors: list[str] = []
            for idx, item in enumerate(raw_list[:cap], 1):
                if not isinstance(item, dict):
                    errors.append(f"actions[{idx}]: must be an object, got {type(item).__name__}")
                    continue
                c, item_errs = self._parse_single(item, label=f"actions[{idx}]")
                if item_errs:
                    errors.extend(item_errs)
                elif c is not None:
                    calls.append(c)
            return ParsedTurn([] if errors else calls, errors, truncated_actions=truncated)

        if has_single:
            c, errs = self._parse_single(raw_data, label="action")
            return ParsedTurn([c] if (c is not None and not errs) else [], errs)

        allowed = ", ".join(self._specs.keys())
        return ParsedTurn([], [f'Missing required "action" (or "actions" list). Allowed actions: {allowed}.'])

    def _parse_single(self, obj: dict[str, Any], *, label: str) -> tuple[ToolCall | None, list[str]]:
        raw_act = obj.get("action")
        if not isinstance(raw_act, str) or not raw_act.strip():
            return None, [f'{label}: "action" must be a non-empty string.']
        act = raw_act.strip().lower()
        spec = self._specs.get(act)
        if spec is None:
            allowed = ", ".join(self._specs.keys())
            return None, [f'{label}: unknown action "{act}". Allowed actions: {allowed}.']
        return spec.validate(obj, label=label)

    def format_repair_message(self, errors: list[str], *, max_actions: int = 3) -> str:
        lines = [
            "SCHEMA VALIDATION ERROR — your previous JSON reply was rejected:",
            *[f"- {e}" for e in errors[:8]],
            "",
            "Return ONE valid bare JSON object matching one of these allowed actions:",
        ]
        for idx, spec in enumerate(self._specs.values(), 1):
            tmpl = spec.example or f'{{"action": "{spec.name}"}}'
            lines.append(f"{idx}. {spec.name}: {tmpl}")
        if max_actions > 1 and len(self._specs) > 1:
            lines.append(
                f'Or batch up to {max_actions} actions in one turn: {{"actions": [<action_obj>, ...]}}.'
            )
        return "\n".join(lines)

    def render_prompt_block(self) -> str:
        lines: list[str] = []
        for idx, spec in enumerate(self._specs.values(), 1):
            lines.append(f"{idx}. `{spec.name}`: {spec.description}")
            if spec.example:
                lines.append(f"   {spec.example}")
            else:
                fields_hint = "".join(
                    f', "{f.name}": <{_format_types(f.types)}>'
                    for f in spec.fields
                )
                lines.append(f'   {{"action": "{spec.name}"{fields_hint}}}')
        return "\n".join(lines)

    def render_json_schemas(self) -> list[dict[str, Any]]:
        return [spec.to_json_schema() for spec in self._specs.values()]


_LIST_FOLDER_SPEC = ToolSpec(
    name="list_folder",
    description="List folder article titles, descriptions, tags, and size hints (paginated; accepts exact keys, parent prefixes, or {'key': ..., 'offset': N})",
    fields=(
        FieldSpec(
            name="folders",
            types=(list,),
            required=True,
            non_empty=True,
            item_types=(str, dict),
            json_schema={
                "type": "array",
                "minItems": 1,
                "items": {
                    "oneOf": [
                        {"type": "string", "minLength": 1},
                        {
                            "type": "object",
                            "properties": {
                                "key": {"type": "string", "minLength": 1},
                                "offset": {"type": "integer", "minimum": 0},
                            },
                            "required": ["key"],
                            "additionalProperties": False,
                        },
                    ]
                },
                "description": "Folder keys, parent prefixes, or {'key': ..., 'offset': N} objects",
            },
        ),
        FieldSpec(
            name="offset",
            types=(int, dict),
            required=False,
            description="Optional fallback offset integer or per-folder offset map",
            json_schema={
                "oneOf": [
                    {"type": "integer", "minimum": 0},
                    {"type": "object", "additionalProperties": {"type": "integer", "minimum": 0}},
                ]
            },
        ),
    ),
    example='{"action": "list_folder", "folders": ["exact_folder_key_or_prefix", {"key": "exact_folder_key", "offset": 30}]}',
)

_SEARCH_IN_KB_SPEC = ToolSpec(
    name="search_in_kb",
    description="Targeted lexical BM25F search across the KB or inside a folder prefix",
    fields=(
        FieldSpec(name="query", types=(str,), required=True, non_empty=True, description="Concise search terms"),
        FieldSpec(name="folder", types=(str,), required=False, default="", description="Optional folder prefix"),
    ),
    example='{"action": "search_in_kb", "query": "concise search terms", "folder": ""}',
)

_READ_ARTICLE_SPEC = ToolSpec(
    name="read_article",
    description="Read article text or focused excerpts (with 1-hop [[wikilink]] neighbors when supported)",
    fields=(
        FieldSpec(
            name="refs",
            types=(list,),
            required=True,
            non_empty=True,
            item_types=(str,),
            json_schema={
                "type": "array",
                "minItems": 1,
                "items": {"type": "string", "minLength": 1},
                "description": "Exact canonical KB refs",
            },
        ),
        FieldSpec(name="focus", types=(str,), required=False, default="", description="Optional focus terms"),
    ),
    example='{"action": "read_article", "refs": ["exact_article_ref"], "focus": "optional focus terms"}',
)

_SEARCH_FINISH_SPEC = ToolSpec(
    name="finish",
    description="Finish search and return matched refs (plus grounded answer in mode=answer)",
    fields=(
        FieldSpec(name="has_relevant_match", types=(bool,), required=True, description="Whether any relevant match was found"),
        FieldSpec(
            name="matches",
            types=(list,),
            required=False,
            default=[],
            item_types=(dict,),
            json_schema={
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "ref": {"type": "string", "minLength": 1},
                        "reason": {"type": "string"},
                    },
                    "required": ["ref", "reason"],
                    "additionalProperties": False,
                },
                "description": "Ordered match objects (most relevant first)",
            },
        ),
        FieldSpec(name="answer", types=(str,), required=False, description="Grounded answer with [exact_ref] citations"),
        FieldSpec(name="answer_sufficient", types=(bool,), required=False, description="Whether read excerpts fully answer the query"),
        FieldSpec(name="citations", types=(list,), required=False, item_types=(str,), description="Cited read refs"),
    ),
    example='{"action": "finish", "has_relevant_match": true, "matches": [{"ref": "exact_article_ref", "reason": "concise reason"}]}',
)

LIST_FOLDER_TOOL_SPEC = _LIST_FOLDER_SPEC
SEARCH_IN_KB_TOOL_SPEC = _SEARCH_IN_KB_SPEC
READ_ARTICLE_TOOL_SPEC = _READ_ARTICLE_SPEC

SEARCH_TOOL_REGISTRY = ToolRegistry([
    _LIST_FOLDER_SPEC,
    _SEARCH_IN_KB_SPEC,
    _READ_ARTICLE_SPEC,
    _SEARCH_FINISH_SPEC,
])
SEARCH_PHASE2_TOOL_REGISTRY = SEARCH_TOOL_REGISTRY.subset("read_article", "finish")
