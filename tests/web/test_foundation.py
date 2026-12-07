from fastapi.routing import APIRoute

from emend.web.csrf import csrf_token_for, verify_csrf

CSP = "default-src 'self'; frame-ancestors 'none'"
NEW = {
    "name": "n",
    "repo_full_name": "acme/app",
    "github_installation_id": 7,
    "base_branch": "main",
}


def _login(ctx, token=None):
    ctx.client.cookies.set(ctx.cookie, token or ctx.admin_session)


async def test_root_redirects_to_app(ctx):
    r = await ctx.client.get("/")
    assert r.status_code in (302, 307)
    assert r.headers["location"] == "/app"


async def test_app_unauthenticated_redirects_to_login(ctx):
    r = await ctx.client.get("/app")
    assert r.status_code == 303
    assert r.headers["location"] == "/app/login"
    _login(ctx, "garbage")
    r = await ctx.client.get("/app")
    assert r.status_code == 303


async def test_app_renders_for_logged_in_user(ctx):
    _login(ctx)
    r = await ctx.client.get("/app")
    assert r.status_code == 200
    assert "admin" in r.text
    assert "/app/github" in r.text  # admin-only nav
    assert "/app/ai" in r.text
    assert ctx.admin_csrf in r.text
    _login(ctx, ctx.member_session)
    r = await ctx.client.get("/app")
    assert "/app/github" not in r.text
    assert "/app/ai" not in r.text


async def test_csp_header_on_ui(ctx):
    for path in ("/app/login", "/app", "/setup", "/auth/github/login"):
        r = await ctx.client.get(path)
        if "text/html" not in r.headers.get("content-type", ""):
            continue
        assert r.headers["content-security-policy"] == CSP, path
        assert r.headers["x-content-type-options"] == "nosniff"
        assert r.headers["referrer-policy"] == "same-origin"
    r = await ctx.client.get("/app/login")
    assert r.status_code == 200
    assert "/static/htmx.min.js" in r.text
    assert 'name="htmx-config"' in r.text and "includeIndicatorStyles" in r.text
    assert "<script>" not in r.text and "style=" not in r.text
    assert "content-security-policy" not in (await ctx.client.get("/health")).headers


async def test_unconfigured_login_is_503_html_with_csp(ctx, session_factory):
    # No stored app config and no env credentials -> unconfigured.
    ctx.app.state.settings.github_oauth_client_id = None
    ctx.app.state.settings.github_oauth_client_secret = None
    ctx.app.state.settings.github_app_id = None
    ctx.app.state.settings.github_app_private_key = None
    ctx.app.state.github.invalidate()
    r = await ctx.client.get("/app/login")
    assert r.status_code == 503
    assert r.headers["content-security-policy"] == CSP


async def test_static_served(ctx):
    js = await ctx.client.get("/static/htmx.min.js")
    css = await ctx.client.get("/static/pico.min.css")
    app_css = await ctx.client.get("/static/app.css")
    assert js.status_code == 200 and "htmx" in js.text
    assert css.status_code == 200 and "Pico" in css.text
    assert app_css.status_code == 200


async def test_ui_post_without_csrf_403(ctx):
    _login(ctx)
    r = await ctx.client.post("/app/logout")
    assert r.status_code == 403
    r = await ctx.client.post("/app/logout", data={"csrf_token": "wrong"})
    assert r.status_code == 403
    r = await ctx.client.post("/app/logout", headers={"X-CSRF-Token": "wrong"})
    assert r.status_code == 403
    # token of a different session is rejected too
    other = csrf_token_for(ctx.member_session, ctx.settings)
    assert (await ctx.client.post("/app/logout", data={"csrf_token": other})).status_code == 403


async def test_logout_clears_cookie(ctx):
    _login(ctx)
    r = await ctx.client.post("/app/logout", data={"csrf_token": ctx.admin_csrf})
    assert r.status_code == 303
    assert r.headers["location"] == "/app/login"
    cookie = r.headers["set-cookie"].lower()
    assert "hc_session=" in cookie and ("max-age=0" in cookie or "expires=" in cookie)
    _login(ctx)
    r2 = await ctx.client.post("/app/logout", headers={"X-CSRF-Token": ctx.admin_csrf})
    assert r2.status_code == 303


async def test_cookie_api_post_requires_csrf(ctx):
    _login(ctx)
    assert (await ctx.client.post("/projects", json=NEW)).status_code == 403
    r = await ctx.client.post("/projects", json=NEW, headers={"X-CSRF-Token": "bad"})
    assert r.status_code == 403
    r = await ctx.client.post("/projects", json=NEW, headers={"X-CSRF-Token": ctx.admin_csrf})
    assert r.status_code == 201
    # safe methods are unaffected
    assert (await ctx.client.get("/projects")).status_code == 200


async def test_bearer_api_post_needs_no_csrf(ctx):
    r = await ctx.client.post(
        "/projects", json=NEW, headers={"Authorization": f"Bearer {ctx.admin_session}"}
    )
    assert r.status_code == 201


async def test_ingest_not_subject_to_csrf(ctx):
    _login(ctx)
    body = {"exception": {"type": "E", "value": "v"}, "stacktrace": []}
    r = await ctx.client.post(
        f"/ingest/generic/{ctx.pid}", json=body, headers={"Authorization": "Bearer seed-key"}
    )
    assert r.status_code in (200, 202)
    # missing key is a 401 from ingest itself, never a CSRF 403
    r = await ctx.client.post(f"/ingest/generic/{ctx.pid}", json=body)
    assert r.status_code == 401


