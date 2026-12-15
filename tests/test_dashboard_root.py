"""The dashboard finds its templates and static files at the repo root after moving into planet_express/web/ (4.8).

Flask looks for them beside the module that names the app. Before 4.8 that was scruffy.py at the root; now the app
is rooted at config.REPO_ROOT explicitly (docs/designs/v4.8-package-the-agents.md, criterion 5). The cache-buster's mtime
read depends on the same folder and is covered by test_scruffy_routes' versioned-assets test."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_scruffy_routes import ENV, FakeRpc

from planet_express.web import scruffy


def test_the_app_is_rooted_at_the_checkout():
    app = scruffy.create_app(ENV, rpc_call=FakeRpc())
    assert Path(app.root_path) == ROOT
    assert Path(app.root_path, app.template_folder) == ROOT / "templates"
    assert Path(app.static_folder) == ROOT / "static"


def test_the_login_page_renders_from_the_repos_templates():
    app = scruffy.create_app(ENV, rpc_call=FakeRpc())
    response = app.test_client().get("/login")
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert "<form" in html and 'name="passphrase"' in html
