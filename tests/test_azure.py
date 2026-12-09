import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

import azure_pipeline as az
from models_registry import (
    BACKEND_AZURE,
    AnalysisConfig,
    VideoTestSuiteError,
    generate_test_suite,
)


class AzureFlow(unittest.TestCase):
    def flow(self, state):
        paths = []

        def route(req):
            path = req.url.path
            paths.append(req.method + " " + path)
            if path.endswith("generateAccessToken"):
                result = {"accessToken": "vi-token"}
            elif path.endswith("/Videos"):
                self.assertEqual(req.url.params["privacy"], "Private")
                result = {"id": "job"}
            elif path.endswith("/Index"):
                self.assertEqual(req.headers["Authorization"], "Bearer vi-token")
                result = {
                    "state": state,
                    "videos": [
                        {
                            "insights": {
                                "ocr": [
                                    {
                                        "text": "Checkout",
                                        "instances": [
                                            {"start": "0:00:01", "end": "0:00:03"}
                                        ],
                                    }
                                ]
                            }
                        }
                    ],
                }
            elif req.method == "DELETE":
                result = {}
            else:
                self.assertIn("Checkout", req.content.decode())
                case = {
                    "id": "X",
                    "title": "Open checkout",
                    "category": "Happy Path",
                    "priority": "High",
                    "video_timestamp": "00:01-00:03",
                    "source_basis": "Observed in UI",
                    "steps": [
                        {
                            "step_number": 1,
                            "action": "Open checkout",
                            "expected_result": "Checkout appears",
                        }
                    ],
                }
                result = {
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {
                                "content": json.dumps(
                                    {
                                        "feature_summary": "Checkout",
                                        "test_cases": [case],
                                    }
                                )
                            },
                        }
                    ]
                }
            return httpx.Response(200, json=result)

        env = dict.fromkeys(az.REQUIRED, "test")
        env["AZURE_OPENAI_ENDPOINT"] = "https://example.openai.azure.com"
        client = httpx.Client(transport=httpx.MockTransport(route))
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(os.environ, env),
            patch.object(az.httpx, "Client", return_value=client),
            patch.object(az, "ClientSecretCredential") as cred,
        ):
            cred.return_value.get_token.return_value.token = "arm-token"
            path = Path(tmp) / "clip.mp4"
            path.touch()

            def generate():
                return generate_test_suite(
                    AnalysisConfig(backend=BACKEND_AZURE), None, video_path=path
                )

            if state == "Failed":
                with self.assertRaises(VideoTestSuiteError):
                    generate()
                self.assertTrue(paths[-1].startswith("DELETE"))
            else:
                self.assertEqual(generate().suite.test_cases[0].id, "TC-001")
                self.assertTrue(paths[-2].startswith("DELETE"))

    def test_processed(self):
        self.flow("Processed")

    def test_failed(self):
        self.flow("Failed")

    def test_empty_evidence(self):
        with self.assertRaises(VideoTestSuiteError):
            az.evidence({})

    def test_invalid_service_envelopes(self):
        for response in [
            httpx.Response(200, content=b"not JSON"),
            httpx.Response(200, json=[]),
            httpx.Response(200, json={}),
        ]:
            with (
                httpx.Client(
                    transport=httpx.MockTransport(
                        lambda req, response=response: response
                    )
                ) as client,
                self.assertRaisesRegex(VideoTestSuiteError, "Authorization:"),
            ):
                az._json_request(
                    client,
                    "Authorization",
                    "POST",
                    "https://example.test",
                    required_text="accessToken",
                )

    def test_permission_failure_redacts_payload(self):
        with httpx.Client(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(
                    403,
                    text="private details",
                    headers={"x-ms-request-id": "request-123"},
                )
            )
        ) as client:
            with self.assertRaises(VideoTestSuiteError) as caught:
                az._request(client, "Upload", "POST", "https://example.test")
            self.assertIn("Upload: HTTP 403", str(caught.exception))
            self.assertIn("request-123", str(caught.exception))
            self.assertNotIn("private details", str(caught.exception))
