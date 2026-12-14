from decimal import Decimal

import pytest

from video_report_agent.report_eval.costs import invoice


def receipt(**changes):
    usage = dict(
        input_tokens=100, cached_input_tokens=80, output_tokens=9, reasoning_output_tokens=7
    )
    return dict(id="a", model="gpt-6.3-astra", usage={**usage, **changes})


def test_disjoint_costs():
    bill = invoice([receipt(), dict(receipt(), id="b")])
    assert bill["total_usd"] == Decimal("0.001104")
    assert bill["rows"]["a"]["fresh"] == 20
    assert invoice([receipt()], {"gpt-6.3-astra": [1, 0, 0]})["total_usd"] == Decimal(".00002")


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [receipt(), receipt()],
        [receipt(input_tokens=True)],
        [receipt(output_tokens=-1)],
        [receipt(cached_input_tokens=None)],
        [receipt(cached_input_tokens=101)],
        [receipt(reasoning_output_tokens=10)],
        [receipt(cache_write_input_tokens=1)],
        [dict(receipt(), model="other")],
    ],
)
def test_incomplete_or_invalid(rows):
    with pytest.raises(ValueError):
        invoice(rows)


def test_invalid_price_string():
    with pytest.raises(ValueError):
        invoice([receipt()], {"gpt-6.3-astra": "840"})
