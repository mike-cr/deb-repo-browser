from __future__ import annotations

import gzip
import hashlib
import html
import io
import json
import lzma
import re
import shutil
import subprocess
import tarfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import quote


PACKAGE_INDEX_RE = re.compile(
    r"^dists/(?P<suite>[^/]+)/(?P<component>[^/]+)/binary-(?P<arch>[^/]+)/Packages(?:\.(?P<compression>gz|xz))?$"
)

DISPLAY_FIELDS = [
    "Package",
    "Version",
    "Architecture",
    "Suite",
    "Component",
    "Maintainer",
    "Section",
    "Priority",
    "Installed-Size",
    "Filename",
    "Size",
    "SHA256",
    "Homepage",
]

DEPENDENCY_FIELDS = {"Depends", "Pre-Depends", "Recommends", "Suggests", "Conflicts", "Breaks", "Provides"}


@dataclass(frozen=True)
class SiteConfig:
    repo_root: Path
    output_dir: Path
    title: str | None = None
    base_url: str = ""
    clean: bool = False


@dataclass(frozen=True)
class PackageEntry:
    fields: dict[str, str]
    suite: str
    component: str
    architecture: str
    source_index: Path
    slug: str
    app_metadata: "AppMetadata | None" = None

    @property
    def name(self) -> str:
        return self.fields.get("Package", "")

    @property
    def version(self) -> str:
        return self.fields.get("Version", "")

    @property
    def description(self) -> str:
        return self.fields.get("Description", "")

    @property
    def short_description(self) -> str:
        return self.description.splitlines()[0] if self.description else ""

    @property
    def filename(self) -> str:
        return self.fields.get("Filename", "")

    @property
    def display_name(self) -> str:
        return self.app_metadata.name if self.app_metadata and self.app_metadata.name else self.name

    @property
    def display_summary(self) -> str:
        if self.app_metadata and self.app_metadata.summary:
            return self.app_metadata.summary
        return self.short_description

    @property
    def display_description(self) -> str:
        if self.app_metadata and self.app_metadata.description:
            return self.app_metadata.description
        return self.description

    @property
    def homepage(self) -> str:
        if self.app_metadata and self.app_metadata.homepage:
            return self.app_metadata.homepage
        return self.fields.get("Homepage", "")

    @property
    def screenshots(self) -> tuple["Screenshot", ...]:
        return self.app_metadata.screenshots if self.app_metadata else ()


@dataclass(frozen=True)
class Screenshot:
    url: str
    caption: str = ""
    width: str = ""
    height: str = ""


@dataclass(frozen=True)
class AppMetadata:
    component_id: str = ""
    name: str = ""
    summary: str = ""
    description: str = ""
    homepage: str = ""
    screenshots: tuple[Screenshot, ...] = ()


@dataclass(frozen=True)
class GenerateResult:
    output_dir: Path
    package_count: int
    suite_count: int


def generate_site(config: SiteConfig) -> GenerateResult:
    repo_root = config.repo_root.resolve()
    output_dir = config.output_dir.resolve()

    if not repo_root.exists():
        raise FileNotFoundError(f"Repository root does not exist: {repo_root}")
    if not repo_root.is_dir():
        raise NotADirectoryError(f"Repository root is not a directory: {repo_root}")
    if config.clean and repo_root.is_relative_to(output_dir):
        raise ValueError("--clean would remove the repository being read; choose a separate output directory")

    config = replace(config, title=resolve_site_title(repo_root, config.title))
    packages = read_repository(repo_root)
    if config.clean and output_dir.exists():
        clean_output_dir(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "packages").mkdir(exist_ok=True)
    packages = materialize_screenshot_assets(packages, repo_root, output_dir)

    write_text(output_dir / "styles.css", render_css())
    write_text(output_dir / "app.js", render_js())
    write_text(output_dir / "gallery.js", render_gallery_js())
    write_json(output_dir / "packages.json", [package_to_json(pkg, config.base_url) for pkg in packages])
    write_text(output_dir / "index.html", render_index(config, packages))

    for package in packages:
        write_text(output_dir / "packages" / f"{package.slug}.html", render_package_page(config, package))

    return GenerateResult(
        output_dir=output_dir,
        package_count=len(packages),
        suite_count=len({pkg.suite for pkg in packages}),
    )


def clean_output_dir(output_dir: Path) -> None:
    for child in output_dir.iterdir():
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()


def resolve_site_title(repo_root: Path, explicit_title: str | None) -> str:
    if explicit_title and explicit_title.strip():
        return explicit_title.strip()
    return read_distribution_origin(repo_root) or "Debian Repository"


def read_distribution_origin(repo_root: Path) -> str:
    distributions = repo_root / "conf" / "distributions"
    if not distributions.exists() or not distributions.is_file():
        return ""

    try:
        stanzas = parse_packages_index(distributions.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return ""

    for stanza in stanzas:
        origin = stanza.get("Origin", "").strip()
        if origin:
            return origin

    return ""


def materialize_screenshot_assets(
    packages: list[PackageEntry],
    repo_root: Path,
    output_dir: Path,
) -> list[PackageEntry]:
    copied: dict[Path, str] = {}
    materialized: list[PackageEntry] = []

    for package in packages:
        if package.app_metadata is None or not package.app_metadata.screenshots:
            materialized.append(package)
            continue

        screenshots = tuple(
            replace(screenshot, url=materialize_screenshot_url(screenshot.url, repo_root, output_dir, copied))
            for screenshot in package.app_metadata.screenshots
        )
        app_metadata = replace(package.app_metadata, screenshots=screenshots)
        materialized.append(replace(package, app_metadata=app_metadata))

    return materialized


def materialize_screenshot_url(url: str, repo_root: Path, output_dir: Path, copied: dict[Path, str]) -> str:
    if not url or is_external_url(url):
        return url

    source = Path(url)
    if not source.is_absolute():
        source = repo_root / source
    source = source.resolve()

    if not source.exists() or not source.is_file():
        return url

    if source in copied:
        return copied[source]

    digest = hashlib.sha1(str(source).encode("utf-8")).hexdigest()[:10]
    target_name = f"{source.stem}-{digest}{source.suffix}"
    target = output_dir / "assets" / "screenshots" / target_name
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)
    public_url = f"assets/screenshots/{target_name}"
    copied[source] = public_url
    return public_url


def is_external_url(url: str) -> bool:
    return bool(re.match(r"^[a-z][a-z0-9+.-]*:", url, flags=re.IGNORECASE)) or url.startswith("//")


