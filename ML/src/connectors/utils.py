"""
utils.py
A list of private utility functions for the connectors package.

Written by Diego Revilla on 29-11-2026
Copyright University of Deusto
"""

from __future__ import annotations

import time

import requests

from core import Metadata, SingletonMeta


class HTTPUtils(metaclass=SingletonMeta):
    """One shared HTTP session with retries for transient failures and rate limits."""

    class HTTPRuntimeError(RuntimeError):
        """Raised when a request fails after all retries."""

    MAX_WAIT_S = 60

    def __init__(self) -> None:
        self._session = requests.Session()
        self._retry_status = {int(code) for code in Metadata.load(__file__, "retry_statuses")}

    @staticmethod
    def get(url: str, *, params=None, headers=None, timeout: float = 60, retries: int = 4) -> requests.Response:
        """Tries a GET request on a URL, with guardrails for errors and rate limiting"""

        # For every retry allowed
        for attempt in range(retries + 1):

            # Try to get the page
            try:
                resp = HTTPUtils()._session.get(url, params=params, headers=headers, timeout=timeout)

            # If we hit an exception, its a connection error or a timeout
            except (requests.ConnectionError, requests.Timeout) as exc:

                # If we have used up the retries, raise an HTTPRuntimeError
                if attempt == retries:
                    raise HTTPUtils.HTTPRuntimeError(
                        f"Request failed after {attempt} retries due to {exc.__class__.__name__}: {exc}: {url}") from exc

                time.sleep(2**attempt)
                continue

            # If the response is a retryable status code, wait and retry
            if resp.status_code in HTTPUtils()._retry_status and attempt < retries:

                # Wait for the specified time or a default time
                try:
                    wait = float(resp.headers.get("Retry-After", 2**attempt))

                # If the Retry-After header is not a valid float, use the default
                except ValueError:
                    wait = 2**attempt

                time.sleep(min(wait, HTTPUtils.MAX_WAIT_S))
                continue

            return resp

        raise HTTPUtils.HTTPRuntimeError(f"unreachable after {retries} attempts. URL: {url}")
