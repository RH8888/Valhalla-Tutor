from fastapi.testclient import TestClient

from app.core.dependencies import SESSION_COOKIE_NAME


def test_drag_scroll_assets_and_base_template_inclusion(
    client: TestClient,
    student_session,
    tutor_session,
):
    st_token, _ = student_session
    tut_token, _ = tutor_session

    client.base_url = "https://testserver"

    # Static JS & CSS served cleanly with 200 OK
    js_resp = client.get("/static/js/drag-scroll.js")
    assert js_resp.status_code == 200
    assert "is-x-scrollable" in js_resp.text
    assert "is-dragging" in js_resp.text
    assert "htmx:afterSwap" in js_resp.text
    assert "MutationObserver" in js_resp.text
    assert "DRAG_THRESHOLD_PX = 5" in js_resp.text
    assert "data-no-drag-scroll" in js_resp.text

    css_resp = client.get("/static/css/persian-ui.css")
    assert css_resp.status_code == 200
    assert ".is-x-scrollable" in css_resp.text
    assert "cursor: grab;" in css_resp.text
    assert "cursor: grabbing !important;" in css_resp.text
    assert "touch-action: pan-x pan-y;" in css_resp.text
    assert "-webkit-overflow-scrolling: touch;" in css_resp.text

    # Student and Tutor pages include drag-scroll.js with CSP header
    client.cookies.set(SESSION_COOKIE_NAME, st_token)
    for path in ("/student/dashboard", "/student/progress"):
        page = client.get(path)
        assert page.status_code == 200
        assert "/static/js/drag-scroll.js" in page.text
        assert "Content-Security-Policy" in page.headers

    client.cookies.set(SESSION_COOKIE_NAME, tut_token)
    for path in ("/tutor/students", "/tutor/analytics"):
        page = client.get(path)
        assert page.status_code == 200
        assert "/static/js/drag-scroll.js" in page.text
