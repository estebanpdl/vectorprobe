import json

from xai_sdk.proto import chat_pb2

from . import BASE, ROW


TRACE = "fixture notes at https://trace.example/only"


def study_text(provider, model, reasoning=None, extra=""):
    base = BASE.replace("providers.openai", "providers." + provider).replace("gpt-6-luna", model)
    assignment = "" if reasoning is None else "reasoning=" + json.dumps(reasoning) + "\n"
    return base + ROW + "\n[run]\n" + assignment + extra


def body_for(provider, model):
    if provider in ("openai", "openrouter"):
        part = {"type": "reasoning_text", "text": TRACE}
        return {"status": "incomplete", "model": model, "incomplete_details": {"reason": "max_output_tokens"},
                "output": [{"type": "reasoning", "summary": [{"type": "summary_text", "text": TRACE}],
                            "content": [part] if provider == "openrouter" else [], "encrypted_content": "opaque"}],
                "usage": {"input_tokens": 10, "output_tokens": 7, "output_tokens_details": {"reasoning_tokens": 7}}}
    if provider == "gemini":
        return {"candidates": [{"finishReason": "MAX_TOKENS", "content": {"parts": [
            {"text": TRACE, "thought": True, "thoughtSignature": "b3BhcXVl"}]}}],
                "usageMetadata": {"thoughtsTokenCount": 7}}
    if provider == "anthropic":
        return {"type": "message", "model": model, "stop_reason": "max_tokens",
                "content": [{"type": "thinking", "thinking": TRACE, "signature": "opaque-signature"}],
                "usage": {"output_tokens": 7, "output_tokens_details": {"thinking_tokens": 7}}}
    if provider == "mistral":
        return {"outputs": [{"type": "message.output", "role": "assistant", "model": model,
                             "finish_reason": "length", "content": [{"type": "thinking", "thinking": [
                                 {"type": "text", "text": TRACE}]}]}], "usage": {"completion_tokens": 7}}
    return chat_pb2.GetChatCompletionResponse(model=model, outputs=[{"finish_reason": "REASON_MAX_LEN",
        "message": {"role": "ROLE_ASSISTANT", "reasoning_content": TRACE, "encrypted_content": b"opaque"}}],
        usage={"reasoning_tokens": 7})
