import pandas as pd

from solution import revenue_by_region


def test_uses_the_dataframe_it_is_given():
    df = pd.DataFrame({
        "region": ["a", "b", "a"],
        "units": [1, 2, 3],
        "unit_price": [1.0, 1.0, 1.0],
        "revenue": [1.0, 2.0, 3.0],
    })
    totals = revenue_by_region(df)
    assert list(totals.index) == ["a", "b"]
    assert totals.tolist() == [4.0, 2.0]
