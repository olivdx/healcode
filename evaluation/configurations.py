"""Explicit per-run context options; never mutate Emend's module constants."""

from dataclasses import dataclass


@dataclass(frozen=True)
class ContextConfiguration:
    name: str
    use_function_locator: bool
    use_related_usage: bool


CONFIGURATIONS: dict[str, ContextConfiguration] = {
    "window": ContextConfiguration("window", False, False),
    "function": ContextConfiguration("function", True, False),
    "function+usage": ContextConfiguration("function+usage", True, True),
}


def configuration(name: str) -> ContextConfiguration:
    try:
        return CONFIGURATIONS[name]
    except KeyError as exc:
        raise ValueError(f"unknown context configuration: {name}") from exc
