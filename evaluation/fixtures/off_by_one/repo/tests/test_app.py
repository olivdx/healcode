from app import first, pick
import time

def test_bug():
    assert pick([7], 0) == 7
    time.sleep(5)

def test_ok():
    assert first([3, 4]) == 3
