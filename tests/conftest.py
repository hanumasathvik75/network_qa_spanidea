import sys
from pathlib import Path

import pytest

PROJECT_PARENT = Path(__file__).resolve().parents[2]
if str(PROJECT_PARENT) not in sys.path:
    sys.path.insert(0, str(PROJECT_PARENT))

from network.api.client import GNS3Client
from network.config import load_config


@pytest.fixture(scope="session")
def gns3_client():
    config = load_config()
    client = GNS3Client(
        config["controller_url"],
        config.get("api_prefix", "/v3"),
        int(config.get("request_timeout", 20)),
    )
    client.get_version()
    return client
