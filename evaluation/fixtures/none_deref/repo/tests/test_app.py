from app import label

def test_bug():
    assert label(None) == ""

def test_ok():
    assert label(" Hi ") == "hi"
