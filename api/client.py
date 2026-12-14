"""Authenticated-on-demand HTTP client for the GNS3 v3 API."""

from __future__ import annotations

from getpass import getpass
import os
from urllib.parse import urljoin

import requests


class GNS3Client:
    def __init__(self, base_url: str, api_prefix: str = "/v3", timeout: int = 20):
        self.base_url = f"{base_url.rstrip('/')}/{api_prefix.strip('/')}"
        self.timeout = timeout
        self.session = requests.Session()
        access_token = os.environ.get("GNS3_ACCESS_TOKEN", "").strip()
        if access_token:
            self.session.headers["Authorization"] = f"Bearer {access_token}"
        self._authenticated = bool(access_token)

    def request(self, method: str, path: str, **kwargs) -> requests.Response:
        url = urljoin(f"{self.base_url}/", path.lstrip("/"))
        kwargs.setdefault("timeout", self.timeout)
        response = self.session.request(method, url, **kwargs)
        if response.status_code == 401 and not self._authenticated:
            self._authenticate()
            response = self.session.request(method, url, **kwargs)
        try:
            response.raise_for_status()
        except requests.HTTPError as error:
            detail = response.text.strip()
            if len(detail) > 500:
                detail = detail[:497] + "..."
            raise requests.HTTPError(
                f"{method.upper()} {url} returned HTTP {response.status_code}"
                + (f": {detail}" if detail else ""),
                response=response,
            ) from error
        return response

    def _authenticate(self) -> None:
        print("GNS3 requires authentication.")
        username = os.environ.get("GNS3_USERNAME") or input("GNS3 username: ").strip()
        password = os.environ.get("GNS3_PASSWORD") or getpass("GNS3 password: ")
        response = self.session.post(
            f"{self.base_url}/access/users/authenticate",
            json={"username": username, "password": password},
            timeout=self.timeout,
        )
        response.raise_for_status()
        token = response.json().get("access_token")
        if not token:
            raise RuntimeError("GNS3 authentication response did not include an access token.")
        self.session.headers["Authorization"] = f"Bearer {token}"
        self._authenticated = True

    def get(self, path: str, **kwargs) -> requests.Response:
        return self.request("GET", path, **kwargs)                                                                                               

    def post(self, path: str, **kwargs) -> requests.Response:       
        return self.request("POST", path, **kwargs)

    def put(self, path: str, **kwargs) -> requests.Response:           
        return self.request("PUT", path, **kwargs)

    def get_json(self, path: str, **kwargs):
        response = self.get(path, **kwargs)
        if not response.content:
            return None
        return response.json()

    def post_json(self, path: str, **kwargs):
        response = self.post(path, **kwargs)
        if not response.content:
            return None
        return response.json()

    def put_json(self, path: str, **kwargs):
        response = self.put(path, **kwargs)
        if not response.content:
            return None
        return response.json()

    def get_version(self) -> dict:
        return self.get_json("/version")