def read_repository(repo_root: Path) -> list[PackageEntry]:
    entries: list[PackageEntry] = []
    seen_slugs: set[str] = set()
    app_metadata_by_package = read_app_metadata(repo_root)
    deb_metadata_cache: dict[Path, AppMetadata | None] = {}

    for index_path, match in discover_package_indexes(repo_root):
        suite = match.group("suite")
        component = match.group("component")
        architecture = match.group("arch")
        for stanza in parse_packages_index(read_index_text(index_path)):
            stanza.setdefault("Suite", suite)
            stanza.setdefault("Component", component)
            stanza.setdefault("Architecture", architecture)
            app_metadata = app_metadata_by_package.get(stanza.get("Package", ""))
            deb_metadata = read_deb_app_metadata_for_stanza(repo_root, stanza, deb_metadata_cache)
            if deb_metadata is not None:
                app_metadata = merge_app_metadata(app_metadata, deb_metadata)
            slug = unique_slug(stanza, suite, component, architecture, seen_slugs)
            entries.append(
                PackageEntry(
                    fields=stanza,
                    suite=suite,
                    component=component,
                    architecture=architecture,
                    source_index=index_path,
                    slug=slug,
                    app_metadata=app_metadata,
                )
            )

    return sorted(entries, key=lambda pkg: (pkg.name.lower(), pkg.suite, pkg.component, pkg.architecture, pkg.version))


def discover_package_indexes(repo_root: Path) -> list[tuple[Path, re.Match[str]]]:
    indexes: dict[tuple[str, str, str], tuple[int, Path, re.Match[str]]] = {}
    preference = {"Packages": 0, "Packages.gz": 1, "Packages.xz": 2}

    for index_path in sorted((repo_root / "dists").glob("*/*/binary-*/Packages*")):
        relative = index_path.relative_to(repo_root).as_posix()
        match = PACKAGE_INDEX_RE.match(relative)
        if not match or index_path.name not in preference:
            continue

        key = (match.group("suite"), match.group("component"), match.group("arch"))
        rank = preference[index_path.name]
        existing = indexes.get(key)
        if existing is None or rank < existing[0]:
            indexes[key] = (rank, index_path, match)

    return [(path, match) for _, path, match in sorted(indexes.values(), key=lambda item: item[1].as_posix())]


def read_app_metadata(repo_root: Path) -> dict[str, AppMetadata]:
    metadata_by_package: dict[str, AppMetadata] = {}

    for path in discover_appstream_xml_files(repo_root):
        for package_name, app_metadata in parse_appstream_xml(read_index_text(path)).items():
            metadata_by_package[package_name] = merge_app_metadata(metadata_by_package.get(package_name), app_metadata)

    for path in discover_dep11_files(repo_root):
        for package_name, app_metadata in parse_dep11_components(read_index_text(path)).items():
            metadata_by_package[package_name] = merge_app_metadata(metadata_by_package.get(package_name), app_metadata)

    return metadata_by_package


def read_deb_app_metadata_for_stanza(
    repo_root: Path,
    stanza: dict[str, str],
    cache: dict[Path, AppMetadata | None],
) -> AppMetadata | None:
    filename = stanza.get("Filename", "")
    if not filename:
        return None

    deb_path = (repo_root / filename).resolve()
    if deb_path in cache:
        return cache[deb_path]

    metadata = read_deb_app_metadata(deb_path)
    cache[deb_path] = metadata
    return metadata


def read_deb_app_metadata(deb_path: Path) -> AppMetadata | None:
    if not deb_path.exists() or not deb_path.is_file():
        return None

    metadata: AppMetadata | None = None
    for member_name, member_data in iter_deb_data_members(deb_path):
        normalized = member_name.removeprefix("./")
        if not (
            normalized.startswith("usr/share/metainfo/")
            or normalized.startswith("usr/share/appdata/")
        ):
            continue
        if not normalized.endswith(".xml"):
            continue

        text = member_data.decode("utf-8", errors="replace")
        for app_metadata in parse_appstream_xml_components(text):
            if app_metadata_has_content(app_metadata):
                metadata = merge_app_metadata(metadata, app_metadata)

    return metadata


def iter_deb_data_members(deb_path: Path) -> list[tuple[str, bytes]]:
    data_member = read_deb_data_tar_member(deb_path)
    if data_member is None:
        return []

    name, data = data_member
    if name.endswith(".tar.zst"):
        return iter_deb_data_members_with_dpkg(deb_path)

    try:
        return read_tar_members(data)
    except (tarfile.TarError, OSError, lzma.LZMAError):
        return iter_deb_data_members_with_dpkg(deb_path)


def read_deb_data_tar_member(deb_path: Path) -> tuple[str, bytes] | None:
    try:
        data = deb_path.read_bytes()
    except OSError:
        return None

    if not data.startswith(b"!<arch>\n"):
        return None

    offset = 8
    while offset + 60 <= len(data):
        header = data[offset : offset + 60]
        offset += 60
        name = header[:16].decode("utf-8", errors="replace").strip().rstrip("/")
        size_text = header[48:58].decode("ascii", errors="replace").strip()
        try:
            size = int(size_text)
        except ValueError:
            return None

        member_data = data[offset : offset + size]
        offset += size + (size % 2)
        if name.startswith("data.tar"):
            return name, member_data

    return None


def read_tar_members(data: bytes) -> list[tuple[str, bytes]]:
    members: list[tuple[str, bytes]] = []
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as archive:
        for member in archive.getmembers():
            if not member.isfile():
                continue
            fileobj = archive.extractfile(member)
            if fileobj is None:
                continue
            members.append((member.name, fileobj.read()))
    return members


def iter_deb_data_members_with_dpkg(deb_path: Path) -> list[tuple[str, bytes]]:
    try:
        process = subprocess.run(
            ["dpkg-deb", "--fsys-tarfile", str(deb_path)],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.CalledProcessError):
        return []

    try:
        return read_tar_members(process.stdout)
    except (tarfile.TarError, OSError):
        return []


def merge_app_metadata(existing: AppMetadata | None, new: AppMetadata) -> AppMetadata:
    if existing is None:
        return new
    return AppMetadata(
        component_id=existing.component_id or new.component_id,
        name=existing.name or new.name,
        summary=existing.summary or new.summary,
        description=existing.description or new.description,
        homepage=existing.homepage or new.homepage,
        screenshots=existing.screenshots + new.screenshots,
    )


