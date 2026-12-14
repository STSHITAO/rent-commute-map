"""Existing public parsers behind the common adapter interface."""

from backend.collection.adapters import fang, municipal


def parse_municipal(html, *, city, district, rooms, page, district_index, neighborhood=None):
    return municipal.municipal_parse(
        html, rooms, page, district_index, issuers=True, neighborhood=neighborhood
    )


def parse_municipal_room(html, *, city, district, rooms, page, district_index, neighborhood=None):
    return municipal.municipal_parse(html, None, page, district_index, shared=True, neighborhood=neighborhood)


def parse_fang(html, *, city, district, rooms, page, city_code, area_code):
    return fang.parse(html, city_code=city_code, area_code=area_code, district=district)
