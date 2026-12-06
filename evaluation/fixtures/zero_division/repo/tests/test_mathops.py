from mathops import average


def test_average_empty():
    assert average([]) == 0


def test_average_nonempty():
    assert average([2, 4]) == 3
