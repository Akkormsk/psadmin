"""Offline native cache-policy check for the actual isolated TEST profile.
No model call, no synthetic dialogue, no secrets or prompt text printed.
Run in pinned Hermes with --network none before Gateway activation.
"""
import json
from pathlib import Path
from types import SimpleNamespace

from hermes_cli.config import (
    get_compatible_custom_providers, get_custom_provider_model_capability,
    load_config_readonly,
)
from agent.agent_runtime_helpers import anthropic_prompt_cache_policy
from agent.prompt_caching import _apply_cache_marker

MODEL = "anthropic/claude-haiku-5-5"
URL = "https://api.timeweb.ai/v1"


def main():
    raw = json.loads(Path("/profile/config.yaml").read_text())
    assert raw["model"]["default"] == MODEL
    assert raw["model"]["api_mode"] == "chat_completions"
    assert raw["tools"]["tool_search"]["listing"] == "auto"
    assert raw["auxiliary"]["background_review"]["enabled"] is False
    config = load_config_readonly()
    entries = get_compatible_custom_providers(config)
    assert get_custom_provider_model_capability(
        model=MODEL, base_url=URL, capability="prompt_caching",
        custom_providers=entries, config=config,
    ) is True, "Native provider/model capability did not resolve"
    agent = SimpleNamespace(provider="custom", base_url=URL,
                            api_mode="chat_completions", model=MODEL,
                            _custom_providers=entries)
    assert anthropic_prompt_cache_policy(agent) == (True, False), "Native cache policy did not enable the OpenAI wire layout"
    # Native helper must produce Timeweb's documented content-part marker.
    # A local message object, NOT a model request or a simulated conversation.
    message = {"role": "system", "content": "offline cache-policy check"}
    _apply_cache_marker(message, {"type": "ephemeral"}, native_anthropic=False)
    assert any(part.get("cache_control") == {"type": "ephemeral"}
               for part in message["content"] if isinstance(part, dict)), "Expected content-part cache marker missing"
    print("PASS: native Claude cache policy and content-part marker; no inference")


if __name__ == "__main__":
    main()
