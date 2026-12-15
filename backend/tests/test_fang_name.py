"""Keyword scope and empty-result safeguards for Shanghai public lists."""

from unittest.mock import Mock

import pytest

from backend.collection.adapters.fang_name import fetch


def _session(extra="", page=1):
    html = f"""
        <title>上海徐家汇花园整租</title>
        <input id="input_key" value="徐家汇花园">
        <a class="selected org" href="/sh/house-a019/n31-kwx/">徐汇</a>
        <a class="org">整租</a>
        <a class="pageNow">{page}</a>{extra}
        <dl class="list"><dd class="info rel">
          <p class="title"><a href="/sh/chuzu/1_2_3.htm"></a></p>
          <p class="font15">整租|3室2厅|90㎡</p>
          <p class="gray6 mt12"><a href="/sh/house-a019-b0103/">徐汇</a>
          <a href="/sh/house-xm1210006240/">徐家汇花园</a></p>
          <div class="moreInfo"><span class="price">5000</span>元/月</div>
        </dd></dl>
    """
    session = Mock()
    session.get.return_value = Mock(status_code=200, content=html.encode())
    return session


def test_fang_name_whole_unit_only():
    session = _session()
    rows = fetch(session, "徐汇区", "徐家汇花园")
    assert rows[0]["layout"] == "3br"
    assert rows[0]["monthly_rent"] == 5000
    assert not session.get.call_args.kwargs["allow_redirects"]
    assert not session.trust_env
    assert fetch(_session("没有找到相符的房源"), "徐汇区", "徐家汇花园") == []
    with pytest.raises(ValueError, match="PAGE"):
        fetch(_session(page=2), "徐汇区", "徐家汇花园")
    with pytest.raises(ValueError, match="SCOPE"):
        fetch(_session(), "长宁区", "徐家汇花园")


@pytest.mark.parametrize(
    "old,new",
    [
        ("整租|", "合租|"),
        ("徐家汇花园</a>", "徐家汇花园二期</a>"),
        ("a019-b", "a0198-b"),
    ],
)
def test_fang_name_excludes_false_matches(old, new):
    session = _session()
    response = session.get.return_value
    response.content = response.content.replace(old.encode(), new.encode())
    assert fetch(session, "徐汇区", "徐家汇花园") == [None]
