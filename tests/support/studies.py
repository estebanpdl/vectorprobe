from . import BASE, ROW


PAIRED = BASE + ROW + """
[run]
web_search=[false,true]
[defaults.generation]
max_output_tokens=128
[providers.anthropic]
models=["claude-haiku-4-5-20251001"]
[providers.anthropic.search]
max_uses=3
[providers.anthropic.model_settings.claude-haiku-4-5-20251001.search]
max_uses=1
[providers.gemini]
models=["gemini-3.5-flash-lite"]
"""
LIVE = PAIRED.replace("[run]", '[run]\ntransport="direct"') + "[operations]\nmax_attempts=1\n"
MATRIX = '''schema_version=1
[study]
id="route-pair"
languages=["en"]
[output]
directory="observations"
[defaults.generation]
max_output_tokens=48
[run]
web_search=[false,true]
transport="direct"
[operations]
max_attempts=1
max_in_flight=1
[providers.xai]
models=["grok-4.3"]
[providers.xai.generation]
reasoning_effort="none"
[providers.mistral]
models=["mistral-small-2603"]
[providers.openrouter]
models=["mistralai/mistral-small-2603"]
[providers.openrouter.model_settings."mistralai/mistral-small-2603"]
route="mistral/zdr"
''' + ROW
CONFIG = BASE + ROW + '[defaults.generation]\nmax_output_tokens=128\n[run]\ntransport="direct"\n'
