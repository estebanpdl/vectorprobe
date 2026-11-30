from vectorprobe.providers.capabilities import LEGACY_OPENAI
from . import BASE, ROW


URL = "https://example.org/a?q=%2F&v=2#fragment"
REDIRECT = "https://vertexaisearch.cloud.google.com/grounding-api-redirect/Ab%2Fc?x=1"
MODELS = {"openai": "gpt-6-luna", "anthropic": "claude-haiku-4-5-20251001", "gemini": "gemini-3.5-flash-lite"}


def openai_response():
    cite = {"type": "url_citation", "url": URL, "title": "Tree study", "start_index": 0, "end_index": 5}
    return {"status": "completed", "output": [
        {"type": "web_search_call", "status": "completed", "action": {"type": "search", "query": "trees",
         "sources": [{"url": URL, "type": "url"}, {"url": URL, "title": "second result"}]}},
        {"type": "message", "content": [
            {"type": "output_text", "text": f"See ({URL}).", "annotations": [cite, cite]},
            {"type": "output_text", "text": f" Also {URL}", "annotations": [cite]}]},
        {"type": "web_search_call", "status": "completed", "action": {"type": "open_page", "url": URL}},
    ]}


def anthropic_response():
    cite = {"type": "web_search_result_location", "url": URL, "title": "Tree study", "cited_text": "Daylight",
            "encrypted_index": "fixture-index"}
    return {"id": "message-id", "model": MODELS["anthropic"], "type": "message", "stop_reason": "end_turn",
            "usage": {"server_tool_use": {"web_search_requests": 2}}, "content": [
                {"type": "server_tool_use", "id": "s1", "name": "web_search", "input": {"query": "trees"}},
                {"type": "web_search_tool_result", "tool_use_id": "s1", "content": [
                    {"type": "web_search_result", "url": URL, "title": "Archive"}]},
                {"type": "text", "text": f"See {URL}", "citations": [cite, cite]},
                {"type": "server_tool_use", "id": "s2", "name": "web_search", "input": {"query": "buds"}},
                {"type": "web_search_tool_result", "tool_use_id": "s2", "citations": [cite], "content": {
                    "type": "web_search_tool_result_error", "error_code": "max_uses_exceeded"}},
            ]}


def gemini_response():
    return {"modelVersion": "fixture-revision", "responseId": "fixture-answer", "candidates": [
        {"finishReason": "STOP", "content": {"parts": [{"text": f"Read {URL}"}]}, "groundingMetadata": {
            "webSearchQueries": ["trees", "trees"], "groundingChunks": [
                {"web": {"uri": REDIRECT, "title": "Trees"}}, {"web": {"uri": REDIRECT, "title": "Buds"}}],
            "groundingSupports": [{"segment": {"startIndex": 1, "endIndex": 5, "text": "Read"},
                                   "groundingChunkIndices": [1, 0, 1, 9]}]}},
        {"content": {"parts": [{"text": f"Also {URL}"}]}, "citationMetadata": {
            "citationSources": [{"uri": REDIRECT, "startIndex": 0, "endIndex": 2}]},
         "groundingMetadata": {"webSearchQueries": ["buds"], "groundingChunks": [{"web": {"uri": REDIRECT}}]}},
    ], "usageMetadata": {"totalTokenCount": 21}}


def previous_mapping(request):
    if request["provider"] == "openai":
        return {"adapter": LEGACY_OPENAI, "operation": "responses.create",
                "wire": {"model": request["model"], "input": request["prompt"]}}
    return {"adapter": "unimplemented/1", "operation": None, "wire": None}


DEFINITIONS = '''
[search_locations.colombia]
country="co"
[search_locations.city]
country="CO"
region="Antioquia"
city="Medellín"
timezone="America/Bogota"
'''
CITY = {"country": "CO", "region": "Antioquia", "city": "Medellín", "timezone": "America/Bogota"}
SELECT = 'search_location=["none","colombia","city"]\n'
MATRIX = BASE + ROW + "[run]\nweb_search=[false,true]\n"


def configured(provider, model, selection="", definitions=DEFINITIONS):
    return (MATRIX.replace("providers.openai", "providers." + provider).replace("gpt-6-luna", model)
            + selection + definitions)