def discover_appstream_xml_files(repo_root: Path) -> list[Path]:
    candidates: list[Path] = []
    suffixes = (".xml", ".xml.gz", ".xml.xz")
    name_markers = ("metainfo", "appdata", "components")

    for path in sorted(repo_root.rglob("*")):
        if not path.is_file():
            continue
        path_text = path.as_posix().lower()
        if not path_text.endswith(suffixes):
            continue
        if any(marker in path_text for marker in name_markers):
            candidates.append(path)

    return candidates


def discover_dep11_files(repo_root: Path) -> list[Path]:
    candidates: list[Path] = []
    suffixes = (".yml", ".yml.gz", ".yml.xz", ".yaml", ".yaml.gz", ".yaml.xz")

    for path in sorted((repo_root / "dists").glob("*/*/dep11/Components-*")):
        if path.is_file() and path.as_posix().lower().endswith(suffixes):
            candidates.append(path)

    return candidates


def read_index_text(path: Path) -> str:
    if path.suffix == ".gz":
        with gzip.open(path, "rt", encoding="utf-8", errors="replace") as file:
            return file.read()
    if path.suffix == ".xz":
        with lzma.open(path, "rt", encoding="utf-8", errors="replace") as file:
            return file.read()
    return path.read_text(encoding="utf-8", errors="replace")


def parse_appstream_xml(text: str) -> dict[str, AppMetadata]:
    metadata: dict[str, AppMetadata] = {}

    for component in parse_appstream_xml_elements(text):
        package_names = component_package_names(component)
        app_metadata = component_app_metadata(component)
        if not package_names or not app_metadata_has_content(app_metadata):
            continue
        for package_name in package_names:
            metadata[package_name] = merge_app_metadata(metadata.get(package_name), app_metadata)

    return metadata


def parse_appstream_xml_components(text: str) -> list[AppMetadata]:
    return [
        component_app_metadata(component)
        for component in parse_appstream_xml_elements(text)
    ]


def parse_appstream_xml_elements(text: str) -> list[ET.Element]:
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return []

    return [root] if local_name(root.tag) == "component" else root.findall(".//{*}component")



def component_app_metadata(component: ET.Element) -> AppMetadata:
    return AppMetadata(
        component_id=component.findtext("{*}id", default="").strip(),
        name=component.findtext("{*}name", default="").strip(),
        summary=component.findtext("{*}summary", default="").strip(),
        description=component_description(component),
        homepage=component_url(component, "homepage"),
        screenshots=tuple(component_screenshots(component)),
    )


def app_metadata_has_content(metadata: AppMetadata) -> bool:
    return any(
        [
            metadata.component_id,
            metadata.name,
            metadata.summary,
            metadata.description,
            metadata.homepage,
            metadata.screenshots,
        ]
    )


def component_package_names(component: ET.Element) -> set[str]:
    names: set[str] = set()

    for pkgname in component.findall("{*}pkgname"):
        if pkgname.text and pkgname.text.strip():
            names.add(pkgname.text.strip())

    if names:
        return names

    component_id = component.findtext("{*}id", default="").strip()
    if component_id:
        names.add(Path(component_id).stem.removesuffix(".desktop"))

    return names


def component_description(component: ET.Element) -> str:
    description = component.find("{*}description")
    if description is None:
        return ""

    paragraphs = []
    for paragraph in description.findall("{*}p"):
        text = " ".join("".join(paragraph.itertext()).split())
        if text:
            paragraphs.append(text)

    if paragraphs:
        return "\n.\n".join(paragraphs)

    return " ".join("".join(description.itertext()).split())


def component_url(component: ET.Element, url_type: str) -> str:
    for url in component.findall("{*}url"):
        if url.attrib.get("type") == url_type and url.text and url.text.strip():
            return url.text.strip()
    return ""


def component_screenshots(component: ET.Element) -> list[Screenshot]:
    screenshots: list[Screenshot] = []

    for screenshot in component.findall(".//{*}screenshot"):
        caption = screenshot.findtext("{*}caption", default="").strip()
        images = [
            image
            for image in screenshot.findall("{*}image")
            if image.text and image.text.strip()
        ]
        if not images:
            continue

        preferred = next((image for image in images if image.attrib.get("type") == "source"), images[0])
        screenshots.append(
            Screenshot(
                url=preferred.text.strip(),
                caption=caption,
                width=preferred.attrib.get("width", ""),
                height=preferred.attrib.get("height", ""),
            )
        )

    return screenshots


def parse_dep11_components(text: str) -> dict[str, AppMetadata]:
    metadata: dict[str, AppMetadata] = {}

    for document in split_dep11_documents(text):
        package_name = dep11_scalar(document, "Package")
        if not package_name:
            continue
        app_metadata = AppMetadata(
            component_id=dep11_scalar(document, "ID"),
            name=dep11_text_field(document, "Name"),
            summary=dep11_text_field(document, "Summary"),
            description=dep11_text_field(document, "Description"),
            homepage=dep11_url(document, "homepage"),
            screenshots=tuple(dep11_screenshots(document)),
        )
        if app_metadata_has_content(app_metadata):
            metadata[package_name] = merge_app_metadata(metadata.get(package_name), app_metadata)

    return metadata


def split_dep11_documents(text: str) -> list[list[str]]:
    documents: list[list[str]] = []
    current: list[str] = []

    for line in text.splitlines():
        if line.strip() == "---":
            if current:
                documents.append(current)
                current = []
            continue
        current.append(line.rstrip())

    if current:
        documents.append(current)

    return documents


def dep11_scalar(lines: list[str], key: str) -> str:
    prefix = f"{key}:"
    for line in lines:
        if line.startswith(prefix):
            return line.removeprefix(prefix).strip().strip("'\"")
    return ""


def dep11_text_field(lines: list[str], key: str) -> str:
    inline = dep11_scalar(lines, key)
    if inline:
        return inline

    prefix = f"{key}:"
    in_field = False
    collected: list[str] = []
    for line in lines:
        if line.startswith(prefix):
            in_field = True
            continue
        if not in_field:
            continue
        if line and not line.startswith(" "):
            break
        stripped = line.strip()
        if stripped.startswith("C:"):
            value = stripped.removeprefix("C:").strip().strip("'\"")
            if value:
                collected.append(value)
        elif collected and stripped:
            collected.append(stripped.strip("'\""))

    return "\n".join(collected)


