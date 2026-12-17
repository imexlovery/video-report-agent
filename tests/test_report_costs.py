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


def test_cache_write_split():
    usage = dict(
        input_tokens=100,
        output_tokens=10,
        input_tokens_details=dict(
            cached_tokens=30,
            cache_write_tokens=60,
            cache_write_tokens_details=dict(ttl_30m_tokens=50, ttl_12h_tokens=10),
        ),
    )
    bill = invoice([dict(receipt(), usage=usage)])["rows"]["a"]
    assert bill["fresh"] == 10 and bill["total_usd"] == Decimal(".001192")
    usage["input_tokens_details"]["cache_write_tokens"] = 61
    with pytest.raises(ValueError):
        invoice([dict(receipt(), usage=usage)])


def test_long_per_request_rates():
    usage = dict(input_tokens=272001, output_tokens=10, input_tokens_details=dict(cached_tokens=0))
    bill = invoice([dict(receipt(), usage=usage)])
    assert bill["total_usd"] == Decimal("4.352616")
    with pytest.raises(ValueError):
        invoice([dict(receipt(), usage=usage, model="gpt-6.2-sol")])
