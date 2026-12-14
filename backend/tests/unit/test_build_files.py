"""Pinned build-time files: the rules of an entry and the safety of the
fetch-and-unpack code the image build runs (``backend/environments/build_files.py``).

Archives are crafted here, byte for byte, so each refusal is pinned by the attack it
stops: absolute and ``..`` names, zip-slip, links leaving the target, devices and FIFOs,
set-id bits, bombs (members, unpacked bytes), a download over its cap (enforced while it
streams), a hash mismatch, and the URL / path rules of an entry.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import stat
import tarfile
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError

import pytest

from backend.environments import build_files as bf

SHA = "a" * 64
LIMITS = bf.Limits(
    file_max_bytes=1 << 20,
    total_max_bytes=4 << 20,
    unpacked_max_bytes=1 << 20,
    max_members=50,
    read_timeout=5,
    max_redirects=3,
)


_entry_counter = iter(range(1, 10_000))


def entry(**over):
    """A good entry; each call has its own address and hash (the same download twice is refused)."""
    n = next(_entry_counter)
    return {
        "url": f"https://example.com/a{n}.bin",
        "sha256": f"{n:064x}",
        "path": "/opt/a.bin",
        **over,
    }


def refusal(files, **kw):
    with pytest.raises(bf.FileError) as caught:
        bf.check_files(files, max_files=32, **kw)
    return caught.value


# --- the entry rules ---------------------------------------------------------------------


def test_a_good_list_passes():
    bf.check_files(
        [
            entry(),
            entry(
                url="https://github.com/x/y/releases/download/v1/y.tar.xz?a=b",
                path="/opt/y",
                unpack=True,
            ),
            entry(path="/usr/local/share/fonts/x.ttf"),
            entry(url="https://93.184.216.34:8443/f", path="/opt/collhivex"),
        ],
        max_files=32,
    )


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com/a",
        "ftp://example.com/a",
        "file:///etc/passwd",
        "//example.com/a",
        "example.com/a",
        "https://user:pw@example.com/a",
        "https://user@example.com/a",
        "https://example.com@evil.example/a",
        "https://127.0.0.1/a",
        "https://10.0.0.5/a",
        "https://192.168.1.1/a",
        "https://172.16.0.9/a",
        "https://169.254.169.254/latest/meta-data",
        "https://0.0.0.0/a",
        "https://[::1]/a",
        "https://[fd00::1]/a",
        "https://[::ffff:127.0.0.1]/a",
        "https://2130706433/a",
        "https://0x7f.0.0.1/a",
        "https://0177.0.0.1/a",
        "https://localhost/a",
        "https://app.localhost/a",
        "https://example.com/a b",
        "https://example.com/a\nb",
        "https://example.com/a\\b",
        "https://example.com/a#frag",
        "https://exämple.com/a",
        "https:///a",
        "https://example.com:99999/a",
        "https://example.com:x/a",
        "https://" + "a" * 2050 + ".com/x",
        "",
    ],
)
def test_url_refusals(url):
    err = refusal([entry(url=url)])
    assert err.code == "file_url_invalid"
    assert err.index == 0
    assert err.subfield == "url"


def test_url_must_be_a_string():
    assert refusal([entry(url=None)]).code == "file_url_invalid"
    assert refusal([{"sha256": SHA, "path": "/opt/a"}]).code == "file_url_invalid"


@pytest.mark.parametrize(
    "sha", ["", "A" * 64, "a" * 63, "a" * 65, "g" * 64, " " + "a" * 63, None, 5]
)
def test_sha256_refusals(sha):
    err = refusal([entry(sha256=sha)])
    assert err.code == "file_sha256_invalid"
    assert err.subfield == "sha256"


def test_sha256_is_required():
    err = refusal([{"url": "https://example.com/a", "path": "/opt/a"}])
    assert err.code == "file_sha256_invalid"


@pytest.mark.parametrize(
    "path",
    [
        "opt/a",
        "/opt",
        "/opt/",
        "/opt/a/",
        "/opt//a",
        "/opt/./a",
        "/opt/../etc/x",
        "/opt/a/../../etc/x",
        "/opt/a\x00b",
        "/etc/passwd",
        "/usr/local/bin/x",
        "/usr/local/share",
        "/usr/share/x",
        "/opt/collhive",
        "/opt/collhive/",
        "/opt/collhive/python/x",
        "/opt/collhive/../collhive/x",
        "/opt/a b",
        "/opt/a;b",
        "/opt/a$b",
        "/opt/a\nb",
        "/opt/" + "a" * 1100,
        "",
        None,
        "/opt/\u00e9",
    ],
)
def test_path_refusals(path):
    err = refusal([entry(path=path)])
    assert err.code == "file_path_invalid"
    assert err.subfield == "path"


def test_a_path_that_only_starts_like_the_reserved_one_is_fine():
    bf.check_files([entry(path="/opt/collhivex"), entry(path="/opt/collhive-x")], max_files=32)


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/a.zip",
        "https://example.com/a.tar",
        "https://example.com/a.tar.gz",
        "https://example.com/a.tgz",
        "https://example.com/a.tar.xz",
        "https://example.com/a.txz",
        "https://example.com/a.tar.bz2",
        "https://example.com/A.TAR.GZ?x=1",
    ],
)
def test_unpack_suffixes(url):
    bf.check_files([entry(url=url, unpack=True)], max_files=32)


@pytest.mark.parametrize(
    "url", ["https://example.com/a.bin", "https://example.com/a.7z", "https://example.com/a.gz"]
)
def test_unpack_needs_an_archive_suffix(url):
    err = refusal([entry(url=url, unpack=True)])
    assert err.code == "file_url_invalid"


def test_unpack_must_be_a_boolean():
    err = refusal([entry(unpack="yes")])
    assert (err.code, err.subfield) == ("file_unpack_invalid", "unpack")


def test_unknown_keys_are_refused():
    assert refusal([entry(mode="0777")]).code == "file_path_invalid"


def test_two_files_may_not_share_a_path():
    err = refusal([entry(), entry(url="https://example.com/b.bin")])
    assert err.code == "file_path_duplicate"
    assert err.index == 1
    assert err.subfield == "path"


def test_a_later_file_may_sit_inside_an_earlier_archive_but_not_the_other_way():
    archive = entry(url="https://example.com/a.tar.gz", path="/opt/blender", unpack=True)
    inside = entry(
        path="/opt/blender/5.2/extensions/system/x", url="https://e.com/x.zip", unpack=True
    )
    bf.check_files([archive, inside], max_files=32)  # an extension into the release's folder
    err = refusal([inside, archive])
    assert err.code == "file_path_duplicate"
    assert err.index == 1 and "earlier" in str(err)


def test_nothing_sits_inside_a_plain_file():
    plain = entry(path="/opt/blender")
    err = refusal([plain, entry(path="/opt/blender/x", url="https://e.com/x.zip", unpack=True)])
    assert err.code == "file_path_duplicate"
    assert "inside another file" in str(err)


def test_a_url_with_a_colon_in_its_path_passes_and_its_kind_comes_from_the_path_suffix():
    url = (
        "https://extensions.blender.org/download/sha256:"
        "ff1ca3b3fff73094379da8b1fa2c1acbc9d88d26b7dfc73bb9de5941a6b50108/"
        "add-on-looptools-v4.7.7.zip"
    )
    bf.check_files([entry(url=url, unpack=True, path="/opt/x")], max_files=32)
    assert bf.archive_kind(url) == "zip"
    assert bf.archive_kind(url + "?x=1.tar") == "zip"


@pytest.mark.parametrize("value", [-1, 4, 1.5, "1", True, None])
def test_strip_components_is_a_whole_number_from_0_to_3(value):
    err = refusal([entry(unpack=True, url="https://e.com/a.zip", strip_components=value)])
    assert err.code == "file_strip_invalid" and err.subfield == "strip_components"


def test_strip_components_needs_unpack():
    err = refusal([entry(strip_components=1)])
    assert err.subfield == "strip_components" and "unpack" in str(err)
    for n in (0, 1, 2, 3):
        bf.check_files(
            [entry(unpack=True, url="https://e.com/a.zip", strip_components=n)], max_files=32
        )


def test_too_many_files():
    files = [entry(path=f"/opt/f{i}") for i in range(33)]
    err = refusal(files)
    assert err.code == "too_many_files"


def test_the_list_must_be_a_list_of_objects():
    assert refusal(["x"]).code == "file_url_invalid"


# --- the hash payload ----------------------------------------------------------------------


def test_the_payload_keeps_the_order_the_files_are_applied_in_and_is_normalised():
    a = entry(path="/opt/b")
    b = entry(path="/opt/a", unpack=False)
    payload = bf.files_payload([a, b])
    assert [p["path"] for p in payload] == ["/opt/b", "/opt/a"]
    assert payload[1] == {**b, "strip_components": 0}
    assert bf.files_payload([a, b]) != bf.files_payload([b, a])


# --- crafted archives ---------------------------------------------------------------------------


def make_tar(path: Path, members, mode="w") -> Path:
    with tarfile.open(path, mode) as tf:
        for m in members:
            info = tarfile.TarInfo(m["name"])
            kind = m.get("type", "file")
            info.mode = m.get("mode", 0o644)
            data = m.get("data", b"")
            if kind == "file":
                info.type = tarfile.REGTYPE
                info.size = len(data)
            elif kind == "dir":
                info.type = tarfile.DIRTYPE
                info.mode = m.get("mode", 0o755)
            elif kind == "sym":
                info.type = tarfile.SYMTYPE
                info.linkname = m["link"]
            elif kind == "hard":
                info.type = tarfile.LNKTYPE
                info.linkname = m["link"]
            elif kind == "chr":
                info.type = tarfile.CHRTYPE
                info.devmajor, info.devminor = 1, 3
            elif kind == "blk":
                info.type = tarfile.BLKTYPE
            elif kind == "fifo":
                info.type = tarfile.FIFOTYPE
            tf.addfile(info, io.BytesIO(data) if kind == "file" else None)
    return path


def make_zip(path: Path, members) -> Path:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for m in members:
            info = zipfile.ZipInfo(m["name"])
            unix = m.get("unix", stat.S_IFREG | m.get("mode", 0o644))
            info.external_attr = unix << 16
            zf.writestr(info, m.get("data", b""))
    return path


def extract(tmp_path, archive, kind, limits=LIMITS, strip=0):
    dest = tmp_path / "dest"
    return dest, bf.extract_archive(kind, archive, dest, limits, label="files[0]", strip=strip)


def refused(tmp_path, archive, kind, limits=LIMITS, strip=0):
    dest = tmp_path / "dest"
    with pytest.raises(bf.FetchError) as caught:
        bf.extract_archive(kind, archive, dest, limits, label="files[0]", strip=strip)
    return dest, str(caught.value)


def tree(root: Path) -> list[str]:
    if not root.exists():
        return []
    return sorted(str(p.relative_to(root)) for p in root.rglob("*"))


def test_a_good_tar_is_unpacked_with_normalised_modes(tmp_path):
    archive = make_tar(
        tmp_path / "a.tar.gz",
        [
            {"name": "top", "type": "dir", "mode": 0o700},
            {"name": "top/run.sh", "data": b"#!/bin/sh\n", "mode": 0o700},
            {"name": "top/data.txt", "data": b"hello", "mode": 0o600},
            {"name": "./top/sub/deep.bin", "data": b"x", "mode": 0o777},
            {"name": "top/link", "type": "sym", "link": "data.txt"},
            {"name": "top/hard", "type": "hard", "link": "top/data.txt"},
        ],
        "w:gz",
    )
    dest, count = extract(tmp_path, archive, "tar.gz")
    assert count == 6
    assert (dest / "top/data.txt").read_bytes() == b"hello"
    assert (dest / "top/hard").read_bytes() == b"hello"
    assert os.readlink(dest / "top/link") == "data.txt"
    mode = lambda p: stat.S_IMODE(os.lstat(dest / p).st_mode)  # noqa: E731
    assert mode("top/run.sh") == 0o755
    assert mode("top/data.txt") == 0o644
    assert mode("top/sub/deep.bin") == 0o755
    assert mode("top") == 0o755
    assert mode("top/sub") == 0o755
    assert mode(".") == 0o755


@pytest.mark.parametrize(
    "kind,mode", [("tar", "w"), ("tar.gz", "w:gz"), ("tar.xz", "w:xz"), ("tar.bz2", "w:bz2")]
)
def test_every_tar_flavour(tmp_path, kind, mode):
    archive = make_tar(tmp_path / "a", [{"name": "f", "data": b"1"}], mode)
    dest, _ = extract(tmp_path, archive, kind)
    assert (dest / "f").read_bytes() == b"1"


def test_a_good_zip_is_unpacked(tmp_path):
    archive = make_zip(
        tmp_path / "a.zip",
        [
            {"name": "ext/", "unix": stat.S_IFDIR | 0o755},
            {"name": "ext/blender_manifest.toml", "data": b"id = 'x'"},
            {"name": "ext/bin/tool", "data": b"x", "mode": 0o755},
        ],
    )
    dest, _ = extract(tmp_path, archive, "zip")
    assert (dest / "ext/blender_manifest.toml").read_bytes() == b"id = 'x'"
    assert stat.S_IMODE(os.lstat(dest / "ext/bin/tool").st_mode) == 0o755
    assert stat.S_IMODE(os.lstat(dest / "ext/blender_manifest.toml").st_mode) == 0o644


@pytest.mark.parametrize(
    "name",
    [
        "/etc/passwd",
        "//etc/passwd",
        "../evil",
        "a/../../evil",
        "a/b/../../../evil",
        "..",
        "a/..",
        "a\\..\\evil",
        "C:\\x",
    ],
)
def test_tar_names_that_escape_are_refused_before_anything_is_written(tmp_path, name):
    archive = make_tar(
        tmp_path / "a.tar",
        [{"name": "fine.txt", "data": b"ok"}, {"name": name, "data": b"evil"}],
    )
    dest, message = refused(tmp_path, archive, "tar")
    assert "files[0]" in message
    assert tree(dest) == []
    assert not (tmp_path / "evil").exists()


@pytest.mark.parametrize("name", ["/etc/passwd", "../evil", "a/../../evil", "a\\..\\evil"])
def test_zip_slip_is_refused(tmp_path, name):
    archive = make_zip(
        tmp_path / "a.zip", [{"name": "fine.txt", "data": b"ok"}, {"name": name, "data": b"evil"}]
    )
    dest, message = refused(tmp_path, archive, "zip")
    assert tree(dest) == []
    assert not (tmp_path / "evil").exists()


@pytest.mark.parametrize(
    "link", ["/etc/passwd", "../../outside", "a/../../../outside", "../..", "b/../../.."]
)
def test_a_symlink_leaving_the_target_is_refused(tmp_path, link):
    archive = make_tar(
        tmp_path / "a.tar",
        [{"name": "a/ok", "data": b"1"}, {"name": "a/l", "type": "sym", "link": link}],
    )
    dest, message = refused(tmp_path, archive, "tar")
    assert tree(dest) == []


def test_links_that_look_inside_but_resolve_outside_are_caught_after_resolution(tmp_path):
    # "d/up" -> ".." is inside; "e" -> "d/up/.." normalises to "d" lexically but resolves to
    # the parent of the target. Only the resolved check sees it.
    archive = make_tar(
        tmp_path / "a.tar",
        [
            {"name": "d/f", "data": b"1"},
            {"name": "d/up", "type": "sym", "link": ".."},
            {"name": "e", "type": "sym", "link": "d/up/.."},
        ],
    )
    dest, message = refused(tmp_path, archive, "tar")
    assert "outside" in message


def test_a_symlink_chain_cannot_reach_out(tmp_path):
    # b -> a/.. is inside only if a is a real directory; a is itself a symlink out.
    archive = make_tar(
        tmp_path / "a.tar",
        [
            {"name": "a", "type": "sym", "link": "x/y"},
            {"name": "x/y/z", "data": b"1"},
            {"name": "b", "type": "sym", "link": "a/../../.."},
        ],
    )
    dest, _ = refused(tmp_path, archive, "tar")
    assert tree(dest) == []


def test_a_file_cannot_be_written_through_a_symlink(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    archive = make_tar(
        tmp_path / "a.tar",
        [
            {"name": "l", "type": "sym", "link": str(outside)},
            {"name": "l/pwned", "data": b"evil"},
        ],
    )
    refused(tmp_path, archive, "tar")
    assert list(outside.iterdir()) == []


def test_an_inside_symlink_to_a_directory_is_kept_and_nothing_goes_through_it(tmp_path):
    archive = make_tar(
        tmp_path / "a.tar",
        [
            {"name": "real/f", "data": b"1"},
            {"name": "alias", "type": "sym", "link": "real"},
            {"name": "alias/g", "data": b"2"},
        ],
    )
    # a member below a symlink member is a conflict, never a write through the link
    dest, message = refused(tmp_path, archive, "tar")
    assert not (tmp_path / "dest" / "real" / "g").exists()


@pytest.mark.parametrize("link", ["/etc/passwd", "../x", "a/../../x", "missing", "sym"])
def test_hard_links_must_name_an_earlier_file_inside(tmp_path, link):
    archive = make_tar(
        tmp_path / "a.tar",
        [
            {"name": "f", "data": b"1"},
            {"name": "sym", "type": "sym", "link": "f"},
            {"name": "h", "type": "hard", "link": link},
        ],
    )
    dest, _ = refused(tmp_path, archive, "tar")
    assert tree(dest) == []


@pytest.mark.parametrize("kind", ["chr", "blk", "fifo"])
def test_devices_and_fifos_are_refused(tmp_path, kind):
    archive = make_tar(
        tmp_path / "a.tar", [{"name": "f", "data": b"1"}, {"name": "dev", "type": kind}]
    )
    dest, message = refused(tmp_path, archive, "tar")
    assert "dev" in message
    assert tree(dest) == []


def test_zip_special_files_are_refused(tmp_path):
    archive = make_zip(
        tmp_path / "a.zip", [{"name": "dev", "unix": stat.S_IFCHR | 0o644, "data": b""}]
    )
    refused(tmp_path, archive, "zip")
    archive = make_zip(
        tmp_path / "b.zip", [{"name": "p", "unix": stat.S_IFIFO | 0o644, "data": b""}]
    )
    refused(tmp_path, archive, "zip")


def test_zip_symlinks_follow_the_same_rules(tmp_path):
    bad = make_zip(
        tmp_path / "bad.zip",
        [{"name": "l", "unix": stat.S_IFLNK | 0o777, "data": b"../../etc/passwd"}],
    )
    refused(tmp_path, bad, "zip")
    assert not (tmp_path / "dest").exists()
    good = make_zip(
        tmp_path / "good.zip",
        [
            {"name": "f", "data": b"1"},
            {"name": "l", "unix": stat.S_IFLNK | 0o777, "data": b"f"},
        ],
    )
    dest, _ = extract(tmp_path, good, "zip")
    assert os.readlink(dest / "l") == "f"


def test_set_id_and_sticky_bits_are_dropped(tmp_path):
    archive = make_tar(
        tmp_path / "a.tar",
        [
            {"name": "d", "type": "dir", "mode": 0o1777},
            {"name": "d/suid", "data": b"x", "mode": 0o4755},
            {"name": "d/sgid", "data": b"x", "mode": 0o6644},
        ],
    )
    dest, _ = extract(tmp_path, archive, "tar")
    for name, want in (("d/suid", 0o755), ("d/sgid", 0o644), ("d", 0o755)):
        assert stat.S_IMODE(os.lstat(dest / name).st_mode) == want


def test_too_many_members_is_a_bomb(tmp_path):
    archive = make_tar(
        tmp_path / "a.tar", [{"name": f"f{i}", "data": b"x"} for i in range(LIMITS.max_members + 1)]
    )
    dest, message = refused(tmp_path, archive, "tar")
    assert "members" in message
    assert tree(dest) == []


def test_too_many_zip_members_is_a_bomb(tmp_path):
    archive = make_zip(
        tmp_path / "a.zip", [{"name": f"f{i}", "data": b"x"} for i in range(LIMITS.max_members + 1)]
    )
    refused(tmp_path, archive, "zip")


def test_an_unpacked_size_over_the_cap_is_a_bomb(tmp_path):
    # 4 MiB of zeros compress to a few KiB: the archive is tiny, the content is not.
    archive = make_tar(tmp_path / "a.tar.gz", [{"name": "zeros", "data": bytes(4 << 20)}], "w:gz")
    assert archive.stat().st_size < 100_000
    dest, message = refused(tmp_path, archive, "tar.gz")
    assert "unpacked" in message
    assert tree(dest) == []


def test_a_zip_bomb_is_refused(tmp_path):
    archive = make_zip(tmp_path / "a.zip", [{"name": "zeros", "data": bytes(4 << 20)}])
    dest, message = refused(tmp_path, archive, "zip")
    assert "unpacked" in message
    assert tree(dest) == []


def test_many_hard_links_to_one_file_count_each_time(tmp_path):
    members = [{"name": "big", "data": bytes(300_000)}] + [
        {"name": f"h{i}", "type": "hard", "link": "big"} for i in range(5)
    ]
    archive = make_tar(tmp_path / "a.tar", members)
    dest, message = refused(tmp_path, archive, "tar")
    assert "unpacked" in message


def test_the_writer_counts_the_bytes_that_really_come_out(tmp_path):
    """Defence in depth: the declared sizes are checked first, and the bytes written are
    counted too, so a header that understates its member cannot get past the cap."""
    written = bf._Written(1000, "files[0]")
    with pytest.raises(bf.FetchError, match="unpacked"):
        bf._write_file(tmp_path / "f", io.BytesIO(bytes(5000)), written, False)


def test_duplicate_file_members_are_refused(tmp_path):
    archive = make_tar(
        tmp_path / "a.tar", [{"name": "f", "data": b"1"}, {"name": "./f", "data": b"2"}]
    )
    refused(tmp_path, archive, "tar")


def test_a_file_and_a_directory_of_one_name_are_refused(tmp_path):
    archive = make_tar(
        tmp_path / "a.tar", [{"name": "f", "data": b"1"}, {"name": "f/g", "data": b"2"}]
    )
    refused(tmp_path, archive, "tar")


def test_an_empty_archive_is_refused(tmp_path):
    archive = make_tar(tmp_path / "a.tar", [])
    _, message = refused(tmp_path, archive, "tar")
    assert "empty" in message


def test_a_file_that_is_not_an_archive_is_refused(tmp_path):
    junk = tmp_path / "junk"
    junk.write_bytes(b"not an archive at all" * 10)
    for kind in ("zip", "tar", "tar.gz", "tar.xz", "tar.bz2"):
        _, message = refused(tmp_path, junk, kind)
        assert f"not a valid {kind} archive" in message


def test_an_existing_destination_is_never_reused(tmp_path):
    archive = make_tar(tmp_path / "a.tar", [{"name": "f", "data": b"1"}])
    (tmp_path / "dest").mkdir()
    with pytest.raises(bf.FetchError):
        bf.extract_archive("tar", archive, tmp_path / "dest", LIMITS, label="files[0]")


def test_the_unpacked_tree_check_catches_what_extraction_should_never_make(tmp_path):
    root = tmp_path / "t"
    root.mkdir()
    (root / "ok").write_text("x")
    bf.verify_tree(root, label="files[0]")
    (root / "bad").symlink_to("/etc")
    with pytest.raises(bf.FetchError):
        bf.verify_tree(root, label="files[0]")
    (root / "bad").unlink()
    f = root / "suid"
    f.write_text("x")
    f.chmod(0o4755)
    with pytest.raises(bf.FetchError):
        bf.verify_tree(root, label="files[0]")
    f.unlink()
    os.mkfifo(root / "fifo")
    with pytest.raises(bf.FetchError):
        bf.verify_tree(root, label="files[0]")


# --- the download ------------------------------------------------------------------------------


class _Server:
    def __init__(self, routes):
        self.routes = routes
        self.sent = {}
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                route = outer.routes.get(self.path)
                if route is None:
                    self.send_error(404)
                    return
                status, headers, body = route
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                length = headers.get("Content-Length")
                if length is None and status == 200:
                    self.send_header("Connection", "close")
                self.end_headers()
                sent = 0
                try:
                    if callable(body):
                        for chunk in body():
                            self.wfile.write(chunk)
                            sent += len(chunk)
                    else:
                        self.wfile.write(body)
                        sent = len(body)
                except OSError:
                    pass
                outer.sent[self.path] = sent

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def url(self, path):
        return f"http://127.0.0.1:{self.port}{path}"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def server(monkeypatch):
    # The URL rules (https, no private address) are pinned above; here a plain local
    # server stands in for the internet, so only the checks of the entry are lifted.
    monkeypatch.setattr(bf, "check_url", lambda url, rules=None: None)
    servers = []

    def make(routes):
        s = _Server(routes)
        servers.append(s)
        return s

    yield make
    for s in servers:
        s.close()


def _spec(tmp_path, files, token="b" * 32, total_unpacked=1 << 22):
    path = tmp_path / "files.json"
    path.write_text(
        json.dumps(
            {
                "token": token,
                "max_files": 32,
                "rules": {
                    "url_max_chars": 2048,
                    "path_max_chars": 1024,
                    "roots": ["/opt/", "/usr/local/share/"],
                    "reserved_path": "/opt/collhive",
                },
                "limits": {
                    "file_max_bytes": LIMITS.file_max_bytes,
                    "total_max_bytes": LIMITS.total_max_bytes,
                    "unpacked_max_bytes": LIMITS.unpacked_max_bytes,
                    "max_members": LIMITS.max_members,
                    "read_timeout": LIMITS.read_timeout,
                    "max_redirects": LIMITS.max_redirects,
                    "total_unpacked_max_bytes": total_unpacked,
                },
                "files": files,
            }
        )
    )
    return path


def test_a_matching_download_is_placed_read_only_and_sized(tmp_path, server, capsys):
    body = b"hello world" * 100
    s = server({"/a.bin": (200, {"Content-Length": str(len(body))}, body)})
    spec = _spec(
        tmp_path,
        [
            {
                "url": s.url("/a.bin"),
                "sha256": hashlib.sha256(body).hexdigest(),
                "path": "/opt/a.bin",
                "unpack": False,
            }
        ],
    )
    out = tmp_path / "out"
    assert bf.run(spec, out) == 0
    placed = out / "root/opt/a.bin"
    assert placed.read_bytes() == body
    assert stat.S_IMODE(os.lstat(placed).st_mode) == 0o644
    printed = capsys.readouterr().out
    assert f"{'b' * 32} file 0 {len(body)}" in printed
    assert "files[0]" in printed


def test_an_archive_is_unpacked_into_its_folder(tmp_path, server):
    archive = make_tar(tmp_path / "src.tar.gz", [{"name": "d/f", "data": b"1"}], "w:gz")
    body = archive.read_bytes()
    s = server({"/a.tar.gz": (200, {"Content-Length": str(len(body))}, body)})
    spec = _spec(
        tmp_path,
        [
            {
                "url": s.url("/a.tar.gz"),
                "sha256": hashlib.sha256(body).hexdigest(),
                "path": "/opt/d",
                "unpack": True,
            }
        ],
    )
    out = tmp_path / "out"
    assert bf.run(spec, out) == 0
    assert (out / "root/opt/d" / "d" / "f").read_bytes() == b"1"


def test_a_sha256_mismatch_fails_with_the_specs_message(tmp_path, server, capsys):
    bodies = [b"payload0", b"payload1", b"payload2"]
    s = server({f"/x{i}": (200, {"Content-Length": str(len(b))}, b) for i, b in enumerate(bodies)})
    good = hashlib.sha256(b"fine").hexdigest()
    got = hashlib.sha256(bodies[1]).hexdigest()
    spec = _spec(
        tmp_path,
        [
            {
                "url": s.url("/x0"),
                "sha256": hashlib.sha256(bodies[0]).hexdigest(),
                "path": "/opt/a",
                "unpack": False,
            },
            {"url": s.url("/x1"), "sha256": good, "path": "/opt/b", "unpack": False},
            {
                "url": s.url("/x2"),
                "sha256": hashlib.sha256(bodies[2]).hexdigest(),
                "path": "/opt/c",
                "unpack": False,
            },
        ],
    )
    out = tmp_path / "out"
    assert bf.run(spec, out) == 1
    printed = capsys.readouterr().out
    expected = f"files[1]: the download's sha256 is {got}, expected {good}"
    assert f"{'b' * 32} fileserror {expected}" in printed
    # the failed file leaves nothing behind, and the one after it is never fetched
    assert not (out / "root/opt/b").exists()
    assert not (out / "root/opt/c").exists()


def test_a_download_over_the_cap_is_cut_while_it_streams(tmp_path, server, capsys):
    chunk = bytes(64 * 1024)

    def endless():
        for _ in range(400):  # 25 MiB if it were read to the end
            yield chunk

    s = server({"/big": (200, {}, endless)})
    spec = _spec(
        tmp_path, [{"url": s.url("/big"), "sha256": SHA, "path": "/opt/a", "unpack": False}]
    )
    assert bf.run(spec, tmp_path / "out") == 1
    assert "larger than" in capsys.readouterr().out
    for _ in range(100):
        if "/big" in s.sent:
            break
        time.sleep(0.05)
    # far from the 25 MiB it would send: the socket's own buffers are all that got out
    assert s.sent["/big"] < 12 * 1024 * 1024


def test_a_declared_length_over_the_cap_is_refused_without_reading(tmp_path, server, capsys):
    s = server({"/big": (200, {"Content-Length": str(LIMITS.file_max_bytes + 1)}, b"x" * 10)})
    spec = _spec(
        tmp_path, [{"url": s.url("/big"), "sha256": SHA, "path": "/opt/a", "unpack": False}]
    )
    assert bf.run(spec, tmp_path / "out") == 1
    assert "larger than" in capsys.readouterr().out


def test_the_total_over_all_files_is_capped(tmp_path, server, capsys):
    bodies = [bytes([i]) * 900_000 for i in range(6)]
    s = server({f"/f{i}": (200, {"Content-Length": str(len(b))}, b) for i, b in enumerate(bodies)})
    spec = _spec(
        tmp_path,
        [
            {
                "url": s.url(f"/f{i}"),
                "sha256": hashlib.sha256(b).hexdigest(),
                "path": f"/opt/f{i}",
                "unpack": False,
            }
            for i, b in enumerate(bodies)
        ],
    )
    assert bf.run(spec, tmp_path / "out") == 1
    out = capsys.readouterr().out
    assert "files[4]" in out and "all the files" in out


def test_an_http_error_names_the_file(tmp_path, server, capsys):
    s = server({})
    spec = _spec(
        tmp_path, [{"url": s.url("/missing"), "sha256": SHA, "path": "/opt/a", "unpack": False}]
    )
    assert bf.run(spec, tmp_path / "out") == 1
    assert "files[0]: the download failed: HTTP 404" in capsys.readouterr().out


def test_a_file_that_is_not_the_archive_it_says_fails_by_name(tmp_path, server, capsys):
    body = b"plain text"
    s = server({"/a.zip": (200, {"Content-Length": str(len(body))}, body)})
    spec = _spec(
        tmp_path,
        [
            {
                "url": s.url("/a.zip"),
                "sha256": hashlib.sha256(body).hexdigest(),
                "path": "/opt/d",
                "unpack": True,
            }
        ],
    )
    assert bf.run(spec, tmp_path / "out") == 1
    assert "files[0]" in capsys.readouterr().out


def test_the_script_re_validates_the_whole_list(tmp_path, capsys):
    """Nothing it is handed is trusted: a bad entry stops it before any request."""
    spec = _spec(
        tmp_path,
        [{"url": "http://example.com/a", "sha256": SHA, "path": "/opt/a", "unpack": False}],
    )
    assert bf.run(spec, tmp_path / "out") == 1
    assert "files[0]" in capsys.readouterr().out
    assert not (tmp_path / "out").exists() or list((tmp_path / "out").iterdir()) == []


def test_a_redirect_is_followed_only_to_an_https_public_address(monkeypatch):
    guard = bf.RedirectGuard(max_redirects=3)

    class Req:
        full_url = "https://example.com/a"
        headers: dict = {}
        origin_req_host = "example.com"
        unverifiable = False

        def get_method(self):
            return "GET"

        data = None

        def __init__(self):
            self.redirect_dict = {}

    for target in (
        "http://example.com/b",
        "https://127.0.0.1/b",
        "https://169.254.169.254/b",
        "https://user:pw@example.com/b",
        "file:///etc/passwd",
        "https://[::1]/b",
    ):
        with pytest.raises(HTTPError):
            guard.redirect_request(Req(), None, 302, "Found", {}, target)


def test_the_error_line_cannot_be_forged_with_a_newline(tmp_path, server, capsys):
    # an HTTP reason phrase is the server's text; it never reaches the log raw
    s = server({})
    spec = _spec(
        tmp_path, [{"url": s.url("/nope"), "sha256": SHA, "path": "/opt/a", "unpack": False}]
    )
    bf.run(spec, tmp_path / "out")
    for line in capsys.readouterr().out.splitlines():
        assert "\x00" not in line


def test_clean_strips_control_characters_and_clips():
    assert bf.clean("a\nb\x00c\r\x1b[31m") == "a b c [31m"
    assert len(bf.clean("x" * 1000)) <= 300


# --- strip_components, LZMA zips, links that survive (Blender) -----------------------


def blender_like_tar(path: Path) -> Path:
    """One top-level folder, relative symlinks inside it, a hard link, a top-level loose file."""
    return make_tar(
        path,
        [
            {"name": "LICENSE-top", "data": b"loose at the top"},
            {"name": "blender-5.2.3-linux-x64", "type": "dir"},
            {"name": "blender-5.2.3-linux-x64/blender", "data": b"\x7fELF", "mode": 0o755},
            {"name": "blender-5.2.3-linux-x64/lib", "type": "dir"},
            {"name": "blender-5.2.3-linux-x64/lib/libx.so.1", "data": b"lib"},
            {"name": "blender-5.2.3-linux-x64/lib/libx.so", "type": "sym", "link": "libx.so.1"},
            {"name": "blender-5.2.3-linux-x64/liblink", "type": "sym", "link": "lib/libx.so.1"},
            {"name": "blender-5.2.3-linux-x64/5.2/py", "type": "dir"},
            {"name": "blender-5.2.3-linux-x64/5.2/py/up", "type": "sym", "link": "../../lib"},
            {
                "name": "blender-5.2.3-linux-x64/lib/hard",
                "type": "hard",
                "link": "blender-5.2.3-linux-x64/lib/libx.so.1",
            },
        ],
        "w:xz",
    )


def test_strip_one_drops_the_top_folder_and_skips_what_has_no_name_left(tmp_path):
    archive = blender_like_tar(tmp_path / "b.tar.xz")
    dest, count = extract(tmp_path, archive, "tar.xz", strip=1)
    assert (dest / "blender").read_bytes() == b"\x7fELF"
    assert stat.S_IMODE(os.lstat(dest / "blender").st_mode) == 0o755
    assert not (dest / "LICENSE-top").exists()  # a loose top-level file: skipped, as tar does
    assert not (dest / "blender-5.2.3-linux-x64").exists()
    assert count == 8  # lib, libx.so.1, libx.so, liblink, 5.2, 5.2/py, up, hard, blender - root
    # the relative symlinks inside the tree survive, and still resolve
    assert os.readlink(dest / "lib/libx.so") == "libx.so.1"
    assert os.readlink(dest / "liblink") == "lib/libx.so.1"
    assert (dest / "lib/libx.so").read_bytes() == b"lib"
    assert os.readlink(dest / "5.2/py/up") == "../../lib"
    assert (dest / "5.2/py/up/libx.so.1").read_bytes() == b"lib"
    assert (dest / "lib/hard").read_bytes() == b"lib"  # a hard link target is stripped too


def test_without_strip_nothing_is_dropped(tmp_path):
    archive = blender_like_tar(tmp_path / "b.tar.xz")
    dest, _ = extract(tmp_path, archive, "tar.xz")
    assert (dest / "LICENSE-top").exists()
    assert (dest / "blender-5.2.3-linux-x64/blender").exists()


def test_links_are_checked_after_stripping(tmp_path):
    # "../../x" from top/a/l stays inside the tree unstripped, and leaves it once top/ is gone
    members = [
        {"name": "top/a/f", "data": b"1"},
        {"name": "top/a/l", "type": "sym", "link": "../../x"},
    ]
    archive = make_tar(tmp_path / "a.tar", members)
    dest, _ = extract(tmp_path, archive, "tar")
    assert os.readlink(dest / "top/a/l") == "../../x"
    refused_dir = tmp_path / "stripped"
    refused_dir.mkdir()
    _, message = refused(refused_dir, archive, "tar", strip=1)
    assert "outside" in message


def test_a_hard_link_to_a_member_that_stripping_removed_is_refused(tmp_path):
    archive = make_tar(
        tmp_path / "a.tar",
        [
            {"name": "top/f", "data": b"1"},
            {"name": "top/h", "type": "hard", "link": "other"},
        ],
    )
    refused(tmp_path, archive, "tar", strip=1)


def test_strip_works_for_zips_and_two_levels(tmp_path):
    archive = make_zip(
        tmp_path / "a.zip",
        [
            {"name": "a/b/c.txt", "data": b"c"},
            {"name": "a/b/d/e.txt", "data": b"e"},
            {"name": "a/top.txt", "data": b"skipped"},
        ],
    )
    dest, _ = extract(tmp_path, archive, "zip", strip=2)
    assert (dest / "c.txt").read_bytes() == b"c"
    assert (dest / "d/e.txt").read_bytes() == b"e"
    assert sorted(p.name for p in dest.iterdir()) == ["c.txt", "d"]


def test_an_archive_with_nothing_left_after_stripping_is_empty(tmp_path):
    archive = make_tar(tmp_path / "a.tar", [{"name": "only", "data": b"1"}])
    _, message = refused(tmp_path, archive, "tar", strip=1)
    assert "empty" in message


def make_lzma_zip(path: Path, members: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_LZMA) as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return path


def test_a_zip_with_lzma_members_unpacks(tmp_path):
    archive = make_lzma_zip(
        tmp_path / "ext.zip",
        {"blender_manifest.toml": b'id = "looptools"\n', "__init__.py": b"x = 1\n" * 1000},
    )
    with zipfile.ZipFile(archive) as zf:
        assert {i.compress_type for i in zf.infolist()} == {zipfile.ZIP_LZMA}  # method 14
    dest, count = extract(tmp_path, archive, "zip")
    assert count == 2
    assert (dest / "blender_manifest.toml").read_bytes() == b'id = "looptools"\n'
    assert (dest / "__init__.py").read_bytes() == b"x = 1\n" * 1000


def test_a_release_then_an_lzma_extension_unpacked_inside_it(tmp_path):
    release, _ = extract(tmp_path, blender_like_tar(tmp_path / "b.tar.xz"), "tar.xz", strip=1)
    ext = make_lzma_zip(tmp_path / "ext.zip", {"blender_manifest.toml": b"id", "mod.py": b"y"})
    target = release / "5.2/extensions/system/looptools"
    assert not target.exists()
    count = bf.extract_archive("zip", ext, target, LIMITS, label="files[1]")
    assert count == 2 and (target / "mod.py").read_bytes() == b"y"
    assert (release / "lib/libx.so").is_symlink()  # the release is untouched
    # a second unpack onto what is there is refused: no merge, no replace
    with pytest.raises(bf.FetchError, match="already exists"):
        bf.extract_archive("zip", ext, target, LIMITS, label="files[2]")


def test_run_fetches_a_release_and_an_extension_applied_in_order(tmp_path, server):
    tar = blender_like_tar(tmp_path / "b.tar.xz").read_bytes()
    zipped = make_lzma_zip(tmp_path / "e.zip", {"blender_manifest.toml": b"id"}).read_bytes()
    s = server(
        {
            "/b.tar.xz": (200, {"Content-Length": str(len(tar))}, tar),
            "/e.zip": (200, {"Content-Length": str(len(zipped))}, zipped),
        }
    )
    spec = _spec(
        tmp_path,
        [
            {
                "url": s.url("/b.tar.xz"),
                "sha256": hashlib.sha256(tar).hexdigest(),
                "path": "/opt/blender",
                "unpack": True,
                "strip_components": 1,
            },
            {
                "url": s.url("/e.zip"),
                "sha256": hashlib.sha256(zipped).hexdigest(),
                "path": "/opt/blender/5.2/extensions/system/looptools",
                "unpack": True,
                "strip_components": 0,
            },
        ],
    )
    out = tmp_path / "out"
    assert bf.run(spec, out) == 0
    staged = out / "root/opt/blender"
    assert (staged / "blender").exists()
    assert (staged / "5.2/extensions/system/looptools/blender_manifest.toml").exists()


@pytest.mark.parametrize(
    "name",
    [
        "bool_tool",
        "extra_mesh_objects",
        "extra_curve_objectes",
        "sun_position",
        "cell_fracture",
        "add_camera_rigs",
    ],
)
def test_underscores_are_allowed_in_path_components(name):
    path = f"/opt/blender/5.2/extensions/system/{name}"
    assert bf.path_problem(path) is None
    bf.check_files([entry(path=path, url="https://e.com/x.zip", unpack=True)], max_files=32)


# --- one staging tree, totals, duplicates, lazy zips ---------------


def staged(tmp_path: Path, entries: list[tuple[dict, Path]]):
    """Place archives (as run() does) into one staging tree; returns the root and the entries."""
    root = tmp_path / "root"
    root.mkdir()
    stats = {"bytes": 0}
    files = []
    for index, (spec_entry, archive) in enumerate(entries):
        dest = bf._stage_destination(root, spec_entry["path"], f"files[{index}]")
        if spec_entry.get("unpack"):
            bf.extract_archive("tar", archive, dest, LIMITS, label=f"files[{index}]", stats=stats)
        else:
            dest.write_bytes(archive.read_bytes())
        files.append(spec_entry)
    return root, files


def test_a_link_that_only_leads_out_through_another_entry_is_refused(tmp_path):
    # A's "d -> m/x/x/../../.." dangles on its own; B (inside A) holds "x -> .": together d is "/"
    a = make_tar(tmp_path / "A.tar", [{"name": "d", "type": "sym", "link": "m/x/x/../../.."}])
    b = make_tar(tmp_path / "B.tar", [{"name": "x", "type": "sym", "link": "."}])
    root, files = staged(
        tmp_path,
        [
            ({"path": "/opt/a", "unpack": True}, a),
            ({"path": "/opt/a/m", "unpack": True}, b),
        ],
    )
    with pytest.raises(bf.FetchError) as caught:
        bf.verify_staging(root, files)
    assert "files[0]" in str(caught.value) and "leads outside its folder" in str(caught.value)


def test_a_link_that_points_to_nothing_is_refused(tmp_path):
    a = make_tar(tmp_path / "A.tar", [{"name": "d", "type": "sym", "link": "nowhere"}])
    root, files = staged(tmp_path, [({"path": "/opt/a", "unpack": True}, a)])
    with pytest.raises(bf.FetchError, match="points to nothing"):
        bf.verify_staging(root, files)


def test_links_inside_their_own_entry_pass_even_into_a_nested_entry(tmp_path):
    a = make_tar(
        tmp_path / "A.tar",
        [
            {"name": "real/f", "data": b"1"},
            {"name": "alias", "type": "sym", "link": "real"},
            {"name": "toext", "type": "sym", "link": "m"},
        ],
    )
    b = make_tar(tmp_path / "B.tar", [{"name": "g", "data": b"2"}])
    root, files = staged(
        tmp_path,
        [({"path": "/opt/a", "unpack": True}, a), ({"path": "/opt/a/m", "unpack": True}, b)],
    )
    bf.verify_staging(root, files)


def test_an_entry_is_never_placed_through_a_link_or_onto_what_exists(tmp_path):
    a = make_tar(
        tmp_path / "A.tar", [{"name": "d", "type": "sym", "link": "."}, {"name": "f", "data": b"1"}]
    )
    root = tmp_path / "root"
    root.mkdir()
    bf.extract_archive(
        "tar", a, bf._stage_destination(root, "/opt/a", "files[0]"), LIMITS, label="files[0]"
    )
    with pytest.raises(bf.FetchError, match="symbolic link"):
        bf._stage_destination(root, "/opt/a/d/etc/x", "files[1]")
    with pytest.raises(bf.FetchError, match="already exists in the image"):
        bf._stage_destination(root, "/opt/a/f", "files[1]")
    with pytest.raises(bf.FetchError, match="already exists in the image"):
        bf._stage_destination(root, "/opt/a/d", "files[1]")  # a link is there already
    with pytest.raises(bf.FetchError, match="inside the file"):
        bf._stage_destination(root, "/opt/a/f/x", "files[1]")
    assert not (root / "opt/a/etc").exists()


def test_a_parent_that_is_a_link_in_the_finished_tree_is_refused(tmp_path):
    root = tmp_path / "root"
    (root / "opt").mkdir(parents=True)
    (root / "opt" / "real").mkdir()
    (root / "opt" / "a").symlink_to("real")
    with pytest.raises(bf.FetchError, match="files\\[0\\]: /opt/a is a symbolic link"):
        bf.verify_staging(root, [{"path": "/opt/a/x", "unpack": False}])


def test_run_refuses_the_blocker_chain_before_anything_is_written_through_the_link(
    tmp_path, server, capsys
):
    a = make_tar(
        tmp_path / "A.tar", [{"name": "d", "type": "sym", "link": "m/x/x/../../.."}]
    ).read_bytes()
    b = make_tar(tmp_path / "B.tar", [{"name": "x", "type": "sym", "link": "."}]).read_bytes()
    c = b"escaped"
    s = server(
        {
            f"/{n}": (200, {"Content-Length": str(len(d))}, d)
            for n, d in (("A.tar", a), ("B.tar", b), ("C", c))
        }
    )
    spec = _spec(
        tmp_path,
        [
            {
                "url": s.url("/A.tar"),
                "sha256": hashlib.sha256(a).hexdigest(),
                "path": "/opt/a",
                "unpack": True,
            },
            {
                "url": s.url("/B.tar"),
                "sha256": hashlib.sha256(b).hexdigest(),
                "path": "/opt/a/m",
                "unpack": True,
            },
            {
                "url": s.url("/C"),
                "sha256": hashlib.sha256(c).hexdigest(),
                "path": "/opt/a/d/etc/collhive-escaped",
            },
        ],
    )
    out = tmp_path / "out"
    assert bf.run(spec, out) == 1
    printed = capsys.readouterr().out
    assert "files[2]: /opt/a/d is a symbolic link" in printed
    assert not (tmp_path / "out" / "root" / "etc").exists()


def test_two_entries_never_share_a_path_in_the_staging_tree(tmp_path, server, capsys):
    one, two = b"one", b"two"
    s = server(
        {"/1": (200, {"Content-Length": "3"}, one), "/2": (200, {"Content-Length": "3"}, two)}
    )
    spec = _spec(
        tmp_path,
        [
            {
                "url": s.url("/1"),
                "sha256": hashlib.sha256(one).hexdigest(),
                "path": "/opt/x",
                "unpack": False,
            },
            {
                "url": s.url("/2"),
                "sha256": hashlib.sha256(two).hexdigest(),
                "path": "/opt/x",
                "unpack": False,
            },
        ],
    )
    # the list itself is refused first (the same path twice); the staging guard is the backstop
    assert bf.run(spec, tmp_path / "out") == 1
    assert "Another file uses this path" in capsys.readouterr().out


def test_the_total_unpacked_cap_across_entries_is_enforced_while_extracting(tmp_path):
    big = make_tar(tmp_path / "big.tar", [{"name": "f", "data": bytes(600_000)}])
    limits = bf.Limits(1 << 20, 4 << 20, 1 << 20, 50, 5, 3, total_unpacked_max_bytes=1_000_000)
    stats = {"bytes": 0}
    bf.extract_archive("tar", big, tmp_path / "one", limits, label="files[0]", stats=stats)
    assert stats["bytes"] == 600_000
    with pytest.raises(bf.FetchError, match="all the entries are larger than"):
        bf.extract_archive("tar", big, tmp_path / "two", limits, label="files[1]", stats=stats)
    assert not (tmp_path / "two").exists()


def test_the_total_cap_also_counts_bytes_really_written(tmp_path):
    written = bf._Written(
        1000, "files[0]", "files[0]: the unpacked files of all the entries are larger than 8 GiB"
    )
    with pytest.raises(bf.FetchError, match="all the entries"):
        bf._write_file(tmp_path / "f", io.BytesIO(bytes(5000)), written, False)


def test_the_same_address_or_hash_twice_is_refused():
    one = entry()
    err = refusal([one, entry(url=one["url"], path="/opt/b")])
    assert (err.code, err.index, err.subfield) == ("file_url_duplicate", 1, "url")
    err = refusal([one, entry(sha256=one["sha256"], path="/opt/b")])
    assert (err.code, err.index, err.subfield) == ("file_url_duplicate", 1, "url")
    assert "SHA-256" in str(err)


def test_a_zip_opens_one_member_at_a_time(tmp_path, monkeypatch):
    archive = make_zip(
        tmp_path / "many.zip", [{"name": f"f{i}", "data": b"x" * 100} for i in range(40)]
    )
    open_now = 0
    peak = 0
    real_open = zipfile.ZipFile.open

    class Tracked:
        def __init__(self, inner):
            self.inner = inner

        def __enter__(self):
            nonlocal open_now, peak
            open_now += 1
            peak = max(peak, open_now)
            self.inner.__enter__()
            return self.inner

        def __exit__(self, *exc):
            nonlocal open_now
            open_now -= 1
            return self.inner.__exit__(*exc)

        def __getattr__(self, name):
            return getattr(self.inner, name)

    def tracked(self, *args, **kwargs):
        return Tracked(real_open(self, *args, **kwargs))

    monkeypatch.setattr(zipfile.ZipFile, "open", tracked)
    dest, count = extract(tmp_path, archive, "zip")
    assert count == 40 and (dest / "f39").read_bytes() == b"x" * 100
    assert peak == 1


def test_a_link_that_climbs_out_of_the_staging_tree_and_back_down_dangles_in_the_image(tmp_path):
    """realpath would follow ../ above the staging root and find the staged file again; in the
    image the root is `/`, a `..` at the top stays there, and the path does not exist."""
    root = tmp_path / "out" / "root"
    (root / "opt/a").mkdir(parents=True)
    (root / "opt/a/f").write_text("x")
    up = "../" * (len(root.parts) + 1)  # past the staging root, past the real /
    (root / "opt/a/l").symlink_to(up + str(root).lstrip("/") + "/opt/a/f")
    assert os.path.realpath(root / "opt/a/l") == str(root / "opt/a/f")  # the trap
    with pytest.raises(bf.FetchError, match="points to nothing"):
        bf.verify_staging(root, [{"path": "/opt/a", "unpack": True}])


def test_staging_resolves_links_with_the_staging_root_as_slash(tmp_path):
    root = tmp_path / "root"
    (root / "opt/a/sub").mkdir(parents=True)
    (root / "opt/a/f").write_text("x")
    (root / "opt/a/sub/up").symlink_to("../../../../../opt/a/f")  # more ..s than there are folders
    bf.verify_staging(root, [{"path": "/opt/a", "unpack": True}])  # clamps at /, lands on /opt/a/f
    (root / "opt/a/sub/out").symlink_to("../../../../etc")
    with pytest.raises(bf.FetchError):
        bf.verify_staging(root, [{"path": "/opt/a", "unpack": True}])


def _two_archives(tmp_path, server):
    big = [
        make_tar(tmp_path / f"{n}.tar", [{"name": "f", "data": bytes([n]) * 600_000}])
        for n in (1, 2)
    ]
    bodies = [p.read_bytes() for p in big]
    s = server(
        {f"/{i}.tar": (200, {"Content-Length": str(len(b))}, b) for i, b in enumerate(bodies)}
    )
    return [
        {
            "url": s.url(f"/{i}.tar"),
            "sha256": hashlib.sha256(b).hexdigest(),
            "path": f"/opt/t{i}",
            "unpack": True,
        }
        for i, b in enumerate(bodies)
    ]


def test_run_enforces_the_total_unpacked_cap_across_entries(tmp_path, server, capsys):
    files = _two_archives(tmp_path, server)
    # each archive is 600 KB (under the 1 MiB per-archive cap); together they pass 1 MB
    spec = _spec(tmp_path, files, total_unpacked=1_000_000)
    assert bf.run(spec, tmp_path / "out") == 1
    printed = capsys.readouterr().out
    assert "files[1]" in printed and "all the entries are larger than" in printed
    # and under the cap both are placed
    assert bf.run(_spec(tmp_path, files, total_unpacked=2_000_000), tmp_path / "out2") == 0


def test_a_spec_without_the_total_cap_is_an_error_not_a_silent_huge_default(tmp_path, capsys):
    spec = _spec(tmp_path, [])
    data = json.loads(spec.read_text())
    del data["limits"]["total_unpacked_max_bytes"]
    spec.write_text(json.dumps(data))
    assert bf.run(spec, tmp_path / "out") == 1
    assert "could not be read" in capsys.readouterr().out


def test_the_spec_collhive_writes_carries_the_total_cap():
    spec = json.loads(bf.build_spec([entry(path="/opt/a")], "c" * 32))
    assert spec["limits"]["total_unpacked_max_bytes"] == 8 * 1024**3


def test_an_absolute_link_target_is_resolved_from_the_root_not_the_links_folder(tmp_path):
    root = tmp_path / "root"
    (root / "opt/a").mkdir(parents=True)
    (root / "opt/a/f").write_text("x")
    assert bf._resolve_in_root(str(root), "/opt/a", "/opt/a/f") == "/opt/a/f"
    assert bf._resolve_in_root(str(root), "/opt/a", "/") == "/"
    assert bf._resolve_in_root(str(root), "/opt/a", "f") == "/opt/a/f"
