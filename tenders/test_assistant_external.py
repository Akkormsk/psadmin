import json
import unittest
from io import BytesIO
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from .assistant_external import ExternalAgentError, call_external_agent


class ExternalAgentContractTests(unittest.TestCase):
    def setUp(self):
        self.config = {"endpoint": "https://agent.example/v1/chat/completions",
                       "api_key": "fixture-only", "timeout": 10,
                       "messages": [{"role": "user", "content": "Какой тендер открыт?"}]}

    def response(self, **updates):
        data = {"id": "test", "model": "fixture", "choices": [
            {"message": {"content": "Ответ"}, "finish_reason": "stop"}]}
        data.update(updates)
        return BytesIO(json.dumps(data).encode())

    @patch("tenders.assistant_external.build_opener")
    def test_same_contract_for_managed_timeweb_and_hermes(self, opener):
        for endpoint, model in (("https://agent.example/v1/chat/completions", None),
                                ("http://127.0.0.1:8642/v1/chat/completions", "hermes-agent")):
            with self.subTest(endpoint=endpoint):
                opener.return_value.open.return_value = self.response(
                    usage={"prompt_tokens": 12, "completion_tokens": 3})
                reply = call_external_agent(**{**self.config, "endpoint": endpoint}, model=model)
                req = opener.return_value.open.call_args.args[0]
                body = json.loads(req.data)
                self.assertEqual(req.full_url, endpoint)
                self.assertEqual(req.get_header("Authorization"), "Bearer fixture-only")
                self.assertEqual(body["messages"], self.config["messages"])
                self.assertIs(body["stream"], False)
                self.assertFalse({"tools", "tool_choice", "parallel_tool_calls"} & body.keys())
                self.assertEqual(body.get("model"), model)
                self.assertEqual(reply.text, "Ответ")
                self.assertEqual(reply.usage["prompt_tokens"], 12)

    @patch("tenders.assistant_external.build_opener")
    def test_missing_usage_is_not_zero(self, opener):
        opener.return_value.open.return_value = self.response()
        self.assertIsNone(call_external_agent(**self.config).usage)

    @patch("tenders.assistant_external.build_opener")
    def test_http_error_and_timeout_do_not_retry_or_expose_secret(self, opener):
        for error in (HTTPError(self.config["endpoint"], 429, "limit", {}, None),
                      URLError("fixture-only"), TimeoutError("fixture-only")):
            with self.subTest(error=type(error)):
                opener.reset_mock()
                opener.return_value.open.side_effect = error
                with self.assertRaises(ExternalAgentError) as caught:
                    call_external_agent(**self.config)
                self.assertNotIn("fixture-only", str(caught.exception))
                self.assertEqual(opener.return_value.open.call_count, 1)

    @patch("tenders.assistant_external.build_opener")
    def test_reject_partial_or_tool_call_responses(self, opener):
        for choice in ({"message": {"content": "partial"}, "finish_reason": "length"},
                       {"message": {"content": "done", "tool_calls": [{"id": "1"}]}, "finish_reason": "stop"},
                       {"message": {"content": ""}, "finish_reason": "stop"}):
            with self.subTest(choice=choice):
                opener.return_value.open.return_value = self.response(choices=[choice])
                with self.assertRaises(ExternalAgentError):
                    call_external_agent(**self.config)

    @patch("tenders.assistant_external.build_opener")
    def test_reject_invalid_configuration_before_network(self, opener):
        for updates in ({"endpoint": "http://remote.example/v1/chat/completions"},
                        {"endpoint": "https://user:secret@remote.example/v1/chat/completions"},
                        {"api_key": ""}, {"timeout": 0},
                        {"messages": [{"role": "tool", "content": "old result"}]}):
            with self.subTest(updates=updates):
                with self.assertRaises(ExternalAgentError):
                    call_external_agent(**{**self.config, **updates})
        opener.assert_not_called()

    @patch("tenders.assistant_external.build_opener")
    def test_reject_invalid_and_oversize_responses(self, opener):
        opener.return_value.open.return_value = BytesIO(b"not json")
        with self.assertRaises(ExternalAgentError):
            call_external_agent(**self.config)
        opener.return_value.open.return_value = self.response()
        with self.assertRaises(ExternalAgentError):
            call_external_agent(**self.config, max_response_bytes=10)
