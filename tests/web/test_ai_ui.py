def _login(ctx, token=None):
    ctx.client.cookies.set(ctx.cookie, token or ctx.admin_session)


async def test_ai_page_is_admin_only_and_hides_the_key(ctx):
    _login(ctx)
    r = await ctx.client.get("/app/ai")
    assert r.status_code == 200
    assert 'name="model"' in r.text
    assert "anthropic:claude-sonnet-4-5" in r.text
    assert "Nothing is saved yet" in r.text

    _login(ctx, ctx.member_session)
    denied = await ctx.client.get("/app/ai")
    assert denied.status_code == 403


async def test_saving_ai_config_stores_the_key_without_showing_it(ctx):
    _login(ctx)
    secret = "sk-test-ui-key-value"
    r = await ctx.client.post(
        "/app/ai",
        data={"csrf_token": ctx.admin_csrf, "model": "openai:gpt-4o", "api_key": secret},
        follow_redirects=True,
    )
    assert r.status_code == 200
    assert "Settings saved." in r.text
    assert "openai:gpt-4o" in r.text
    assert secret not in r.text
    assert "A key is saved" in r.text

    kept = await ctx.client.post(
        "/app/ai",
        data={"csrf_token": ctx.admin_csrf, "model": "openai:gpt-4o-mini", "api_key": ""},
        follow_redirects=True,
    )
    assert kept.status_code == 200 and "openai:gpt-4o-mini" in kept.text and secret not in kept.text


async def test_first_save_requires_a_key_and_a_real_model(ctx):
    _login(ctx)
    r = await ctx.client.post(
        "/app/ai",
        data={"csrf_token": ctx.admin_csrf, "model": "not a model", "api_key": ""},
    )
    assert r.status_code == 200
    assert 'class="field-error"' in r.text
    assert "API key is required" in r.text
    assert "provider:model" in r.text
    assert "not a model" in r.text


async def test_models_table_add_activate_test_delete(ctx):
    _login(ctx)
    csrf = {"csrf_token": ctx.admin_csrf}
    await ctx.client.post("/app/ai", data={**csrf, "model": "openai:gpt-4o", "api_key": "sk-first-ui-key"})
    r = await ctx.client.post(
        "/app/ai/models",
        data={**csrf, "model": "anthropic:claude-sonnet-4-5", "api_key": "sk-second-ui-key"},
        follow_redirects=True,
    )
    assert r.status_code == 200 and "Model added." in r.text
    assert "openai:gpt-4o" in r.text and "anthropic:claude-sonnet-4-5" in r.text
    assert "Not tested" in r.text and "sk-second-ui-key" not in r.text
    assert r.text.count("badge-active") == 1

    import re
    ids = [int(i) for i in re.findall(r"/app/ai/models/(\d+)/activate", r.text)]
    assert len(ids) == 1
    act = await ctx.client.post(f"/app/ai/models/{ids[0]}/activate", data=csrf, follow_redirects=True)
    assert "Model activated" in act.text

    ctx.app.state.llm_test_factory = lambda c: type(
        "F", (), {"complete": staticmethod(lambda p: _ok())}
    )()
    tested = await ctx.client.post(f"/app/ai/models/{ids[0]}/test", data=csrf, follow_redirects=True)
    assert "badge-ok" in tested.text

    blocked = await ctx.client.post(f"/app/ai/models/{ids[0]}/delete", data=csrf)
    assert blocked.status_code == 409
    other = [int(i) for i in re.findall(r"/app/ai/models/(\d+)/delete", tested.text)]
    gone = await ctx.client.post(f"/app/ai/models/{other[0]}/delete", data=csrf, follow_redirects=True)
    assert "Model deleted." in gone.text and "openai:gpt-4o" not in gone.text


async def _ok():
    return "OK"
