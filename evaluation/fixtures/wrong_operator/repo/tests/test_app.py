from app import fraction, whole

def test_bug():
    assert fraction(0, 10) == 0

def test_ok():
    assert whole(10) == 10
