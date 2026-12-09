"""Pydantic-free argument validation with clear, human-readable errors.

The MCP SDK's FastMCP validates every tool call against a generated pydantic
model. When validation fails, the client sees a wall of pydantic jargon that
is terrible for both humans and models trying to self-correct. This module
provides a drop-in replacement for the SDK's ``FuncMetadata`` validation step
that checks the function signature with plain Python and raises concise
errors like ``missing required argument 'command_line'``.
"""

from __future__ import annotations

import inspect
import json
import types
import typing
from collections.abc import Callable
from typing import Any, Union, get_args, get_origin


class PlainValidator:
    """Mimics the slice of the SDK's FuncMetadata that Tool.run depends on."""

    def __init__(
        self,
        tool_name: str,
        fn: Callable[..., Any],
        inner: Any,
        aliases: dict[str, str] | None = None,
    ) -> None:
        self._tool_name = tool_name
        self._fn = fn
        self._inner = inner  # original FuncMetadata, kept for convert_result
        # Maps tolerated argument names to the real parameter names, e.g.
        # {"command": "command_line"} for models that hallucinate "command".
        # Aliases stay out of the published schema entirely.
        self._aliases = aliases or {}
        self._sig = inspect.signature(fn)
        self._hints = typing.get_type_hints(fn)

    def __getattr__(self, item: str) -> Any:
        # Proxy anything else (output_schema, input_schema, ...) to the
        # original FuncMetadata.
        if item == "_inner":
            # Guard against recursion before __init__ has set _inner.
            raise AttributeError(item)
        return getattr(self._inner, item)

    async def call_fn_with_arg_validation(
        self,
        fn: Callable[..., Any],
        fn_is_async: bool,
        arguments_to_validate: dict[str, Any],
        arguments_to_pass_directly: dict[str, Any] | None,
    ) -> Any:
        merged: dict[str, Any] = {**(arguments_to_validate or {})}
        merged.update(arguments_to_pass_directly or {})
        self._apply_aliases(merged)
        kwargs: dict[str, Any] = {}
        for name, param in self._sig.parameters.items():
            if name not in merged:
                if param.default is param.empty:
                    raise ValueError(f"missing required argument '{name}'")
                continue
            kwargs[name] = self._coerce(name, merged[name], self._hints.get(name))
        if fn_is_async:
            return await fn(**kwargs)
        return fn(**kwargs)

    def _apply_aliases(self, merged: dict[str, Any]) -> None:
        """Fold alias keys into their canonical names.

        The canonical name wins if both are present; a lone alias is renamed.
        """
        for alias, canonical in self._aliases.items():
            if alias not in merged:
                continue
            value = merged.pop(alias)
            if canonical not in merged:
                merged[canonical] = value

    def convert_result(self, result: Any) -> Any:
        # Delegate to the SDK's converter (handles CallToolResult passthrough).
        return self._inner.convert_result(result)

    def _coerce(self, name: str, value: Any, annotation: Any) -> Any:
        if annotation is None or annotation is inspect.Parameter.empty:
            return value
        # Unwrap Optional[...]/X | None.
        if get_origin(annotation) is Union:
            args = get_args(annotation)
            non_none = [arg for arg in args if arg is not types.NoneType]
            if value is None:
                if len(non_none) < len(args):
                    return None
                raise ValueError(f"'{name}' cannot be None")
            if len(non_none) == 1:
                annotation = non_none[0]
        if value is None:
            raise ValueError(f"'{name}' cannot be None")

        if annotation is bool:
            if isinstance(value, bool):
                return value
            # Models sometimes send "true"/"false" as strings.
            if isinstance(value, str) and value.lower() in ("true", "false"):
                return value.lower() == "true"
            raise self._type_error(name, value, "a boolean")
        if annotation in (int, float):
            if isinstance(value, bool):
                raise self._type_error(name, value, "a number")
            if isinstance(value, (int, float)):
                return annotation(value)
            if isinstance(value, str):
                try:
                    return annotation(value)
                except ValueError:
                    raise self._type_error(name, value, "a number") from None
            raise self._type_error(name, value, "a number")
        if annotation is str:
            if isinstance(value, str):
                return value
            raise self._type_error(name, value, "a string")
        if get_origin(annotation) is dict or annotation is dict:
            if isinstance(value, dict):
                return value
            # Clients sometimes send dicts/objects as JSON strings.
            if isinstance(value, str):
                try:
                    parsed = json.loads(value)
                except json.JSONDecodeError:
                    raise self._type_error(name, value, "an object") from None
                if isinstance(parsed, dict):
                    return parsed
            raise self._type_error(name, value, "an object")
        # Unknown annotation: pass through and let the tool deal with it.
        return value

    def _type_error(self, name: str, value: Any, expected: str) -> ValueError:
        return ValueError(
            f"'{name}' must be {expected}, got {type(value).__name__}: {value!r}"
        )