def dep11_url(lines: list[str], url_type: str) -> str:
    prefix = f"{url_type}:"
    in_urls = False
    for line in lines:
        if line.startswith("Url:") or line.startswith("URLs:"):
            in_urls = True
            continue
        if not in_urls:
            continue
        if line and not line.startswith(" "):
            break
        stripped = line.strip()
        if stripped.startswith(prefix):
            return stripped.removeprefix(prefix).strip().strip("'\"")
    return ""


def dep11_screenshots(lines: list[str]) -> list[Screenshot]:
    screenshots: list[Screenshot] = []
    in_screenshots = False
    current: dict[str, str] = {}

    for line in lines:
        if line.startswith("Screenshots:"):
            in_screenshots = True
            continue
        if not in_screenshots:
            continue
        if line and not line.startswith(" "):
            break

        stripped = line.strip()
        if line.startswith("  - "):
            if current.get("url"):
                screenshots.append(screenshot_from_dep11(current))
            current = {}
            stripped = stripped[2:].strip()

        if ":" not in stripped:
            continue
        key, value = stripped.split(":", 1)
        value = value.strip().strip("'\"")
        if key == "caption" and value:
            current["caption"] = value
        elif key in {"url", "width", "height"} and value:
            current[key] = value

    if current.get("url"):
        screenshots.append(screenshot_from_dep11(current))

    return screenshots


def screenshot_from_dep11(values: dict[str, str]) -> Screenshot:
    return Screenshot(
        url=values.get("url", ""),
        caption=values.get("caption", ""),
        width=values.get("width", ""),
        height=values.get("height", ""),
    )


def local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def parse_packages_index(text: str) -> list[dict[str, str]]:
    packages: list[dict[str, str]] = []
    current: dict[str, str] = {}
    current_key: str | None = None

    for raw_line in text.splitlines():
        if not raw_line:
            if current:
                packages.append(current)
                current = {}
                current_key = None
            continue

        if raw_line[0].isspace():
            if current_key is None:
                continue
            continuation = raw_line[1:] or "."
            current[current_key] = f"{current[current_key]}\n{continuation}"
            continue

        key, separator, value = raw_line.partition(":")
        if not separator:
            current_key = None
            continue
        current[key] = value.lstrip()
        current_key = key

    if current:
        packages.append(current)

    return packages


def unique_slug(
    stanza: dict[str, str],
    suite: str,
    component: str,
    architecture: str,
    seen_slugs: set[str],
) -> str:
    base = slugify(
        "-".join(
            [
                stanza.get("Package", "package"),
                stanza.get("Version", "unknown"),
                suite,
                component,
                architecture,
            ]
        )
    )
    slug = base
    if slug not in seen_slugs:
        seen_slugs.add(slug)
        return slug

    digest = hashlib.sha1(json.dumps(stanza, sort_keys=True).encode("utf-8")).hexdigest()[:8]
    slug = f"{base}-{digest}"
    seen_slugs.add(slug)
    return slug


def slugify(value: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9._+-]+", "-", value.strip()).strip("-").lower()
    return slug or "package"


def package_to_json(package: PackageEntry, base_url: str) -> dict[str, str]:
    return {
        "displayName": package.display_name,
        "name": package.name,
        "version": package.version,
        "suite": package.suite,
        "component": package.component,
        "architecture": package.architecture,
        "section": package.fields.get("Section", ""),
        "priority": package.fields.get("Priority", ""),
        "maintainer": package.fields.get("Maintainer", ""),
        "description": package.display_summary,
        "detailUrl": f"packages/{package.slug}.html",
        "downloadUrl": package_download_url(package, base_url),
        "screenshots": [screenshot_to_json(screenshot) for screenshot in package.screenshots],
    }


def screenshot_to_json(screenshot: Screenshot) -> dict[str, str]:
    return {
        "url": screenshot.url,
        "caption": screenshot.caption,
        "width": screenshot.width,
        "height": screenshot.height,
    }


def screenshot_public_url(screenshot: Screenshot, relative_prefix: str = "") -> str:
    if is_external_url(screenshot.url) or screenshot.url.startswith("/"):
        return screenshot.url
    return f"{relative_prefix}{screenshot.url}"


def package_download_url(package: PackageEntry, base_url: str, relative_prefix: str = "") -> str:
    if not package.filename:
        return ""
    if not base_url:
        return f"{relative_prefix}{package.filename}"
    return f"{base_url.rstrip('/')}/{quote(package.filename)}"


