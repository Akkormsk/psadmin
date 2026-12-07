"""Offline contract for the thin native transport."""
from io import BytesIO
import json
from unittest import TestCase
from unittest.mock import patch
from urllib.error import URLError

from .hermes_transport import send_turn, HermesError


class HermesTransportTests(TestCase):
    config = {"endpoint": "http://127.0.0.1:8642/v1/responses", "api_key": "fixture-key",
              "text": "Новый вопрос", "request_id": "fixture-turn"}

    def response(self, **changes):
        data = {"id": "resp_first", "status": "completed", "output": [
            {"type": "function_call", "status": "completed", "name": "read_cash_transactions"},
            {"type": "function_call_output", "status": "completed", "output": "internal evidence"},
            {"type": "message", "role": "assistant", "content": [
                {"type": "output_text", "text": "Итоговый ответ"}]}]}
        data.update(changes)
        return BytesIO(json.dumps(data).encode())

    @patch("tenders.hermes_transport.build_opener")
    def test_native_cursor_not_history_and_no_second_executor(self, opener):
        opener.return_value.open.return_value = self.response()
        first = send_turn(**self.config)
        request = opener.return_value.open.call_args.args[0]
        self.assertEqual(json.loads(request.data), {"model": "hermes-agent",
            "input": "Новый вопрос", "store": True, "stream": False})
        self.assertEqual(first.text, "Итоговый ответ")
        self.assertIsNone(first.usage)
        opener.return_value.open.return_value = self.response(id="resp_second",
            usage={"input_tokens": 10, "output_tokens": 2})
        result = send_turn(**{**self.config, "text": "Продолжай", "request_id": "fixture-turn-2"},
                           previous_response_id=first.response_id)
        request = opener.return_value.open.call_args.args[0]
        self.assertEqual(json.loads(request.data), {"model": "hermes-agent", "input": "Продолжай",
            "store": True, "stream": False, "previous_response_id": "resp_first"})
        self.assertEqual(request.get_header("Idempotency-key"), "fixture-turn-2")
        self.assertEqual(result.response_id, "resp_second")
        self.assertEqual(result.usage["input_tokens"], 10)

    @patch("tenders.hermes_transport.build_opener")
    def test_image_native_input(self, opener):
        opener.return_value.open.return_value = self.response()
        send_turn(**self.config, images=["data:image/png;base64,AA=="])
        body = json.loads(opener.return_value.open.call_args.args[0].data)
        self.assertEqual(body["input"][0]["content"][1]["type"], "input_image")

    @patch("tenders.hermes_transport.build_opener")
    def test_ambiguous_failure_never_retried(self, opener):
        opener.return_value.open.side_effect = URLError("fixture-key")
        with self.assertRaises(HermesError) as error:
            send_turn(**self.config)
        self.assertNotIn("fixture-key", str(error.exception))
        self.assertEqual(opener.return_value.open.call_count, 1)

    @patch("tenders.hermes_transport.build_opener")
    def test_incomplete_and_invalid_responses_rejected(self, opener):
        for updates in ({"status": "incomplete"}, {"id": ""}, {"output": []},
                        {"output": [{"type": "function_call", "status": "in_progress"}]}):
            opener.return_value.open.return_value = self.response(**updates)
            with self.assertRaises(HermesError):
                send_turn(**self.config)

    @patch("tenders.hermes_transport.build_opener")
    def test_invalid_address_and_cursor_fail_before_network(self, opener):
        for changes in ({"endpoint": "http://example.test/v1/responses"},
                        {"endpoint": "https://user:secret@example.test/v1/responses"},
                        {"previous_response_id": "foreign/path"}, {"request_id": ""}):
            with self.assertRaises(HermesError):
                send_turn(**{**self.config, **changes})
        opener.assert_not_called()
