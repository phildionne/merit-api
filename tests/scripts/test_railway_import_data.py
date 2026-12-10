import io
import os
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/railway_import_data.sh"


@pytest.mark.parametrize("split", [False, True])
def test_import_data_through_shell_entrypoint(tmp_path: Path, split: bool) -> None:
    archive = tmp_path / "source archive.tar.gz"
    files = {
        "data/mosaic/canada_elv.vrt": b"mosaic",
        "data/canada/elv/cog/tile.tif": b"tile",
    }
    with tarfile.open(archive, "w:gz") as tar:
        for name, content in files.items():
            member = tarfile.TarInfo(name)
            member.size = len(content)
            tar.addfile(member, io.BytesIO(content))

    archive_url, part_urls = archive.as_uri(), ""
    if split:
        parts = [tmp_path / "part one", tmp_path / "part two"]
        data = archive.read_bytes()
        midpoint = len(data) // 2
        _ = parts[0].write_bytes(data[:midpoint])
        _ = parts[1].write_bytes(data[midpoint:])
        archive_url, part_urls = "", " ".join(part.as_uri() for part in parts)

    railway = tmp_path / "railway"
    _ = railway.write_text('#!/bin/sh\n[ "$#" = 2 ] && [ "$1" = ssh ] || exit 2\nexec sh -c "$2"\n')
    railway.chmod(0o755)
    (tmp_path / "python").symlink_to(sys.executable)
    dest = tmp_path / "imported 'data'"
    download = tmp_path / "downloaded archive.tar.gz"
    result = subprocess.run(
        ["bash", SCRIPT],
        env={
            **os.environ,
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "ARCHIVE_URL": archive_url,
            "ARCHIVE_PART_URLS": part_urls,
            "DEST": str(dest),
            "ARCHIVE_PATH": str(download),
        },
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "Import complete:" in result.stdout
    assert "Railway data import finished." in result.stdout
    assert not download.exists()
    for name, content in files.items():
        assert (dest / name.removeprefix("data/")).read_bytes() == content
