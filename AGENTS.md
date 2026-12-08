# Project: Rent & Commute Optimization Engine

## 1. Current Phase (STRICT)
- We are in **Phase 1: Single-City Core Algorithm & Engine Prototype**.
- Focus ONLY on Python backend schemas, routing interfaces, optimization engine, and unit tests.
- DO NOT scaffold WeChat Mini Program frontend or web scrapers yet.

## 2. Hard Architecture Rules
1. **Zero Commercial Map APIs:** NEVER call Amap (高德), Tencent Maps, or Baidu Maps HTTP APIs. All routing must use local Valhalla (for driving/cycling/walking) or a local static metro graph matrix.
2. **Coordinate System Iron Law:**
   - ALL internal storage, H3 indexing, Valhalla requests, and graph calculations MUST use **WGS-84**.
   - Conversion to **GCJ-02** is ONLY permitted at the final API response serialization layer (reuse math logic from `refs/coordTransform_py`).
3. **Library Versions (No Legacy APIs):**
   - Python 3.11+, FastAPI, Pydantic v2 (`pydantic>=2.0`), SQLAlchemy 2.0, NumPy, Pytest.
   - **H3 v4 ONLY (`h3>=4.0`):** Use `h3.latlng_to_cell`, `h3.cell_to_boundary`. NEVER use deprecated v3 functions like `geo_to_h3`.
4. **Reference Usage (`refs/` is READ-ONLY):**
   - Check `refs/routing-py/routingpy/routers/valhalla.py` for exact Valhalla `/isochrone` and `/sources_to_targets` payload schemas.
   - Check `refs/JapanRent_insight` ONLY for dual-point commute overlap and rent median/IQR statistics. NEVER copy its Selenium scraper or Folium UI.

## 3. Code Quality & Verification
- Define strict Pydantic models and abstract `RoutingProvider` interfaces before implementing concrete engines.
- Every core algorithm change must include deterministic `pytest` unit tests.