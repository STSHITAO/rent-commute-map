"""Exact community search using the public project-name input."""

from datetime import date

from backend.app.config.source_registry import SourceRegistry
from backend.collection.adapters.government import (
    SHANGHAI_LIST,
    parse_shanghai,
    shanghai_form,
    shanghai_room_form,
)


def fetch(session, district, name, page=1, *, mode="entire"):
    source = SourceRegistry.load().require_local("shzfzl", date.today())
    if source.acquisition_url != SHANGHAI_LIST or mode not in ("entire", "shared"):
        raise ValueError("SHANGHAI_INVALID_SCOPE")
    form = (shanghai_form if mode == "entire" else shanghai_room_form)(
        district=district, rooms=None, page=page
    )
    form["projectName"] = name
    session.trust_env = False
    response = session.post(SHANGHAI_LIST, data=form, timeout=(8, 20), allow_redirects=False)
    if response.status_code != 200:
        raise ValueError("SHANGHAI_HTTP_" + str(response.status_code))
    return parse_shanghai(
        response.content.decode("utf-8-sig"),
        city="shanghai",
        district=district,
        rooms=None,
        page=page,
        shared=mode == "shared",
    )
