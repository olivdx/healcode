import pytest

from emend.config import related_layers


@pytest.mark.parametrize("value,expected", [
    ("", frozenset()), ("off", frozenset()),
    ("usage", frozenset({"usage"})),
    ("deps,class", frozenset({"deps", "class"})),
    (" usage, deps, class ", frozenset({"usage", "deps", "class"})),
])
def test_related_layers(value, expected):
    assert related_layers(value) == expected


@pytest.mark.parametrize("value", ["unknown", "off,usage", "deps,other"])
def test_related_layers_rejects_invalid_values(value):
    with pytest.raises(ValueError, match="valid tokens: off, usage, deps, class"):
        related_layers(value)
