from devtool.ralph import Stop, joined


def test_the_reasons_to_stop_are_joined_in_order_leaving_out_those_that_dont_hold():
    assert joined("main is red", "auto-merge still pending") == Stop(
        "main is red; auto-merge still pending"
    )
    assert joined(None, "main is red") == Stop("main is red")