def _depends_on(dependant, target) -> bool:
    return any(
        d.call is target or _depends_on(d, target) for d in dependant.dependencies
    )


def test_every_app_post_route_has_csrf_dependency(ctx):
    checked = 0
    for route in ctx.app.routes:
        if not isinstance(route, APIRoute) or not route.path.startswith("/app"):
            continue
        if set(route.methods) - {"GET", "HEAD", "OPTIONS"}:
            checked += 1
            assert _depends_on(route.dependant, verify_csrf), route.path
    assert checked >= 1


async def test_app_config_error_maps_to_503(ctx):
    from emend.github_app.config import AppConfigError

    async def boom():
        raise AppConfigError("secret-ish")

    ctx.app.add_api_route("/app/boom", boom)
    ctx.app.add_api_route("/api-boom", boom)
    r = await ctx.client.get("/app/boom")
    assert r.status_code == 503
    assert "text/html" in r.headers["content-type"]
    assert r.headers["content-security-policy"] == CSP
    assert "secret-ish" not in r.text
    r = await ctx.client.get("/api-boom")
    assert r.status_code == 503
    assert r.json() == {"detail": "github app config unavailable"}


async def test_hx_headers_is_valid_json(ctx):
    import html
    import json
    import re

    _login(ctx)
    r = await ctx.client.get("/app")
    m = re.search(r'<body hx-headers="([^"]*)"', r.text)
    assert m
    assert json.loads(html.unescape(m.group(1))) == {"X-CSRF-Token": ctx.admin_csrf}


async def test_cookie_with_junk_bearer_still_requires_csrf(ctx):
    _login(ctx)
    r = await ctx.client.post("/projects", json=NEW, headers={"Authorization": "Bearer junk"})
    assert r.status_code == 403
    r = await ctx.client.post(
        "/projects",
        json=NEW,
        headers={"Authorization": "Bearer junk", "X-CSRF-Token": ctx.admin_csrf},
    )
    assert r.status_code == 201


async def test_setup_prefix_not_overbroad(ctx):
    _login(ctx)
    r = await ctx.client.post("/setupx", json={})
    assert r.status_code == 403  # csrf middleware, not a 404 from the router


async def test_error_page_shows_nav_for_logged_in_user(ctx):
    _login(ctx, ctx.member_session)
    r = await ctx.client.post("/app/logout")
    assert r.status_code == 403
    assert "text/html" in r.headers["content-type"]
    assert r.headers["content-security-policy"] == CSP
    assert "Sign out" in r.text


async def test_ui_post_with_invalid_session_redirects_to_login(ctx):
    r = await ctx.client.post("/app/logout", data={"csrf_token": "x"})
    assert r.status_code == 303 and r.headers["location"] == "/app/login"
    _login(ctx, "garbage")
    r = await ctx.client.post("/app/logout", data={"csrf_token": "x"})
    assert r.status_code == 303 and r.headers["location"] == "/app/login"


async def test_malformed_cookie_header_cannot_hide_session_from_csrf(ctx):
    for prefix in ("a=b c", 'a="x'):
        r = await ctx.client.post(
            "/projects", json=NEW, headers={"Cookie": f"{prefix}; hc_session={ctx.admin_session}"}
        )
        assert r.status_code == 403, prefix


async def test_error_page_survives_db_failure_in_user_lookup(ctx):
    class Boom:
        def __call__(self):
            raise RuntimeError("db down")

    ctx.app.state.session_factory = Boom()
    _login(ctx, ctx.member_session)
    r = await ctx.client.post("/app/logout")
    assert r.status_code == 403
    assert "text/html" in r.headers["content-type"]


async def test_multiple_cookie_header_fields_cannot_hide_session_from_csrf(ctx):
    session = f"hc_session={ctx.admin_session}"
    r = await ctx.client.post(
        "/projects", json=NEW, headers=[("cookie", session), ("cookie", "x=y")]
    )
    assert r.status_code == 403
    # Auth only sees the first Cookie field, so the swapped order is simply unauthenticated.
    r = await ctx.client.post(
        "/projects", json=NEW, headers=[("cookie", "x=y"), ("cookie", session)]
    )
    assert r.status_code == 401


async def test_docs_page_shows_ingest_urls_to_any_user(ctx):
    for token in (ctx.admin_session, ctx.member_session):
        ctx.client.cookies.set(ctx.cookie, token)
        r = await ctx.client.get("/app/docs")
        assert r.status_code == 200
        assert f"/ingest/generic/{ctx.pid}" in r.text
        assert "report_exception" in r.text and "reportError" in r.text
        assert 'href="#cpp"' in r.text and "tree-sitter-cpp" in r.text
        assert "vcpkg install curl nlohmann-json" in r.text
        assert 'href="/app/docs"' in r.text


async def test_docs_path_mapping_example_is_accepted_by_the_settings_form(ctx):
    # The docs must show the syntax the project settings form really takes.
    from emend.web.routes import _parse_settings

    ctx.client.cookies.set(ctx.cookie, ctx.admin_session)
    page = (await ctx.client.get("/app/docs")).text
    assert "/app/ =&gt; /" in page
    patch, errors = _parse_settings({"base_branch": "main", "mode": "pr", "path_mappings": "/app/ => /"})
    assert errors == {} and patch is not None
