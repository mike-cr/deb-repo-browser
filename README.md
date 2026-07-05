# deb-repo-browser

A small static generator for browsing a `reprepro` Debian repository in a web browser.

It reads package indexes from:

```text
dists/<suite>/<component>/binary-<arch>/Packages
dists/<suite>/<component>/binary-<arch>/Packages.gz
dists/<suite>/<component>/binary-<arch>/Packages.xz
```

and emits a static site with searchable package listings, suite/component/architecture filters, package detail pages, and JSON data for client-side filtering.

When AppStream metadata is present, the browser uses it as the preferred display layer. It will show AppStream application names, summaries, descriptions, homepages, component IDs, and screenshots when available, while still preserving the underlying Debian package details.

Screenshot URLs can be normal remote URLs, root-relative URLs, or local files relative to the repository root. Local screenshot files are copied into the generated site under `assets/screenshots/`.

## Usage

From this checkout:

```bash
python -m deb_repo_browser /path/to/repo /path/to/output
```

After installation:

```bash
deb-repo-browser /path/to/repo /path/to/output
```

Useful options:

```bash
deb-repo-browser /srv/reprepro/public /srv/www/repo-browser \
  --base-url "https://apt.example.com/" \
  --clean
```

By default, the site title is read from the first `Origin:` field in `conf/distributions`. Use `--title` to override it.

`--base-url` should point at the public APT repository root. When provided, package detail pages link directly to `.deb` files from each package's `Filename` field.

## Local Preview

Generate the site, then serve the output directory:

```bash
python -m http.server 8000 --directory /path/to/output
```

This repository includes a minimal fixture you can use immediately:

```bash
PYTHONPATH=src python -m deb_repo_browser examples/repo /tmp/deb-repo-browser-site --clean
python -m http.server 8000 --directory /tmp/deb-repo-browser-site
```

## Development

Run tests:

```bash
PYTHONPATH=src python -m unittest discover -s tests
```
