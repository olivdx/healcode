from app import score

def test_bug():
    assert score({}) == 0

def test_ok():
    assert score({"points": 4}) == 4
