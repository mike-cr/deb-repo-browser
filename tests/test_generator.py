from __future__ import annotations

import io
import tarfile
import tempfile
import unittest
from pathlib import Path

from deb_repo_browser.generator import SiteConfig, generate_site, parse_packages_index, split_dependency_list


SAMPLE_PACKAGES = """Package: hello
Version: 2.10-3
Architecture: amd64
Maintainer: Example Maintainer <maintainer@example.com>
Installed-Size: 280
Depends: libc6 (>= 2.34), python3:any (>= 3.11), default-a | alternative-b
Filename: pool/main/h/hello/hello_2.10-3_amd64.deb
Size: 56000
SHA256: abc123
Section: devel
Priority: optional
Description: example package
 A longer description line.
 .
 Another paragraph.

Package: repo-tool
Version: 1.2.3
Architecture: all
Maintainer: Tools Team <tools@example.com>
Filename: pool/main/r/repo-tool/repo-tool_1.2.3_all.deb
Section: admin
Description: repository helper
"""

SAMPLE_APPSTREAM = """<?xml version="1.0" encoding="UTF-8"?>
<components version="0.14">
  <component type="desktop-application">
    <id>org.gnu.Hello.desktop</id>
    <pkgname>hello</pkgname>
    <name>Hello App</name>
    <summary>Friendly graphical greeting</summary>
    <description>
      <p>This AppStream description should be preferred over the package description.</p>
      <p>It can include multiple paragraphs.</p>
    </description>
    <url type="homepage">https://apps.example.test/hello</url>
    <screenshots>
      <screenshot type="default">
        <caption>Main window</caption>
        <image type="source" width="1280" height="720">https://screenshots.example.test/hello.png</image>
      </screenshot>
    </screenshots>
  </component>
</components>
"""

SAMPLE_DEP11 = """---
Type: desktop-application
ID: org.example.RepoTool.desktop
Package: repo-tool
Name:
  C: Repo Tool
Summary:
  C: Manage repository metadata
Url:
  homepage: https://apps.example.test/repo-tool
Screenshots:
  - default: true
    caption: Main view
    source-image:
      url: https://screenshots.example.test/repo-tool.png
      width: 1024
      height: 768
"""


def build_deb_with_metainfo(path: Path, metainfo: str) -> None:
    control_tar = build_tar_gz({"./control": b"Package: hello\nVersion: 2.10-3\nArchitecture: amd64\n"})
    data_tar = build_tar_gz(
        {
            "./usr/share/metainfo/org.gnu.Hello.metainfo.xml": metainfo.encode("utf-8"),
        }
    )
    path.parent.mkdir(parents=True)
    path.write_bytes(
        b"!<arch>\n"
        + ar_member("debian-binary", b"2.0\n")
        + ar_member("control.tar.gz", control_tar)
        + ar_member("data.tar.gz", data_tar)
    )


