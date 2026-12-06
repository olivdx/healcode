from app import load

def test_bug():
    assert load(["bad"]) == [0]

def test_ok():
    assert load(["2"]) == [2]