def write_text(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")


def write_json(path: Path, data: object) -> None:
    path.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")


def render_index(config: SiteConfig, packages: list[PackageEntry]) -> str:
    suites = sorted({pkg.suite for pkg in packages})
    components = sorted({pkg.component for pkg in packages})
    architectures = sorted({pkg.architecture for pkg in packages})
    sections = sorted({pkg.fields.get("Section", "") for pkg in packages if pkg.fields.get("Section")})
    latest = packages[:24]

    return page_shell(
        title=config.title,
        body=f"""
<header class="hero">
  <div>
    <p class="eyebrow">APT package browser</p>
    <h1>{escape(config.title)}</h1>
    <p class="lede">{len(packages)} package entries across {len(suites)} suite{plural(len(suites))}, {len(components)} component{plural(len(components))}, and {len(architectures)} architecture{plural(len(architectures))}.</p>
  </div>
  <dl class="stats">
    <div><dt>Packages</dt><dd>{len(packages)}</dd></div>
    <div><dt>Suites</dt><dd>{len(suites)}</dd></div>
    <div><dt>Architectures</dt><dd>{len(architectures)}</dd></div>
  </dl>
</header>

<main>
  <section class="toolbar" aria-label="Package filters">
    <label class="search">
      <span>Search packages</span>
      <input id="search" type="search" placeholder="name, maintainer, description" autocomplete="off">
    </label>
    {render_select("suite", "Suite", suites)}
    {render_select("component", "Component", components)}
    {render_select("architecture", "Architecture", architectures)}
    {render_select("section", "Section", sections)}
  </section>

  <section class="results-head">
    <h2>Packages</h2>
    <p id="result-count">{len(packages)} shown</p>
  </section>

  <section id="package-list" class="package-list">
    {''.join(render_package_card(pkg) for pkg in latest)}
  </section>
</main>

<template id="package-card-template">
  <article class="package-card no-media">
    <img class="package-thumb" alt="" loading="lazy" hidden>
    <div>
      <a class="package-name"></a>
      <p class="package-id" hidden></p>
      <p class="package-description"></p>
    </div>
    <dl class="package-meta">
      <div><dt>Version</dt><dd class="package-version"></dd></div>
      <div><dt>Suite</dt><dd class="package-suite"></dd></div>
      <div><dt>Arch</dt><dd class="package-architecture"></dd></div>
    </dl>
  </article>
</template>
<script src="app.js"></script>
""",
    )


def render_select(name: str, label: str, values: list[str]) -> str:
    options = "\n".join(f'<option value="{escape(value)}">{escape(value)}</option>' for value in values)
    return f"""
<label>
  <span>{escape(label)}</span>
  <select id="{escape(name)}">
    <option value="">All</option>
    {options}
  </select>
</label>
"""


def render_package_card(package: PackageEntry) -> str:
    screenshot = package.screenshots[0] if package.screenshots else None
    media = (
        f'<img class="package-thumb" src="{escape(screenshot_public_url(screenshot))}" alt="{escape(screenshot.caption or package.name)}" loading="lazy">'
        if screenshot
        else ""
    )
    card_class = "package-card" if screenshot else "package-card no-media"
    return f"""
<article class="{card_class}">
  {media}
  <div>
    <a class="package-name" href="packages/{escape(package.slug)}.html">{escape(package.display_name)}</a>
    {f'<p class="package-id">{escape(package.name)}</p>' if package.display_name != package.name else ''}
    <p class="package-description">{escape(package.display_summary)}</p>
  </div>
  <dl class="package-meta">
    <div><dt>Version</dt><dd>{escape(package.version)}</dd></div>
    <div><dt>Suite</dt><dd>{escape(package.suite)}</dd></div>
    <div><dt>Arch</dt><dd>{escape(package.architecture)}</dd></div>
  </dl>
</article>
"""


def render_package_page(config: SiteConfig, package: PackageEntry) -> str:
    download_url = package_download_url(package, config.base_url, relative_prefix="../")
    download_link = (
        f'<a class="button" href="{escape(download_url)}">Download package</a>' if download_url else ""
    )
    homepage = package.homepage
    homepage_link = f'<a class="button secondary" href="{escape(homepage)}">Homepage</a>' if homepage else ""

    field_rows = "\n".join(
        f"<tr><th>{escape(field)}</th><td>{render_field_value(field, package.fields[field])}</td></tr>"
        for field in DISPLAY_FIELDS
        if package.fields.get(field)
    )

    extra_rows = "\n".join(
        f"<tr><th>{escape(field)}</th><td>{render_field_value(field, value)}</td></tr>"
        for field, value in sorted(package.fields.items())
        if field not in DISPLAY_FIELDS and field != "Description"
    )
    description = render_description(package.display_description)
    screenshots = render_screenshots(package.screenshots, package.name, relative_prefix="../")
    appstream_details = render_appstream_details(package.app_metadata)
    screenshot_modal = render_screenshot_modal() if package.screenshots else ""
    screenshot_script = '<script src="../gallery.js"></script>' if package.screenshots else ""

    return page_shell(
        title=f"{package.display_name} - {config.title}",
        asset_prefix="../",
        body=f"""
<header class="detail-header">
  <a class="back-link" href="../index.html">Back to packages</a>
  <div>
    <p class="eyebrow">{escape(package.suite)} / {escape(package.component)} / {escape(package.architecture)}</p>
    <h1>{escape(package.display_name)}</h1>
    {f'<p class="package-id detail-id">{escape(package.name)}</p>' if package.display_name != package.name else ''}
    <p class="lede">{escape(package.display_summary)}</p>
  </div>
  <div class="actions">{download_link}{homepage_link}</div>
</header>

<main class="detail-main">
  <section>
    <h2>Description</h2>
    <div class="description">{description}</div>
    {screenshots}
    {appstream_details}
  </section>
  <section>
    <h2>Package Details</h2>
    <table class="details">
      <tbody>
        {field_rows}
        {extra_rows}
      </tbody>
    </table>
  </section>
</main>
{screenshot_modal}
{screenshot_script}
""",
    )


def render_screenshots(screenshots: tuple[Screenshot, ...], package_name: str, relative_prefix: str = "") -> str:
    if not screenshots:
        return ""

    figures = "\n".join(
        f"""
<figure class="screenshot-item">
  <button class="screenshot-trigger" type="button" data-full-src="{escape(screenshot_public_url(screenshot, relative_prefix=relative_prefix))}" data-caption="{escape(screenshot.caption or package_name)}" data-width="{escape(screenshot.width)}" data-height="{escape(screenshot.height)}">
    <img src="{escape(screenshot_public_url(screenshot, relative_prefix=relative_prefix))}" alt="{escape(screenshot.caption or package_name)}" loading="lazy">
  </button>
  {f'<figcaption>{escape(screenshot.caption)}</figcaption>' if screenshot.caption else ''}
</figure>
"""
        for screenshot in screenshots
    )

    return f"""
<section class="screenshots">
  <h2>Screenshots</h2>
  <div class="screenshot-grid">{figures}</div>
</section>
"""


def render_screenshot_modal() -> str:
    return """
<div class="gallery-modal" id="gallery-modal" aria-hidden="true">
  <div class="gallery-backdrop" data-gallery-close></div>
  <div class="gallery-dialog" role="dialog" aria-modal="true" aria-label="Screenshot preview">
    <button class="gallery-close" type="button" data-gallery-close aria-label="Close screenshot preview">x</button>
    <div class="gallery-stage">
      <figure>
        <div class="gallery-frame">
          <img id="gallery-image" alt="">
          <button class="gallery-nav gallery-prev" type="button" data-gallery-prev aria-label="Previous screenshot">‹</button>
          <button class="gallery-nav gallery-next" type="button" data-gallery-next aria-label="Next screenshot">›</button>
        </div>
        <figcaption id="gallery-caption"></figcaption>
      </figure>
    </div>
  </div>
</div>
"""


def render_appstream_details(metadata: AppMetadata | None) -> str:
    if metadata is None or not metadata.component_id:
        return ""
    return f"""
<section class="appstream-details">
  <h2>AppStream</h2>
  <table class="details compact">
    <tbody>
      <tr><th>Component ID</th><td>{escape(metadata.component_id)}</td></tr>
    </tbody>
  </table>
</section>
"""


def render_field_value(field: str, value: str) -> str:
    if field == "Filename":
        return f"<code>{escape(value)}</code>"
    if field == "Installed-Size":
        return escape(format_size_value(value, unit="kb"))
    if field == "Size":
        return escape(format_size_value(value, unit="bytes"))
    if field in DEPENDENCY_FIELDS:
        return render_dependency_list(value)
    if "\n" in value:
        return "<br>".join(escape(line) for line in value.splitlines())
    return escape(value)


def render_dependency_list(value: str) -> str:
    dependencies = split_dependency_list(value)
    if not dependencies:
        return ""
    items = "\n".join(f'<span class="dependency-token">{escape(dependency)}</span>' for dependency in dependencies)
    return f'<span class="dependency-list">{items}</span>'


def split_dependency_list(value: str) -> list[str]:
    dependencies: list[str] = []
    current: list[str] = []
    depth = 0

    for char in value:
        if char == "(":
            depth += 1
        elif char == ")" and depth > 0:
            depth -= 1

        if char == "," and depth == 0:
            dependency = "".join(current).strip()
            if dependency:
                dependencies.append(dependency)
            current = []
            continue

        current.append(char)

    dependency = "".join(current).strip()
    if dependency:
        dependencies.append(dependency)

    return dependencies


def format_size_value(value: str, unit: str) -> str:
    try:
        amount = int(value.strip())
    except ValueError:
        return value

    bytes_value = amount * 1024 if unit == "kb" else amount
    return human_size(bytes_value)


def human_size(bytes_value: int) -> str:
    units = ["B", "KB", "MB", "GB", "TB"]
    value = float(bytes_value)
    unit_index = 0
    while value >= 1024 and unit_index < len(units) - 1:
        value /= 1024
        unit_index += 1

    if unit_index == 0:
        return f"{bytes_value} B"
    if value >= 100 or value.is_integer():
        return f"{value:.0f} {units[unit_index]}"
    return f"{value:.1f} {units[unit_index]}"


def render_description(description: str) -> str:
    if not description:
        return "<p>No description provided.</p>"
    paragraphs = []
    current: list[str] = []
    for line in description.splitlines():
        if line == ".":
            if current:
                paragraphs.append(" ".join(current))
                current = []
            continue
        current.append(line)
    if current:
        paragraphs.append(" ".join(current))
    return "\n".join(f"<p>{escape(paragraph)}</p>" for paragraph in paragraphs)


def page_shell(title: str, body: str, asset_prefix: str = "") -> str:
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{escape(title)}</title>
  <link rel="stylesheet" href="{escape(asset_prefix)}styles.css">
</head>
<body>
{body}
</body>
</html>
"""


def render_css() -> str:
    return """
:root {
  color-scheme: light;
  --bg: #f7f7f4;
  --panel: #ffffff;
  --ink: #202124;
  --muted: #626a73;
  --line: #d9ddd8;
  --accent: #0f766e;
  --accent-dark: #115e59;
  --code-bg: #edf2ef;
  font-family: Inter, ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
}

* { box-sizing: border-box; }

body {
  margin: 0;
  min-height: 100vh;
  background: var(--bg);
  color: var(--ink);
}

body.modal-open {
  overflow: hidden;
}

a { color: var(--accent-dark); }

.hero,
.detail-header,
main {
  width: min(1180px, calc(100% - 32px));
  margin: 0 auto;
}

.hero,
.detail-header {
  display: flex;
  justify-content: space-between;
  gap: 32px;
  padding: 44px 0 28px;
  align-items: flex-end;
}

.detail-header {
  align-items: flex-start;
  flex-direction: column;
}

.eyebrow {
  color: var(--accent-dark);
  font-size: 0.78rem;
  font-weight: 700;
  letter-spacing: 0;
  margin: 0 0 8px;
  text-transform: uppercase;
}

h1,
h2,
p {
  margin-top: 0;
}

h1 {
  font-size: clamp(2.2rem, 5vw, 4.4rem);
  line-height: 0.95;
  margin-bottom: 16px;
}

h2 {
  font-size: 1.1rem;
  margin-bottom: 12px;
}

.lede {
  color: var(--muted);
  font-size: 1.05rem;
  line-height: 1.6;
  margin-bottom: 0;
  max-width: 760px;
}

.stats {
  display: grid;
  grid-template-columns: repeat(3, minmax(92px, 1fr));
  gap: 8px;
  margin: 0;
  min-width: 330px;
}

.stats div,
.package-card,
.toolbar,
.details,
.description,
.screenshots {
  background: var(--panel);
  border: 1px solid var(--line);
  border-radius: 8px;
}

.stats div {
  padding: 16px;
}

dt {
  color: var(--muted);
  font-size: 0.75rem;
  font-weight: 700;
  text-transform: uppercase;
}

dd {
  margin: 0;
}

.stats dd {
  font-size: 1.7rem;
  font-weight: 750;
}

.toolbar {
  display: grid;
  grid-template-columns: minmax(220px, 1.8fr) repeat(4, minmax(130px, 1fr));
  gap: 12px;
  padding: 14px;
  position: sticky;
  top: 0;
  z-index: 2;
}

label span {
  display: block;
  color: var(--muted);
  font-size: 0.74rem;
  font-weight: 700;
  margin-bottom: 6px;
  text-transform: uppercase;
}

input,
select {
  width: 100%;
  height: 42px;
  border: 1px solid var(--line);
  border-radius: 6px;
  color: var(--ink);
  background: #fff;
  padding: 0 12px;
  font: inherit;
}

.results-head {
  display: flex;
  justify-content: space-between;
  align-items: baseline;
  margin: 28px 0 12px;
}

.results-head p {
  color: var(--muted);
  margin-bottom: 0;
}

.package-list {
  display: grid;
  gap: 10px;
  padding-bottom: 48px;
}

.package-card {
  display: grid;
  grid-template-columns: auto minmax(0, 1fr) minmax(260px, 0.4fr);
  gap: 20px;
  align-items: center;
  padding: 18px;
}

.package-card.no-media {
  grid-template-columns: minmax(0, 1fr) minmax(260px, 0.4fr);
}

.package-thumb {
  width: 76px;
  aspect-ratio: 9 / 16;
  border: 1px solid var(--line);
  border-radius: 6px;
  object-fit: cover;
}

.package-name {
  display: inline-block;
  font-size: 1.15rem;
  font-weight: 750;
  margin-bottom: 7px;
  text-decoration: none;
}

.package-name:hover {
  text-decoration: underline;
}

.package-id {
  color: var(--muted);
  font-size: 0.84rem;
  font-weight: 650;
  margin: -2px 0 8px;
}

.detail-id {
  margin-bottom: 12px;
}

.package-description {
  color: var(--muted);
  line-height: 1.45;
  margin-bottom: 0;
}

.package-meta {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 10px;
  margin: 0;
}

.package-meta dd {
  overflow-wrap: anywhere;
}

.back-link {
  font-weight: 700;
  text-decoration: none;
}

.actions {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
}

.button {
  align-items: center;
  background: var(--accent);
  border-radius: 6px;
  color: #fff;
  display: inline-flex;
  font-weight: 750;
  min-height: 42px;
  padding: 0 14px;
  text-decoration: none;
}

.button.secondary {
  background: #ffffff;
  border: 1px solid var(--line);
  color: var(--accent-dark);
}

.detail-main {
  display: grid;
  grid-template-columns: minmax(0, 0.9fr) minmax(360px, 1.1fr);
  gap: 24px;
  padding-bottom: 56px;
}

.description {
  padding: 20px;
  line-height: 1.6;
}

.description p:last-child {
  margin-bottom: 0;
}

.screenshots,
.appstream-details {
  margin-top: 16px;
}

.screenshots {
  padding: 20px;
}

.screenshot-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(118px, 1fr));
  gap: 12px;
}

