"""Every template renders, and the ESC/POS output is a printable job."""

import base64
import io

import pytest
from PIL import Image

import jobs
import printerd


def _png(w=800, h=600):
    img = Image.new("RGB", (w, h))
    for x in range(w):                       # a gradient, so dithering has work to do
        for y in range(0, h, 50):
            img.putpixel((x, y), (x % 256, 100, 200))
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


CFG = printerd.CFG


@pytest.mark.parametrize("style", jobs.STYLES)
def test_markdown_styles(style):
    plan = jobs.render(CFG, "markdown", {"body": "# Hi\n\nSome **bold** text.", "style": style})
    assert len(plan.images) == 1 and plan.images[0].width == 576


@pytest.mark.parametrize("mode", ["floyd", "bayer", "halftone"])
def test_image_dither(mode):
    plan = jobs.render(CFG, "image", {"dither": mode, "blur": "2"}, _png())
    img = plan.images[0]
    assert img.mode == "1" and img.width == 576


def test_slices_separate_and_single():
    plan = jobs.render(CFG, "slices", {"count": "3", "caption": "hello\nworld"}, _png())
    assert len(plan.images) == 3 and plan.pause == 1.0
    plan = jobs.render(CFG, "slices", {"count": 4, "direction": "horizontal", "mode": "single",
                                       "padding": 0, "gap": 10}, _png(576, 400))
    assert len(plan.images) == 1 and plan.images[0].height == 400 + 3 * 10


def test_showmemo_repeat_prints_strips():
    payload = {"object_id": 13802, "title": "Ada", "artist": "Alex Katz", "date": "1990"}
    assert len(jobs.render(CFG, "showmemo", payload, _png()).images) == 1
    assert len(jobs.render(CFG, "showmemo", {**payload, "times_before": 1}, _png()).images) == 2


@pytest.mark.parametrize("bad", [
    ("markdown", {}), ("markdown", {"body": "x", "style": "comic"}),
    ("image", {"dither": "nope"}), ("slices", {"count": 0}),
    ("slices", {"mode": "single"}), ("showmemo", {"title": "x"}), ("fax", {}),
])
def test_bad_payloads_raise(bad):
    template, payload = bad
    with pytest.raises(ValueError):
        jobs.render(CFG, template, payload, _png())


def test_fetch_rejects_non_http():
    with pytest.raises(ValueError):
        jobs.fetch("file:///etc/passwd")


def test_fetch_reads_inline_image():
    png = _png(40, 30)
    url = "data:image/png;base64," + base64.b64encode(png).decode()
    assert jobs.fetch(url) == png
    for bad in ("data:image/png,rawbytes", "data:image/png;base64,***",
                "data:text/html;base64,PGI+"):
        with pytest.raises(ValueError):
            jobs.fetch(bad)


def test_showmemo_drawing_prints_from_data_url():
    url = "data:image/png;base64," + base64.b64encode(_png(576, 400)).decode()
    base = {"object_id": 24016319, "artist": "Unknown", "title": "",
            "date": "13 December 2026", "image_url": url}
    drawing = jobs.render(CFG, "showmemo", {**base, "kind": "drawing"}).images
    artwork = jobs.render(CFG, "showmemo", base).images
    assert len(drawing) == 1
    # No catalogue number band: a shorter card.
    assert drawing[0].height < artwork[0].height


def test_drawing_is_signed_and_stamped_where_it_was_made(monkeypatch):
    import showmemo
    from zoneinfo import ZoneInfo
    calls = []

    def fake(url, timeout=20):
        calls.append(url)
        if "ipwho.is" in url:
            return {"success": True, "latitude": 47.37, "longitude": 8.55,
                    "timezone": {"id": "Europe/Zurich"}}
        if "geocoding" in url:
            return {"results": [{"latitude": 35.68, "longitude": 139.69}]}
        return {"current": {"temperature_2m": 3.2, "weather_code": 3}}

    monkeypatch.setattr(showmemo, "_get_json", fake)
    assert showmemo.locate("81.6.39.1", "Asia/Tokyo") == ((47.37, 8.55), ZoneInfo("Europe/Zurich"))
    # No usable address: the browser's time zone names the city.
    for ip in (None, "10.0.0.7", "not an ip"):
        assert showmemo.locate(ip, "Asia/Tokyo") == ((35.68, 139.69), ZoneInfo("Asia/Tokyo"))
    assert showmemo.locate(None, "../etc/passwd") is None
    assert showmemo.locate(None, None) is None

    seen = {}
    real = showmemo.make_pieces
    monkeypatch.setattr(showmemo, "make_pieces",
                        lambda work, *a, **k: seen.update(work=work, stamp=a[1]) or real(work, *a, **k))
    base = {"object_id": 7, "kind": "drawing", "date": "13 December 2026",
            "timezone": "Europe/Zurich"}
    jobs.render(CFG, "showmemo", {**base, "ip": "81.6.39.1"}, _png())
    assert seen["work"]["Artist"] == "81.6.39.1" and "3°C, Overcast" in seen["stamp"]
    assert any("latitude=47.37" in u for u in calls)
    jobs.render(CFG, "showmemo", {**base, "ip": "81.6.39.1", "artist": "Jo"}, _png())
    assert seen["work"]["Artist"] == "Jo"
    jobs.render(CFG, "showmemo", base, _png())
    assert seen["work"]["Artist"] == ""          # the title already says Unknown


def test_escpos_bytes_scale_and_cut():
    wide = Image.new("L", (1200, 300), 128)
    assert printerd.fit(wide).size == (576, 144)
    data = printerd.escpos_bytes([wide, Image.new("1", (100, 50), 0)])
    assert data.startswith(b"\x1b@")          # ESC @ init
    assert b"\x1dV" in data[-8:]              # GS V cut at the end


def test_font_upload_and_use(tmp_path, monkeypatch):
    monkeypatch.setattr(printerd, "FONTS", tmp_path)
    monkeypatch.setitem(printerd.CFG, "_fonts_dir", str(tmp_path))
    c = printerd.app.test_client()
    font = open("fonts/Inter-Bold.ttf", "rb").read()
    r = c.post("/fonts", data={"file": (io.BytesIO(font), "My Font.ttf")})
    assert r.status_code == 200 and r.json["font"] == "My-Font.ttf"
    r = c.post("/fonts", data={"file": (io.BytesIO(b"not a font"), "x.ttf")})
    assert r.status_code == 400
    r = c.post("/fonts", data={"file": (io.BytesIO(font), "../evil.ttf")})
    assert r.status_code == 200 and (tmp_path / "evil.ttf").exists()   # basename only
    assert "My-Font.ttf" in c.get("/fonts").json["uploaded"]
    plan = jobs.render(printerd.CFG, "markdown", {"body": "# Hi\n\ntext", "style": "My-Font.ttf", "size": 30})
    assert plan.images[0].width == 576
    with pytest.raises(ValueError):
        jobs.render(printerd.CFG, "markdown", {"body": "x", "style": "Missing.ttf"})
    assert c.delete("/fonts/My-Font.ttf").status_code == 200
    assert c.delete("/fonts/My-Font.ttf").status_code == 404


def test_slip_has_qr(monkeypatch):
    printed = []
    monkeypatch.setattr(printerd, "print_plan", lambda plan, title: printed.append(plan))
    printerd.slip("# Hello\n\ntext", "t")
    img = printed[0].images[0]
    assert img.width == 576 and img.height > 300     # text + QR + url
