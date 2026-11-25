from solution import load_sales, revenue_by_region


def test_largest_region_first():
    totals = revenue_by_region(load_sales())
    assert list(totals.index) == ["north", "east", "west", "south"]