.screenshot-grid figure {
  margin: 0;
}

.screenshot-trigger {
  display: block;
  width: 100%;
  padding: 0;
  background: #202124;
  border: 1px solid var(--line);
  border-radius: 6px;
  cursor: zoom-in;
  overflow: hidden;
}

.screenshot-trigger:focus-visible {
  outline: 3px solid color-mix(in srgb, var(--accent) 50%, transparent);
  outline-offset: 2px;
}

.screenshot-grid img {
  display: block;
  width: 100%;
  height: clamp(160px, 24vw, 230px);
  object-fit: cover;
}

.screenshot-grid figcaption {
  color: var(--muted);
  font-size: 0.9rem;
  line-height: 1.45;
  margin-top: 8px;
}

.gallery-modal {
  display: none;
  position: fixed;
  inset: 0;
  z-index: 20;
}

.gallery-modal.is-open {
  display: block;
}

.gallery-backdrop {
  position: absolute;
  inset: 0;
  background: rgb(0 0 0 / 0.78);
}

.gallery-dialog {
  position: absolute;
  inset: 24px;
  display: grid;
  grid-template-rows: auto minmax(0, 1fr);
  justify-items: center;
}

.gallery-close,
.gallery-nav {
  border: 0;
  background: rgb(18 18 20 / 0.78);
  color: #fff;
  cursor: pointer;
  font: inherit;
  font-weight: 750;
  line-height: 1;
  transition: background 120ms ease, border-color 120ms ease;
}

