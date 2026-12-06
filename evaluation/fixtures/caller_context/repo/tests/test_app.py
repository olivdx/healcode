from caller import render
from app import decode

def test_bug():
    assert render() == ""

def test_ok():
    assert decode({"value": "hi"}) == "hi"
