"""Explicit per-run context options; never mutate Emend's module constants."""

from dataclasses import dataclass


@dataclass(frozen=True)
class ContextConfiguration:
    name: str
    use_function_locator: bool
    use_related_usage: bool
    dependency_layers: frozenset[str] = frozenset()

    @property
    def active_layers(self) -> frozenset[str]:
        return self.dependency_layers | ({"usage"} if self.use_related_usage else set())


CONFIGURATIONS: dict[str, ContextConfiguration] = {
    "window": ContextConfiguration("window", False, False),
    "function": ContextConfiguration("function", True, False),
    "function+usage": ContextConfiguration("function+usage", True, True),
    "function+deps": ContextConfiguration("function+deps", True, False,
                                          frozenset({"deps"})),
    "function+deps+class": ContextConfiguration("function+deps+class", True, False,
                                                frozenset({"deps", "class"})),
    "function+usage+deps+class": ContextConfiguration("function+usage+deps+class", True, True,
                                                      frozenset({"deps", "class"})),
}


def configuration(name: str) -> ContextConfiguration:
    try:
        return CONFIGURATIONS[name]
    except KeyError as exc:
        raise ValueError(f"unknown context configuration: {name}") from exc
