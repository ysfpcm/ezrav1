import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from io import StringIO
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import patch

import requests
from flask import Flask

from my_project.webhook import (
    last_received_message,
    process_incoming_message,
    send_sms_response,
    webhook_bp,
)


class SmsHandlerTests(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.register_blueprint(webhook_bp)
        self.client = app.test_client()
        last_received_message.clear()
        self.addCleanup(last_received_message.clear)

    def test_excessively_nested_json_is_rejected(self):
        depth = sys.getrecursionlimit() * 20
        body = b'{"data":' + b"[" * depth + b"0" + b"]" * depth + b"}"
        with patch("my_project.webhook.process_incoming_message") as process, patch(
            "my_project.webhook.send_sms_response"
        ) as send:
            response = self.client.post(
                "/sms", data=body, content_type="application/json"
            )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json["status"], "error")
        process.assert_not_called()
        send.assert_not_called()

    @unittest.skipUnless(
        hasattr(sys, "get_int_max_str_digits") and sys.get_int_max_str_digits() > 0,
        "Python integer conversion limit is not enabled",
    )
    def test_json_with_oversized_integer_is_rejected(self):
        digits = b"9" * (sys.get_int_max_str_digits() + 1)
        body = b'{"data":' + digits + b"}"
        with patch("my_project.webhook.process_incoming_message") as process, patch(
            "my_project.webhook.send_sms_response"
        ) as send:
            response = self.client.post(
                "/sms", data=body, content_type="application/json"
            )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json["status"], "error")
        process.assert_not_called()
        send.assert_not_called()

    def test_downstream_recursion_error_remains_a_server_error(self):
        event = {
            "data": {
                "event_type": "message.received",
                "payload": {"text": "Hello", "from": {"phone_number": "+15551234567"}},
            }
        }
        with patch(
            "my_project.webhook.process_incoming_message", side_effect=RecursionError
        ), patch("my_project.webhook.send_sms_response") as send:
            response = self.client.post("/sms", json=event)

        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.json["message"], "Internal server error")
        send.assert_not_called()

    def test_concurrent_apps_use_their_own_openai_keys(self):
        barrier = Barrier(2)

        def completion(key):
            barrier.wait(timeout=5)
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=key()))]
            )

        class FakeClient:
            def __init__(self, api_key):
                self.chat = SimpleNamespace(
                    completions=SimpleNamespace(
                        create=lambda **kwargs: completion(lambda: api_key)
                    )
                )

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

        def process_with_key(key):
            app = Flask(key)
            app.config["OPENAI_API_KEY"] = key
            with app.app_context():
                return process_incoming_message("Hello")

        from my_project.webhook import openai

        shared_chat = SimpleNamespace(
            completions=SimpleNamespace(
                create=lambda **kwargs: completion(lambda: openai.api_key)
            )
        )
        with patch.object(openai, "api_key", None, create=True), patch.object(
            openai, "chat", shared_chat, create=True
        ), patch.object(openai, "OpenAI", FakeClient, create=True):
            with ThreadPoolExecutor(max_workers=2) as executor:
                replies = list(executor.map(process_with_key, ("key-one", "key-two")))

        self.assertEqual(replies, ["key-one", "key-two"])

    def test_sender_number_is_normalized_before_replying(self):
        event = {
            "data": {
                "event_type": "message.received",
                "payload": {
                    "text": " Hello ",
                    "from": {"phone_number": "  +15551234567  "},
                },
            }
        }
        with patch(
            "my_project.webhook.process_incoming_message", return_value="Hi"
        ) as process, patch("my_project.webhook.send_sms_response") as send:
            response = self.client.post("/sms", json=event)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["from_number"], "+15551234567")
        self.assertEqual(last_received_message["from"], "+15551234567")
        process.assert_called_once_with("Hello")
        send.assert_called_once_with("+15551234567", "Hi")

    def test_successful_request_does_not_print_sms_contents(self):
        event = {
            "data": {
                "event_type": "message.received",
                "payload": {
                    "text": "private incoming message",
                    "from": {"phone_number": "+15551234567"},
                },
            }
        }
        completion = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="private reply"))]
        )
        telnyx_response = requests.Response()
        telnyx_response.status_code = 202
        telnyx_response._content = b'{"data": {"id": "private delivery detail"}}'
        output = StringIO()
        with redirect_stdout(output), patch(
            "my_project.webhook.openai.OpenAI", create=True
        ) as openai_client, patch(
            "my_project.webhook.requests.post", return_value=telnyx_response
        ) as post:
            chat = openai_client.return_value.__enter__.return_value.chat
            chat.completions.create.return_value = completion
            response = self.client.post("/sms", json=event)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            chat.completions.create.call_args.kwargs["messages"][1]["content"],
            "private incoming message",
        )
        self.assertEqual(post.call_args.kwargs["json"]["to"], "+15551234567")
        self.assertEqual(post.call_args.kwargs["json"]["text"], "private reply")
        for private_value in (
            "+15551234567",
            "private incoming message",
            "private reply",
            "private delivery detail",
        ):
            with self.subTest(private_value=private_value):
                self.assertNotIn(private_value, output.getvalue())

    def test_upstream_errors_do_not_log_private_details(self):
        event = {
            "data": {
                "event_type": "message.received",
                "payload": {
                    "text": "private incoming message",
                    "from": {"phone_number": "+15551234567"},
                },
            }
        }
        for failing_operation in ("process_incoming_message", "send_sms_response"):
            with self.subTest(failing_operation=failing_operation):
                with patch(
                    "my_project.webhook.process_incoming_message", return_value="Hi"
                ), patch("my_project.webhook.send_sms_response"), patch(
                    f"my_project.webhook.{failing_operation}",
                    side_effect=RuntimeError("private upstream response"),
                ), self.assertLogs(
                    self.client.application.logger, level="ERROR"
                ) as logs:
                    response = self.client.post("/sms", json=event)

                self.assertEqual(response.status_code, 500)
                self.assertEqual(response.json["message"], "Internal server error")
                self.assertIn("Error processing SMS (RuntimeError)", logs.output[0])
                self.assertIsNone(logs.records[0].exc_info)
                self.assertNotIn("private upstream response", "\n".join(logs.output))

    def test_whitespace_only_sender_is_rejected(self):
        event = {
            "data": {
                "event_type": "message.received",
                "payload": {"text": "Hello", "from": {"phone_number": "  "}},
            }
        }
        with patch("my_project.webhook.process_incoming_message") as process, patch(
            "my_project.webhook.send_sms_response"
        ) as send:
            response = self.client.post("/sms", json=event)

        self.assertEqual(response.status_code, 400)
        process.assert_not_called()
        send.assert_not_called()

    def test_missing_or_invalid_event_type_is_rejected(self):
        events = [
            {},
            {"data": {}},
            {"data": {"event_type": None}},
            {"data": {"event_type": ""}},
            {"data": {"event_type": "  "}},
            {"data": {"event_type": 123}},
        ]
        with patch("my_project.webhook.process_incoming_message") as process, patch(
            "my_project.webhook.send_sms_response"
        ) as send:
            for event in events:
                with self.subTest(event=event):
                    response = self.client.post("/sms", json=event)
                    self.assertEqual(response.status_code, 400)
                    self.assertEqual(response.json["status"], "error")

        process.assert_not_called()
        send.assert_not_called()

    def test_other_event_type_is_ignored(self):
        with patch("my_project.webhook.process_incoming_message") as process, patch(
            "my_project.webhook.send_sms_response"
        ) as send:
            for event_type in ("message.sent", "  message.sent  "):
                with self.subTest(event_type=event_type):
                    response = self.client.post(
                        "/sms", json={"data": {"event_type": event_type}}
                    )
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.json["status"], "ignored")
                    self.assertEqual(
                        response.json["message"], "Ignored event type: message.sent"
                    )

        process.assert_not_called()
        send.assert_not_called()

    def test_padded_received_event_type_is_processed(self):
        event = {
            "data": {
                "event_type": "  message.received  ",
                "payload": {
                    "text": "Hello",
                    "from": {"phone_number": "+15551234567"},
                },
            }
        }
        with patch(
            "my_project.webhook.process_incoming_message", return_value="Hi"
        ) as process, patch("my_project.webhook.send_sms_response") as send:
            response = self.client.post("/sms", json=event)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["status"], "success")
        process.assert_called_once_with("Hello")
        send.assert_called_once_with("+15551234567", "Hi")

    def test_invalid_openai_reply_is_not_sent(self):
        event = {
            "data": {
                "event_type": "message.received",
                "payload": {
                    "text": "Hello",
                    "from": {"phone_number": "+15551234567"},
                },
            }
        }
        for content in ("", "  \n  ", None):
            with self.subTest(content=content):
                completion = SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content=content))]
                )
                with patch(
                    "my_project.webhook.openai.OpenAI", create=True
                ) as openai_client, patch(
                    "my_project.webhook.send_sms_response"
                ) as send:
                    chat = openai_client.return_value.__enter__.return_value.chat
                    chat.completions.create.return_value = completion
                    response = self.client.post("/sms", json=event)

                self.assertEqual(response.status_code, 500)
                self.assertEqual(response.json["status"], "error")
                send.assert_not_called()

    def test_openai_reply_is_trimmed_before_sending(self):
        event = {
            "data": {
                "event_type": "message.received",
                "payload": {
                    "text": "Hello",
                    "from": {"phone_number": "+15551234567"},
                },
            }
        }
        completion = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=" Hi! \n"))]
        )
        with patch(
            "my_project.webhook.openai.OpenAI", create=True
        ) as openai_client, patch("my_project.webhook.send_sms_response") as send:
            chat = openai_client.return_value.__enter__.return_value.chat
            chat.completions.create.return_value = completion
            response = self.client.post("/sms", json=event)

        self.assertEqual(response.status_code, 200)
        send.assert_called_once_with("+15551234567", "Hi!")

    def test_telnyx_non_success_is_not_reported_as_success(self):
        event = {
            "data": {
                "event_type": "message.received",
                "payload": {
                    "text": "Hello",
                    "from": {"phone_number": "+15551234567"},
                },
            }
        }
        for status_code in (302, 400, 500):
            with self.subTest(status_code=status_code):
                telnyx_response = requests.Response()
                telnyx_response.status_code = status_code
                telnyx_response._content = b"{}"
                with patch(
                    "my_project.webhook.process_incoming_message", return_value="Hi"
                ), patch(
                    "my_project.webhook.requests.post", return_value=telnyx_response
                ):
                    response = self.client.post("/sms", json=event)

                self.assertEqual(response.status_code, 500)
                self.assertEqual(response.json["status"], "error")

    def test_telnyx_success_does_not_follow_redirects(self):
        telnyx_response = requests.Response()
        telnyx_response.status_code = 202
        telnyx_response._content = b'{"data": {"id": "message-id"}}'
        with self.client.application.app_context(), patch(
            "my_project.webhook.requests.post", return_value=telnyx_response
        ) as post:
            result = send_sms_response("+15551234567", "Hi")

        self.assertEqual(result, {"data": {"id": "message-id"}})
        self.assertIs(post.call_args.kwargs["allow_redirects"], False)

    def test_telnyx_success_without_json_is_reported_as_success(self):
        event = {
            "data": {
                "event_type": "message.received",
                "payload": {
                    "text": "Hello",
                    "from": {"phone_number": "+15551234567"},
                },
            }
        }
        for status_code, content in ((202, b""), (202, b"accepted"), (204, b"")):
            with self.subTest(status_code=status_code, content=content):
                telnyx_response = requests.Response()
                telnyx_response.status_code = status_code
                telnyx_response._content = content
                with patch(
                    "my_project.webhook.process_incoming_message", return_value="Hi"
                ), patch(
                    "my_project.webhook.requests.post", return_value=telnyx_response
                ) as post:
                    response = self.client.post("/sms", json=event)

                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json["status"], "success")
                post.assert_called_once()

    def test_telnyx_success_with_unparseable_json_is_reported_as_success(self):
        event = {
            "data": {
                "event_type": "message.received",
                "payload": {
                    "text": "Hello",
                    "from": {"phone_number": "+15551234567"},
                },
            }
        }
        depth = sys.getrecursionlimit() * 20
        bodies = [b"[" * depth + b"0" + b"]" * depth]
        if hasattr(sys, "get_int_max_str_digits") and sys.get_int_max_str_digits() > 0:
            bodies.append(b"9" * (sys.get_int_max_str_digits() + 1))

        for body in bodies:
            with self.subTest(body_length=len(body)):
                telnyx_response = requests.Response()
                telnyx_response.status_code = 202
                telnyx_response._content = body
                with patch(
                    "my_project.webhook.process_incoming_message", return_value="Hi"
                ), patch(
                    "my_project.webhook.requests.post", return_value=telnyx_response
                ) as post:
                    response = self.client.post("/sms", json=event)

                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json["status"], "success")
                post.assert_called_once()


if __name__ == "__main__":
    unittest.main()
