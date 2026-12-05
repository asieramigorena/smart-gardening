"""The HTTP client of the decision API, with a fake urlopen (no network)."""

from __future__ import annotations

import io
import json
import socket
import unittest
import urllib.error
from unittest import mock

from decision.api import DecisionApi, DecisionApiError

from .helpers import hold_decision

URL = "http://decision-api:8080"


def answer(body: bytes):
    response = mock.MagicMock()
    response.__enter__.return_value.read.return_value = body
    return mock.Mock(return_value=response)


def http_error(status: int, body: bytes):
    return mock.Mock(side_effect=urllib.error.HTTPError(
        f"{URL}/v1/decisions", status, "error", {"Content-Type": "application/problem+json"}, io.BytesIO(body)))


class DecisionApiTest(unittest.TestCase):
    def test_posts_json_and_returns_the_decision(self):
        urlopen = answer(json.dumps(hold_decision()).encode())
        api = DecisionApi(URL + "/", timeout_s=7, urlopen=urlopen)
        self.assertEqual(api.decide({"zone": "bed-1"}), hold_decision())
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "http://decision-api:8080/v1/decisions")
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.get_header("Content-type"), "application/json")
        self.assertEqual(json.loads(request.data), {"zone": "bed-1"})
        self.assertEqual(urlopen.call_args.kwargs["timeout"], 7)

    def test_4xx_is_not_transient_and_keeps_the_problem(self):
        problem = {"title": "Request breaks the schema", "status": 400, "detail": "(body): 'zone' is a required property"}
        api = DecisionApi(URL, urlopen=http_error(400, json.dumps(problem).encode()))
        with self.assertRaises(DecisionApiError) as caught:
            api.decide({})
        self.assertEqual(caught.exception.status, 400)
        self.assertFalse(caught.exception.transient)
        self.assertEqual(caught.exception.problem, problem)
        self.assertIn("Request breaks the schema", str(caught.exception))

    def test_422_and_404_are_not_transient(self):
        for status in (404, 422):
            api = DecisionApi(URL, urlopen=http_error(status, b'{"title": "x"}'))
            with self.assertRaises(DecisionApiError) as caught:
                api.decide({})
            self.assertFalse(caught.exception.transient)

    def test_5xx_is_transient(self):
        api = DecisionApi(URL, urlopen=http_error(500, b"Internal Server Error"))
        with self.assertRaises(DecisionApiError) as caught:
            api.decide({})
        self.assertEqual(caught.exception.status, 500)
        self.assertTrue(caught.exception.transient)
        self.assertEqual(caught.exception.problem, "Internal Server Error")

    def test_timeout_and_connection_errors_are_transient(self):
        for error in (TimeoutError("timed out"), socket.timeout("timed out"),
                      urllib.error.URLError(ConnectionRefusedError(111, "refused"))):
            api = DecisionApi(URL, urlopen=mock.Mock(side_effect=error))
            with self.assertRaises(DecisionApiError) as caught:
                api.decide({})
            self.assertTrue(caught.exception.transient)
            self.assertIsNone(caught.exception.status)

    def test_body_that_is_not_a_json_object(self):
        for body in (b"<html>", b"[]"):
            with self.assertRaises(DecisionApiError):
                DecisionApi(URL, urlopen=answer(body)).decide({})


if __name__ == "__main__":
    unittest.main()
