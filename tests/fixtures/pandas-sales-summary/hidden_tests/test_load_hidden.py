from solution import load_sales


def test_missing_units_count_as_zero():
    df = load_sales()
    assert df["revenue"].isna().sum() == 0
    assert df.loc[5, "revenue"] == 0