.gallery-close:hover,
.gallery-nav:hover {
  background: rgb(40 40 44 / 0.92);
}

.gallery-close {
  justify-self: end;
  min-width: 40px;
  min-height: 40px;
  border-radius: 999px;
  font-size: 1.35rem;
}

.gallery-stage {
  position: relative;
  display: grid;
  align-items: center;
  justify-items: center;
  min-width: 0;
  width: min(100%, 980px);
  height: 100%;
}

.gallery-stage figure {
  align-self: stretch;
  display: grid;
  grid-template-rows: minmax(0, 1fr) auto;
  gap: 10px;
  justify-items: center;
  margin: 0;
  min-width: 0;
  width: 100%;
}

.gallery-frame {
  align-self: center;
  justify-self: center;
  position: relative;
  display: inline-grid;
  max-width: calc(100% - 116px);
  max-height: calc(100vh - 130px);
}

.gallery-dialog img {
  max-width: 100%;
  max-height: calc(100vh - 130px);
  border-radius: 8px;
  object-fit: contain;
}

.gallery-nav {
  position: absolute;
  top: 50%;
  z-index: 1;
  width: 44px;
  height: 64px;
  border-radius: 999px;
  font-size: 2.35rem;
  transform: translateY(-50%);
}

.gallery-prev {
  left: -58px;
}

.gallery-next {
  right: -58px;
}

.gallery-dialog figcaption {
  color: #fff;
  font-weight: 650;
  text-align: center;
}

.details {
  width: 100%;
  border-collapse: separate;
  border-spacing: 0;
  overflow: hidden;
}

.details.compact {
  margin-top: 0;
}

.details th,
.details td {
  border-bottom: 1px solid var(--line);
  padding: 12px 14px;
  text-align: left;
  vertical-align: top;
}

.details tr:last-child th,
.details tr:last-child td {
  border-bottom: 0;
}

.details th {
  color: var(--muted);
  font-size: 0.78rem;
  text-transform: uppercase;
  width: 170px;
}

