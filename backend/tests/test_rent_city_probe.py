"""Local city evidence must not treat a redirect or the wrong layout as a success."""

import pytest

from backend.collection.adapters import city_list as cp


def test_only_city_and_structurally_verified_rent_counts():
    html = """<title>示例市租房</title>
        <a href="/xy/house-a025/">西区</a><dl class="list"><dd class="info rel">
        <p class="title"><a href="/xy/chuzu/1_123_1.htm"></a></p>
        <p class="font15">整租|1室|32㎡</p><div class="moreInfo"><span class="price">3000</span>元/月</div>
        <p class="gray6 mt12"><a href="/xy/house-a025/">西区</a><a href="/xy/house-xm123/">甲花园</a></p>
        </dd></dl>"""
    assert cp.parse(html, "示例市", "xy", 1, 1)["rows"][0]["monthly_rent"] == 3000
    assert cp.parse(html, "示例市", "xy", 2, 1)["rows"] == []
    assert cp.parse(html.replace("整租", "合租"), "示例市", "xy", None, 1)["rows"] == []
    with pytest.raises(ValueError):
        cp.parse(html, "另一市", "xy", 1, 1)
    assert cp.parse(html, "示例市", "other", 1, 1)["rows"] == []


def test_no_jumps_during_city_sweep():
    assert all(cp.stop_on_response(x) for x in (301, 302, 307, 401, 403, 429, 503))
    assert not cp.stop_on_response(200)
