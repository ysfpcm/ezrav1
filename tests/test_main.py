import unittest
from unittest.mock import patch

from flask import Flask

from my_project.main import create_app, run_app


class RunAppTests(unittest.TestCase):
    def test_runs_without_debugger(self):
        with patch.dict("os.environ", {}, clear=True):
            with patch("my_project.main.create_app") as create_app:
                run_app()

        create_app.return_value.run.assert_called_once_with(debug=False, port=5001)

    def test_port_can_be_configured(self):
        with patch.dict("os.environ", {"PORT": "5002"}, clear=True):
            app = Flask(__name__)
            with patch("my_project.main.create_app", return_value=app):
                with patch("flask.cli.load_dotenv"):
                    with patch("werkzeug.serving.run_simple") as serve:
                        run_app()

        self.assertEqual(serve.call_args.args[1], 5002)
        self.assertFalse(serve.call_args.kwargs["use_debugger"])
        self.assertFalse(serve.call_args.kwargs["use_reloader"])

    def test_debug_environment_does_not_enable_debugger(self):
        with patch.dict("os.environ", {"FLASK_DEBUG": "1"}, clear=True):
            app = Flask(__name__)
            self.assertTrue(app.debug)

            with patch("my_project.main.create_app", return_value=app):
                with patch("flask.cli.load_dotenv"):
                    with patch("werkzeug.serving.run_simple") as serve:
                        run_app()

        self.assertFalse(app.debug)
        self.assertFalse(serve.call_args.kwargs["use_debugger"])
        self.assertFalse(serve.call_args.kwargs["use_reloader"])


class RequestSizeTests(unittest.TestCase):
    def setUp(self):
        self.client = create_app().test_client()

    def test_request_at_size_limit_is_accepted(self):
        body = b'{"data":{"event_type":"message.sent"}}'
        body += b" " * (1024 * 1024 - len(body))

        response = self.client.post("/sms", data=body, content_type="application/json")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["status"], "ignored")

    def test_oversized_request_is_rejected_before_processing(self):
        prefix = b'{"data":{"event_type":"message.received","payload":{"text":"'
        suffix = b'","from":{"phone_number":"+15551234567"}}}}'
        body = prefix + b"a" * (1024 * 1024 + 1 - len(prefix) - len(suffix)) + suffix
        with patch("my_project.webhook.process_incoming_message") as process, patch(
            "my_project.webhook.send_sms_response"
        ) as send:
            response = self.client.post(
                "/sms", data=body, content_type="application/json"
            )

        self.assertEqual(response.status_code, 413)
        self.assertEqual(response.json["status"], "error")
        process.assert_not_called()
        send.assert_not_called()


if __name__ == "__main__":
    unittest.main()
