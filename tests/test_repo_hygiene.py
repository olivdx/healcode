import re
import subprocess
from pathlib import Path

GOOGLE_KEY = re.compile(r"AIza[0-9A-Za-z_\-]{35}")


def test_no_google_api_keys_in_tracked_files():
    files = subprocess.run(["git", "ls-files"], capture_output=True, text=True, check=True).stdout.split()
    offenders = [f for f in files if Path(f).is_file() and GOOGLE_KEY.search(Path(f).read_text(errors="ignore"))]
    assert offenders == []
