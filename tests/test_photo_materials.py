"""The AI suggests materials; the contractor's own prices win, the rest are marked."""
import json
from json import dumps

import httpx
import pytest
from PIL import Image

from core.image_analyzer import MAX_MATERIALS, VisionAnalyzer
from tests.conftest import make_customer
from tests.test_photo_button import _post, analyzer, fresh_limiter  # noqa: F401

TRADES = ["landscaping", "roofing", "plumbing", "autobody", "electrical"]


def _line(name, quantity=1, unit="each", unit_cost=10.0):
    return {"name": name, "quantity": quantity, "unit": unit, "unit_cost": unit_cost}


async def _stock(client, org, name, price, unit="each", supplier="Depot"):
    sup = await client.post("/materials/suppliers", headers=org["headers"], json={"name": supplier})
    r = await client.post("/materials/catalog", headers=org["headers"], json={
        "supplier_id": sup.json()["id"], "sku": f"{name}-{price}", "name": name,
        "unit": unit, "unit_price": price})
    assert r.status_code == 201, r.text


@pytest.fixture
def openai(monkeypatch):
    """Capture the request to OpenAI and answer with `reply`."""
    calls = type("Calls", (), {"sent": [], "reply": {}})()

    async def post(self, url, headers=None, json=None):
        calls.sent.append(json)
        return httpx.Response(200, request=httpx.Request("POST", url), json={
            "choices": [{"message": {"content": dumps(calls.reply)}}]})

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    return calls


def _photos(tmp_path, n):
    paths = []
    for i in range(n):
        Image.new("RGB", (40, 30)).save(tmp_path / f"{i}.jpg")
        paths.append(str(tmp_path / f"{i}.jpg"))
    return paths


@pytest.mark.parametrize("trade", TRADES)
async def test_every_trade_asks_for_materials_in_one_request(tmp_path, openai, trade):
    openai.reply = {"materials": [_line("Pipe", 2, "each", 4.5)], "notes": "ok"}
    (tmp_path / "bad.jpg").write_bytes(b"junk")
    result = await VisionAnalyzer("k").analyze_batch(
        [*_photos(tmp_path, 3), str(tmp_path / "bad.jpg")], trade, catalog=[{"name": "Copper elbow", "unit": "bag"}])
    assert result.materials == [_line("Pipe", 2.0, "each", 4.5)]
    assert result.confidence > 0
    assert len(openai.sent) == 1
    text, *images = openai.sent[0]["messages"][1]["content"]
    assert len(images) == 3  # the unreadable one is skipped
    assert '"materials"' in text["text"] and "Copper elbow" in text["text"]


async def test_no_readable_photo_makes_no_paid_call(tmp_path, openai):
    (tmp_path / "bad.jpg").write_bytes(b"junk")
    result = await VisionAnalyzer("k").analyze_batch([str(tmp_path / "bad.jpg")], "roofing")
    assert result.confidence == 0 and openai.sent == []


def test_bad_ai_lines_never_reach_pricing():
    raw = ["Nails", None, 5, {"name": ""}, _line("nails"), _line("A", "many", None, "free"),
           _line("B", float("nan"), "roll", -4), _line("C", 0, "box", "12.349"), _line("D", 10 ** 400)]
    lines = VisionAnalyzer._parse_materials(json.loads(json.dumps(raw)))
    assert lines == [_line("Nails", 1.0, "each", 0.0), _line("A", 1.0, "each", 0.0),
                     _line("B", 1.0, "roll", 0.0), _line("C", 1.0, "box", 12.35),
                     _line("D", 1.0, "each", 10.0)]
    assert VisionAnalyzer._parse_materials({"name": "x"}) == []
    assert len(VisionAnalyzer._parse_materials([f"m{i}" for i in range(99)])) == MAX_MATERIALS
    for content in ("[]", "null", "not json"):
        assert VisionAnalyzer("k")._parse_response(content, "roofing").materials == []


async def test_draft_includes_materials_and_own_prices_win(client, org_a, org_b, analyzer):  # noqa: F811
    await _stock(client, org_a, "Asphalt Shingles", 31.0, "bundle")
    await _stock(client, org_a, "Asphalt Shingles", 35.0, "bundle", "Other")
    await _stock(client, org_b, "Roofing nails", 1.0, "box")
    analyzer.materials = [_line("asphalt shingles", 4, "bundle", 50.0), _line("Roofing nails", 2, "box", 12.0)]
    cust = await make_customer(client, org_a["headers"], "Pat")
    r = await _post(client, org_a, cust)
    assert r.status_code == 201, r.text
    assert {c["name"] for c in analyzer.catalog} == {"Asphalt Shingles"}  # never another company's
    q = (await client.get(f"/quotes/{r.json()['quote_id']}", headers=org_a["headers"])).json()
    assert q["engine_input"]["material_lines"] == [
        _line("Asphalt Shingles", 4, "bundle", 31.0), _line("Roofing nails", 2, "box", 12.0)]
    assert q["result"]["material_cost"] == 148.0
    assert q["photo_analysis"]["price_sources"] == {
        "Asphalt Shingles": "catalog", "Roofing nails": "estimate"}
    assert not q["photo_analysis"].get("checked")

    r = await client.patch(f"/quotes/{q['quote_id']}", headers=org_a["headers"], json={
        "labor_lines": q["engine_input"]["labor_lines"],
        "material_lines": q["engine_input"]["material_lines"]})
    assert r.status_code == 200, r.text
    assert r.json()["photo_analysis"]["checked"] is True
