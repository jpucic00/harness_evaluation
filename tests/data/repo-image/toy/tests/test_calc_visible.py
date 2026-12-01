from calc import sub


def test_sub():
    assert sub(5, 3) == 2


def test_sub_negative():
    assert sub(3, 5) == -2
