"""Serve Markdown files from the pages directory without the URL prefix."""

from pathlib import Path
from urllib.parse import urljoin

from mkdocs.plugins import event_priority


@event_priority(-100)
def on_files(files, *, config):
    # Set destinations before MkDocs builds navigation and resolves Markdown links.
    for file in files:
        if file.is_documentation_page() and file.dest_uri.startswith("pages/"):
            file.dest_uri = file.dest_uri.removeprefix("pages/")
            file.url = file.url.removeprefix("pages/")
            file.abs_dest_path = str(Path(file.dest_dir) / file.dest_uri)


def on_template_context(context, *, template_name, config):
    if template_name != "404.html" or not config.site_url:
        return

    # A 404 can be served at any path. Use the preview's canonical URL so its links also
    # resolve when a checker reads the generated HTML from disk.
    context["base_url"] = config.site_url
    for key in ("extra_css", "extra_javascript"):
        context[key] = [urljoin(config.site_url, url) for url in context[key]]
