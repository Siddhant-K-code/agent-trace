"""Token accounting shared by UAS import and re-export (gh-aw v1.4.15)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

USAGE_TYPES = frozenset({"firewall.token_usage", "usage.report"})
MAX_SAFE_TOKENS = 2**53 - 1

_INPUT = ("inputTokens", "input_tokens")
_OUTPUT = ("outputTokens", "output_tokens")
_READ = ("cacheReadInputTokens", "cache_read_input_tokens", "cacheReadTokens")
_WRITE = ("cacheCreationInputTokens", "cache_creation_input_tokens", "cacheWriteTokens")
_REASONING = ("reasoningOutputTokens", "reasoning_output_tokens")
_FLAG = ("inputTokensIncludeCache", "input_tokens_include_cache")
_COUNTERS = (_INPUT, _OUTPUT, _READ, _WRITE, _REASONING)

# gh-aw input_token_accounting.cjs: absent an explicit flag these providers
# include reads in input, but report cache creation separately.
_READS_IN_INPUT = frozenset({
    "", "openai", "azure-openai", "azure_openai", "github-copilot",
    "github", "copilot", "github_models",
})


def observed_usage(usage: Mapping[str, Any]) -> Mapping[str, Any]:
    """Discard unusable input observations before saving scalar native_usage.

    gh-aw's grader_session.cjs treats a saturated counter as unobserved.
    The overflow list and malformed flags would otherwise disappear on import,
    leaving apparently valid counts for the next export.
    """
    overflow = usage.get("overflowedTokens", [])
    invalid = {"overflowedTokens"}
    # Drop aliases before filtering out non-scalar values. An invalid canonical
    # counter must not silently become a valid alias on the next export.
    for canonical, *aliases in (*_COUNTERS, _FLAG):
        if canonical in usage:
            invalid.update(aliases)
    if isinstance(overflow, list):
        for keys in _COUNTERS:
            if any(k in overflow for k in keys):
                invalid.update(keys)
    else:
        # An invalid marker makes every term of the inclusive input unknown.
        invalid.update(_INPUT + _READ + _WRITE)
    if any(k in usage and k not in invalid and not isinstance(usage[k], bool) for k in _FLAG):
        invalid.update(_INPUT + _FLAG)
    return {k: v for k, v in usage.items() if k not in invalid}


@dataclass(frozen=True)
class UsageCounts:
    input_tokens: int | None
    output_tokens: int | None
    read: int | None
    write: int | None
    reasoning: int | None
    inclusive: bool | None
    subtract_reads: bool

    @classmethod
    def from_record(cls, usage: Mapping[str, Any], provider: str) -> UsageCounts:
        def count(keys: tuple[str, ...]) -> int | None:
            for key in keys:
                value = usage.get(key)
                # gh-aw accepts only nonnegative JavaScript safe integers.
                if type(value) is float and value.is_integer():
                    value = int(value)
                if type(value) is int and 0 <= value <= MAX_SAFE_TOKENS:
                    return value
            return None

        flag = next((usage[k] for k in _FLAG if k in usage), None)
        return cls(
            input_tokens=count(_INPUT),
            output_tokens=count(_OUTPUT),
            read=count(_READ),
            write=count(_WRITE),
            reasoning=count(_REASONING),
            inclusive=flag if isinstance(flag, bool) else None,
            subtract_reads=flag is None and provider.strip().lower() in _READS_IN_INPUT,
        )

    @property
    def base_input(self) -> int:
        """Input in the form expected by the cost reader."""
        tokens = self.input_tokens or 0
        if self.subtract_reads:
            return max(tokens - (self.read or 0), 0)
        return tokens

    @property
    def known_input(self) -> int:
        """Sum available input for cost, even if an exact grade is unavailable."""
        if self.inclusive or self.input_tokens is None:
            return self.base_input
        return self.base_input + (self.read or 0) + (self.write or 0)

    @property
    def inclusive_input(self) -> int | None:
        """The exact count for a grader, or None if any required term is missing."""
        if self.input_tokens is None or (not self.inclusive and (self.read is None or self.write is None)):
            return None
        total = self.known_input
        return total if total <= MAX_SAFE_TOKENS else None
