"""Minimal Jinja2 rendering helper (autoescape is always on)."""

from pathlib import Path

from fastapi import Request
from fastapi.responses import HTMLResponse
from jinja2 import Environment, FileSystemLoader

TEMPLATE_DIR = Path(__file__).parent / "templates"

env = Environment(loader=FileSystemLoader(TEMPLATE_DIR), autoescape=True)


def render(request: Request, name: str, status_code: int = 200, **ctx: object) -> HTMLResponse:
    html = env.get_template(name).render(request=request, **ctx)
    return HTMLResponse(html, status_code=status_code)
