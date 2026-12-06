from app import value

def test_bug():
    assert value() == 0

def test_ok():
    assert 2 + 2 == 4
