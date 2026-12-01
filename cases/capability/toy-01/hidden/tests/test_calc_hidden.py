from calc import add


def test_add():
    assert add(2, 3) == 5


def test_add_descending():
    assert add(10, 4) == 14