def build_tar_gz(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def ar_member(name: str, data: bytes) -> bytes:
    encoded_name = f"{name}/".encode("ascii")
    header = (
        encoded_name.ljust(16, b" ")
        + b"0".ljust(12, b" ")
        + b"0".ljust(6, b" ")
        + b"0".ljust(6, b" ")
        + b"100644".ljust(8, b" ")
        + str(len(data)).encode("ascii").ljust(10, b" ")
        + b"`\n"
    )
    return header + data + (b"\n" if len(data) % 2 else b"")


class PackagesParserTest(unittest.TestCase):
    def test_parse_packages_index_handles_continuations(self) -> None:
        packages = parse_packages_index(SAMPLE_PACKAGES)

        self.assertEqual(len(packages), 2)
        self.assertEqual(packages[0]["Package"], "hello")
        self.assertEqual(
            packages[0]["Description"],
            "example package\nA longer description line.\n.\nAnother paragraph.",
        )

    def test_split_dependency_list_ignores_commas_inside_constraints(self) -> None:
        self.assertEqual(
            split_dependency_list("libc6 (>= 2.34), python3:any (>= 3.11), default-a | alternative-b"),
            ["libc6 (>= 2.34)", "python3:any (>= 3.11)", "default-a | alternative-b"],
        )


class GenerateSiteTest(unittest.TestCase):
    def test_generate_site_from_gzip_packages_index(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            index = root / "repo" / "dists" / "bookworm" / "main" / "binary-amd64" / "Packages.gz"
            index.parent.mkdir(parents=True)
            import gzip

            with gzip.open(index, "wt", encoding="utf-8") as file:
                file.write(SAMPLE_PACKAGES)

            output = root / "site"
            result = generate_site(
                SiteConfig(
                    repo_root=root / "repo",
                    output_dir=output,
                    title="Example Repo",
                    base_url="https://apt.example.test",
                )
            )

            self.assertEqual(result.package_count, 2)
            index_html = (output / "index.html").read_text(encoding="utf-8")
            data_json = (output / "packages.json").read_text(encoding="utf-8")

            self.assertIn("Example Repo", index_html)
            self.assertIn("hello", index_html)
            self.assertIn("https://apt.example.test/pool/main/h/hello/hello_2.10-3_amd64.deb", data_json)
            detail_html = (output / "packages" / "hello-2.10-3-bookworm-main-amd64.html").read_text(
                encoding="utf-8"
            )
            self.assertIn('href="../styles.css"', detail_html)
            self.assertIn("<td>280 KB</td>", detail_html)
            self.assertIn("<td>54.7 KB</td>", detail_html)
            self.assertIn('class="dependency-list"', detail_html)
            self.assertIn('<span class="dependency-token">libc6 (&gt;= 2.34)</span>', detail_html)
            self.assertIn('<span class="dependency-token">default-a | alternative-b</span>', detail_html)

    def test_generate_site_uses_origin_from_reprepro_distributions_as_default_title(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "repo"
            index = repo / "dists" / "bookworm" / "main" / "binary-amd64" / "Packages"
            distributions = repo / "conf" / "distributions"
            index.parent.mkdir(parents=True)
            distributions.parent.mkdir(parents=True)
            index.write_text(SAMPLE_PACKAGES, encoding="utf-8")
            distributions.write_text(
                "Origin: Example Origin\nCodename: bookworm\nComponents: main\nArchitectures: amd64\n",
                encoding="utf-8",
            )

            output = root / "site"
            generate_site(SiteConfig(repo_root=repo, output_dir=output))

            index_html = (output / "index.html").read_text(encoding="utf-8")
            self.assertIn("<title>Example Origin</title>", index_html)
            self.assertIn("<h1>Example Origin</h1>", index_html)

    def test_generate_site_explicit_title_overrides_distribution_origin(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "repo"
            index = repo / "dists" / "bookworm" / "main" / "binary-amd64" / "Packages"
            distributions = repo / "conf" / "distributions"
            index.parent.mkdir(parents=True)
            distributions.parent.mkdir(parents=True)
            index.write_text(SAMPLE_PACKAGES, encoding="utf-8")
            distributions.write_text("Origin: Example Origin\nCodename: bookworm\n", encoding="utf-8")

            output = root / "site"
            generate_site(SiteConfig(repo_root=repo, output_dir=output, title="Manual Title"))

            index_html = (output / "index.html").read_text(encoding="utf-8")
            self.assertIn("<title>Manual Title</title>", index_html)
            self.assertIn("<h1>Manual Title</h1>", index_html)

    def test_generate_site_prefers_appstream_metadata_when_available(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "repo"
            index = repo / "dists" / "bookworm" / "main" / "binary-amd64" / "Packages"
            metadata = repo / "dists" / "bookworm" / "main" / "appstream" / "components.xml"
            dep11 = repo / "dists" / "bookworm" / "main" / "dep11" / "Components-amd64.yml"
            index.parent.mkdir(parents=True)
            metadata.parent.mkdir(parents=True)
            dep11.parent.mkdir(parents=True)
            index.write_text(SAMPLE_PACKAGES, encoding="utf-8")
            metadata.write_text(SAMPLE_APPSTREAM, encoding="utf-8")
            dep11.write_text(SAMPLE_DEP11, encoding="utf-8")

            output = root / "site"
            generate_site(SiteConfig(repo_root=repo, output_dir=output))

            index_html = (output / "index.html").read_text(encoding="utf-8")
            data_json = (output / "packages.json").read_text(encoding="utf-8")
            hello_html = (output / "packages" / "hello-2.10-3-bookworm-main-amd64.html").read_text(
                encoding="utf-8"
            )
            repo_tool_html = (output / "packages" / "repo-tool-1.2.3-bookworm-main-amd64.html").read_text(
                encoding="utf-8"
            )

            self.assertIn("Hello App", index_html)
            self.assertIn("Friendly graphical greeting", data_json)
            self.assertIn("https://screenshots.example.test/hello.png", data_json)
            self.assertIn("This AppStream description should be preferred", hello_html)
            self.assertIn("https://apps.example.test/hello", hello_html)
            self.assertIn("org.gnu.Hello.desktop", hello_html)
            self.assertIn("screenshot-trigger", hello_html)
            self.assertIn('data-width="1280"', hello_html)
            self.assertIn('data-height="720"', hello_html)
            self.assertIn("gallery-modal", hello_html)
            self.assertIn("../gallery.js", hello_html)
            self.assertIn("Repo Tool", repo_tool_html)
            self.assertIn("https://screenshots.example.test/repo-tool.png", data_json)

    def test_generate_site_copies_local_screenshot_assets(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "repo"
            index = repo / "dists" / "bookworm" / "main" / "binary-amd64" / "Packages"
            metadata = repo / "dists" / "bookworm" / "main" / "appstream" / "components.xml"
            screenshot = repo / "appstream" / "screenshots" / "hello.png"
            index.parent.mkdir(parents=True)
            metadata.parent.mkdir(parents=True)
            screenshot.parent.mkdir(parents=True)
            index.write_text(SAMPLE_PACKAGES, encoding="utf-8")
            screenshot.write_bytes(b"fake image content")
            metadata.write_text(
                SAMPLE_APPSTREAM.replace(
                    "https://screenshots.example.test/hello.png",
                    "appstream/screenshots/hello.png",
                ),
                encoding="utf-8",
            )

            output = root / "site"
            generate_site(SiteConfig(repo_root=repo, output_dir=output))

            copied = list((output / "assets" / "screenshots").glob("hello-*.png"))
            self.assertEqual(len(copied), 1)
            data_json = (output / "packages.json").read_text(encoding="utf-8")
            detail_html = (output / "packages" / "hello-2.10-3-bookworm-main-amd64.html").read_text(
                encoding="utf-8"
            )
            self.assertIn("assets/screenshots/hello-", data_json)
            self.assertIn("../assets/screenshots/hello-", detail_html)

    def test_generate_site_reads_appstream_metadata_from_deb(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "repo"
            index = repo / "dists" / "bookworm" / "main" / "binary-amd64" / "Packages"
            deb = repo / "pool" / "main" / "h" / "hello" / "hello_2.10-3_amd64.deb"
            index.parent.mkdir(parents=True)
            index.write_text(SAMPLE_PACKAGES, encoding="utf-8")
            build_deb_with_metainfo(deb, SAMPLE_APPSTREAM)

            output = root / "site"
            generate_site(SiteConfig(repo_root=repo, output_dir=output))

            index_html = (output / "index.html").read_text(encoding="utf-8")
            data_json = (output / "packages.json").read_text(encoding="utf-8")
            detail_html = (output / "packages" / "hello-2.10-3-bookworm-main-amd64.html").read_text(
                encoding="utf-8"
            )

            self.assertIn("Hello App", index_html)
            self.assertIn("Friendly graphical greeting", data_json)
            self.assertIn("This AppStream description should be preferred", detail_html)
            self.assertIn("screenshot-trigger", detail_html)

    def test_generate_site_prefers_uncompressed_index_over_duplicate_compressed_copy(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            index_dir = root / "repo" / "dists" / "bookworm" / "main" / "binary-amd64"
            index_dir.mkdir(parents=True)
            (index_dir / "Packages").write_text(SAMPLE_PACKAGES, encoding="utf-8")

            import gzip

            with gzip.open(index_dir / "Packages.gz", "wt", encoding="utf-8") as file:
                file.write(SAMPLE_PACKAGES)

            output = root / "site"
            result = generate_site(SiteConfig(repo_root=root / "repo", output_dir=output))

            self.assertEqual(result.package_count, 2)

    def test_clean_refuses_to_remove_input_repository(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "repo"
            (repo / "dists").mkdir(parents=True)

            with self.assertRaises(ValueError):
                generate_site(SiteConfig(repo_root=repo, output_dir=repo, clean=True))

    def test_clean_removes_output_contents_without_removing_output_directory(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "repo"
            index = repo / "dists" / "bookworm" / "main" / "binary-amd64" / "Packages"
            index.parent.mkdir(parents=True)
            index.write_text(SAMPLE_PACKAGES, encoding="utf-8")

            output = root / "site"
            stale_dir = output / "old"
            stale_dir.mkdir(parents=True)
            (stale_dir / "stale.txt").write_text("stale", encoding="utf-8")
            (output / "stale.html").write_text("stale", encoding="utf-8")

            generate_site(SiteConfig(repo_root=repo, output_dir=output, clean=True))

            self.assertTrue(output.exists())
            self.assertFalse(stale_dir.exists())
            self.assertFalse((output / "stale.html").exists())
            self.assertTrue((output / "index.html").exists())


if __name__ == "__main__":
    unittest.main()