.dependency-list {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.dependency-token {
  display: inline-flex;
  align-items: center;
  min-height: 28px;
  max-width: 100%;
  overflow-wrap: anywhere;
  background: var(--code-bg);
  border-radius: 999px;
  color: var(--ink);
  font-size: 0.92rem;
  line-height: 1.25;
  padding: 4px 9px;
}

code {
  background: var(--code-bg);
  border-radius: 4px;
  padding: 2px 4px;
}

.empty {
  background: var(--panel);
  border: 1px solid var(--line);
  border-radius: 8px;
  color: var(--muted);
  padding: 28px;
  text-align: center;
}

@media (max-width: 860px) {
  .hero {
    align-items: stretch;
    flex-direction: column;
  }

  .stats,
  .toolbar,
  .package-card,
  .detail-main {
    grid-template-columns: 1fr;
  }

  .package-thumb {
    width: 100%;
  }

  .package-meta {
    grid-template-columns: repeat(3, minmax(0, 1fr));
  }
}

@media (max-width: 520px) {
  .hero,
  .detail-header,
  main {
    width: min(100% - 20px, 1180px);
  }

  .hero,
  .detail-header {
    padding-top: 28px;
  }

  h1 {
    font-size: 2.2rem;
  }

  .package-meta {
    grid-template-columns: 1fr;
  }

  .details th,
  .details td {
    display: block;
    width: 100%;
  }

  .details th {
    border-bottom: 0;
    padding-bottom: 4px;
  }

  .details td {
    padding-top: 0;
  }

  .gallery-dialog {
    inset: 10px;
    grid-template-rows: auto minmax(0, 1fr);
  }

  .gallery-close {
    min-width: 38px;
    min-height: 38px;
  }

  .gallery-prev,
  .gallery-next {
    width: 40px;
    height: 56px;
    font-size: 2rem;
  }

  .gallery-frame {
    max-width: calc(100% - 96px);
  }

  .gallery-prev {
    left: -48px;
  }

  .gallery-next {
    right: -48px;
  }
}
"""


def render_js() -> str:
    return """
const state = {
  packages: [],
  search: "",
  suite: "",
  component: "",
  architecture: "",
  section: "",
};

const list = document.querySelector("#package-list");
const count = document.querySelector("#result-count");
const template = document.querySelector("#package-card-template");
const controls = ["search", "suite", "component", "architecture", "section"];

fetch("packages.json")
  .then((response) => response.json())
  .then((packages) => {
    state.packages = packages;
    render();
  });

for (const id of controls) {
  const control = document.querySelector(`#${id}`);
  control.addEventListener("input", () => {
    state[id] = control.value.toLowerCase();
    render();
  });
}

function render() {
  const filtered = state.packages.filter((pkg) => {
    const haystack = [
      pkg.name,
      pkg.version,
      pkg.suite,
      pkg.component,
      pkg.architecture,
      pkg.section,
      pkg.maintainer,
      pkg.description,
    ].join(" ").toLowerCase();

    return (
      (!state.search || haystack.includes(state.search)) &&
      (!state.suite || pkg.suite.toLowerCase() === state.suite) &&
      (!state.component || pkg.component.toLowerCase() === state.component) &&
      (!state.architecture || pkg.architecture.toLowerCase() === state.architecture) &&
      (!state.section || pkg.section.toLowerCase() === state.section)
    );
  });

  count.textContent = `${filtered.length} shown`;
  list.replaceChildren();

  if (filtered.length === 0) {
    const empty = document.createElement("p");
    empty.className = "empty";
    empty.textContent = "No packages match the current filters.";
    list.append(empty);
    return;
  }

  for (const pkg of filtered) {
    const node = template.content.cloneNode(true);
    const link = node.querySelector(".package-name");
    const thumb = node.querySelector(".package-thumb");
    const packageId = node.querySelector(".package-id");
    const screenshot = pkg.screenshots && pkg.screenshots[0];

    if (screenshot) {
      node.querySelector(".package-card").classList.remove("no-media");
      thumb.src = screenshot.url;
      thumb.alt = screenshot.caption || pkg.displayName || pkg.name;
      thumb.hidden = false;
    }

    link.href = pkg.detailUrl;
    link.textContent = pkg.displayName || pkg.name;
    if (pkg.displayName && pkg.displayName !== pkg.name) {
      packageId.textContent = pkg.name;
      packageId.hidden = false;
    }
    node.querySelector(".package-description").textContent = pkg.description || "No description provided.";
    node.querySelector(".package-version").textContent = pkg.version;
    node.querySelector(".package-suite").textContent = pkg.suite;
    node.querySelector(".package-architecture").textContent = pkg.architecture;
    list.append(node);
  }
}
"""


def render_gallery_js() -> str:
    return """
const triggers = Array.from(document.querySelectorAll(".screenshot-trigger"));
const modal = document.querySelector("#gallery-modal");
const image = document.querySelector("#gallery-image");
const frame = document.querySelector(".gallery-frame");
const caption = document.querySelector("#gallery-caption");
const closeButtons = document.querySelectorAll("[data-gallery-close]");
const previousButton = document.querySelector("[data-gallery-prev]");
const nextButton = document.querySelector("[data-gallery-next]");
let activeIndex = 0;

if (modal && image && frame && caption && previousButton && nextButton && triggers.length > 0) {
  triggers.forEach((trigger, index) => {
    trigger.addEventListener("click", () => openGallery(index));
  });

  closeButtons.forEach((button) => {
    button.addEventListener("click", closeGallery);
  });

  previousButton.addEventListener("click", () => showGalleryImage(activeIndex - 1));
  nextButton.addEventListener("click", () => showGalleryImage(activeIndex + 1));
  image.addEventListener("load", () => {
    if (!galleryHasDimensions()) {
      syncGalleryFrameFromImage();
    }
  });
  window.addEventListener("resize", syncGalleryFrame);

  document.addEventListener("keydown", (event) => {
    if (!modal.classList.contains("is-open")) {
      return;
    }
    if (event.key === "Escape") {
      closeGallery();
    } else if (event.key === "ArrowLeft") {
      showGalleryImage(activeIndex - 1);
    } else if (event.key === "ArrowRight") {
      showGalleryImage(activeIndex + 1);
    }
  });
}

function openGallery(index) {
  modal.classList.add("is-open");
  modal.setAttribute("aria-hidden", "false");
  document.body.classList.add("modal-open");
  syncGalleryFrame();
  showGalleryImage(index);
}

function closeGallery() {
  modal.classList.remove("is-open");
  modal.setAttribute("aria-hidden", "true");
  document.body.classList.remove("modal-open");
  triggers[activeIndex].focus();
}

function showGalleryImage(index) {
  activeIndex = (index + triggers.length) % triggers.length;
  const trigger = triggers[activeIndex];
  image.src = trigger.dataset.fullSrc;
  image.alt = trigger.dataset.caption || "Screenshot";
  caption.textContent = trigger.dataset.caption || "";
}

function syncGalleryFrame() {
  const width = stableGalleryFrameWidth();
  if (width > 0) {
    frame.style.width = `${Math.round(width)}px`;
  }
}

function stableGalleryFrameWidth() {
  const stage = document.querySelector(".gallery-stage");
  const stageWidth = stage ? stage.getBoundingClientRect().width : window.innerWidth;
  const availableWidth = Math.max(220, stageWidth - 116);
  const maxImageHeight = Math.max(240, window.innerHeight - 130);
  const widths = triggers
    .map((trigger) => {
      const width = Number(trigger.dataset.width);
      const height = Number(trigger.dataset.height);
      if (!width || !height) {
        return 0;
      }
      return Math.min(width, maxImageHeight * (width / height));
    })
    .filter((width) => width > 0);

  if (widths.length === 0) {
    return 0;
  }
  return Math.min(Math.max(...widths), availableWidth);
}

function galleryHasDimensions() {
  return triggers.some((trigger) => Number(trigger.dataset.width) > 0 && Number(trigger.dataset.height) > 0);
}

function syncGalleryFrameFromImage() {
  const width = image.getBoundingClientRect().width;
  if (width > 0) {
    frame.style.width = `${Math.round(width)}px`;
  }
}
"""


def escape(value: object) -> str:
    return html.escape(str(value), quote=True)


def plural(count: int) -> str:
    return "" if count == 1 else "s"
