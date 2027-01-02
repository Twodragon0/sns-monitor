"""The Docker image ships browsers for one Playwright release, so the package must be the same version."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def test_package_and_image_use_the_same_playwright_version():
    requirements = (ROOT / "crawlers/dcinside/requirements.txt").read_text()
    dockerfile = (ROOT / "docker/Dockerfile.crawler").read_text()
    package = re.search(r"^playwright==(\S+)$", requirements, re.M)
    image = re.search(r"^FROM mcr\.microsoft\.com/playwright/python:v([\d.]+)-", dockerfile, re.M)
    assert package and image
    assert package[1] == image[1]
