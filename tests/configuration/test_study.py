import hashlib
from dataclasses import asdict

from vectorprobe.configuration.schema import StudyError
from tests.support import BASE, EXAMPLE, ROW, StudyCase
from tests.support.reasoning import study_text


class StudyTests(StudyCase):
    def test_condition_generation_inherits_each_key_and_leaves_other_arms_and_models_alone(self):
        spec = BASE.replace('["gpt-6-luna"]', '["gpt-6-luna", "gpt-6.1-terra"]') + ROW + """
[run]
reasoning=[false,true]
[defaults.generation]
max_output_tokens=12
top_p=0.9
[providers.openai.generation]
max_output_tokens=24
[providers.openai.model_settings.gpt-6-luna.generation]
max_output_tokens=48
[providers.openai.model_settings.gpt-6-luna.reasoning_off]
max_output_tokens=96
reasoning_effort="none"
"""
        lunar, terra = self.study(spec).targets
        self.assertEqual(lunar.generation_for(False), {"top_p": 0.9, "max_output_tokens": 96, "reasoning_effort": "none"})
        self.assertEqual(lunar.generation_for(True), {"top_p": 0.9, "max_output_tokens": 48})
        self.assertEqual(lunar.generation_for(None), lunar.generation)
        self.assertEqual(terra.generation_for(False), {"top_p": 0.9, "max_output_tokens": 24})

    def test_condition_settings_reject_conflicting_controls_types_and_unknown_keys(self):
        cases = [
            ("mistral", "mistral-small-2603", "off", 'reasoning_effort="high"'),
            ("openai", "gpt-6-luna", "on", 'reasoning_effort="none"'),
            ("mistral", "mistral-small-2603", "on", 'reasoning_effort="low"'),
            ("gemini", "gemini-4-argon", "off", 'thinking_level="minimal"'),
            ("gemini", "gemini-2.5-flash", "off", "thinking_budget=-1"),
            ("gemini", "gemini-2.5-flash", "on", "thinking_budget=0"),
            ("anthropic", "claude-haiku-4-5", "off", "thinking_budget=0"),
            ("openrouter", "example/model", "on", 'route="alternate"'),
            ("openai", "gpt-6-luna", "on", "max_output_tokens=true"),
        ]
        for provider, model, arm, field in cases:
            with self.subTest(field=field, arm=arm):
                section = f'[providers.{provider}.model_settings."{model}".reasoning_{arm}]'
                with self.assertRaisesRegex(StudyError, f"reasoning_{arm}"):
                    self.study(study_text(provider, model, [False, True], section + "\n" + field))

    def test_published_paired_example(self):
        study = self.study(EXAMPLE.read_text("utf-8"))
        self.assertEqual(study.search, (False, True))
        self.assertEqual(study.repetitions, 2)
        self.assertEqual(study.key, "default")
        self.assertEqual(study.targets[0].generation, {})
        self.assertEqual(study.targets[1].generation, {"temperature": 1.0})
        self.assertEqual(study.queries[1].language, "es")
        self.assertEqual(study.output, self.root / "results")

    def test_search_defaults_and_explicit_on(self):
        for run in ("", "[run]\n", "[run]\nrepetitions=2\n"):
            with self.subTest(run=run):
                self.assertEqual(self.study(BASE + ROW + run).search, (False,))
        self.assertEqual(self.study(BASE + ROW + "[run]\nweb_search=[true]").search, (True,))

    def test_resolution_and_policy_defaults(self):
        spec = BASE + ROW + """
[defaults.generation]
max_output_tokens=55
temperature=1
[providers.openai.generation]
temperature=0.5
[providers.openai.model_settings.gpt-6-luna.generation]
temperature=0
reasoning_effort="none"
[providers.openai.limits]
requests_per_minute=12
[budget]
max_usd="2.75"
price_catalog="prices.json"
"""
        study = self.study(spec)
        self.assertEqual(study.targets[0].generation, {"temperature": 0.0, "max_output_tokens": 55, "reasoning_effort": "none"})
        self.assertEqual((study.targets[0].requests_per_minute, study.targets[0].max_in_flight), (12, 1))
        self.assertEqual(asdict(study.operations), {"max_in_flight": 4, "max_attempts": 3,
                                                   "request_timeout_seconds": None, "retry_window_seconds": 180})
        self.assertEqual(study.budget.price_catalog, self.root / "prices.json")
        self.assertEqual(study.budget.max_usd, "2.75")
        self.assertEqual(self.study(BASE + ROW + '[budget]\nmax_usd="unlimited"').budget.max_usd, "unlimited")

    def test_anthropic_effective_bound(self):
        base = BASE.replace("providers.openai", "providers.anthropic") + ROW
        from vectorprobe.planning.planner import compile_plan
        with self.assertRaisesRegex(StudyError, "max_output_tokens"):
            compile_plan(self.study(base))
        for section in ("defaults", "providers.anthropic", "providers.anthropic.model_settings.gpt-6-luna"):
            with self.subTest(section=section):
                study = self.study(f"{base}[{section}.generation]\nmax_output_tokens=25\n")
                self.assertEqual(study.targets[0].generation["max_output_tokens"], 25)

    def test_schema_refusals(self):
        invalid = [
            (BASE.replace("= 1", "= true") + ROW, "schema_version"),
            (BASE.replace("= 1", "= 2") + ROW, "schema_version"),
            (BASE.replace("[study]", "surprise = 1\n[study]") + ROW, "unknown key"),
            (BASE.replace("languages =", "secret = 'x'\nlanguages =") + ROW, "unknown key"),
            (BASE.replace('["en", "es"]', '["en", "EN"]') + ROW, "distinct"),
            (BASE.replace('["en", "es"]', '["en_us"]') + ROW, "language tags"),
            (BASE.replace('["en", "es"]', '[]') + ROW, "nonempty"),
            (BASE.replace('["gpt-6-luna"]', '["gpt-6-luna","gpt-6-luna"]') + ROW, "distinct"),
            (BASE.replace("providers.openai", "providers.other") + ROW, "unknown key"),
            (BASE + ROW + "[run]\nweb_search=[]", "omission selects"),
            (BASE + ROW + "[run]\nweb_search=[1]", "omission selects"),
            (BASE + ROW + "[run]\nweb_search=[true,true]", "omission selects"),
            (BASE + ROW + "[run]\nrepetitions=false", "run.repetitions"),
            (BASE + ROW + "[operations]\nmax_attempts=4", "operations.max_attempts"),
            (BASE + ROW + "[providers.openai.limits]\nmax_in_flight=0", "max_in_flight"),
            (BASE + ROW + "[budget]\nmax_usd=7", "budget.max_usd"),
            (BASE + ROW + '[budget]\nmax_usd="NaN"', "budget.max_usd"),
            (BASE + ROW + "[defaults.generation]\ntop_p=nan", "top_p"),
            (BASE + ROW + "[providers.openai.generation]\ntemperature=true", "temperature"),
            (BASE + ROW + "[providers.openai.generation]\nfoo=2", "unknown key"),
            (BASE + ROW + "[providers.openai.model_settings.unknown]\n", "unknown key"),
            (BASE + ROW + "[providers.openai.search]\nengine='native'", "unknown key"),
            (BASE + ROW + "[providers.openai.model_settings.gpt-6-luna]\nroute='other'", "unknown key"),
            (BASE.replace('models =', 'endpoint="https://example.net/v1/responses"\nmodels =') + ROW, "trusted"),
            (BASE.replace('models =', 'endpoint="https://api.openai.com/v1/responses?key=x"\nmodels =') + ROW, "trusted"),
            (BASE + ROW + "unexpected=true", "unknown key"),
            (BASE + ROW + 'tags="label"', "array"),
            (BASE + ROW + 'variant=3', "variant"),
            (BASE + ROW.replace('language = "en"', 'language = "fr"'), "not declared"),
            (BASE + ROW.replace("Where do leaves emerge?", "  "), "nonblank"),
            (BASE, "at least one"),
            (BASE + ROW + ROW, "duplicate query id"),
        ]
        for raw, message in invalid:
            with self.subTest(message=message, raw=raw):
                with self.assertRaisesRegex(StudyError, message):
                    self.study(raw)

    def test_adhoc_text_and_labels(self):
        prompt = "  ¿Cafe\u0301?\r\n🌳  "
        study = self.study(BASE, query=prompt, language="es")
        query = study.queries[0]
        self.assertEqual(query.text, prompt)
        self.assertEqual(query.id, "adhoc:" + hashlib.sha256(prompt.encode("utf-8")).hexdigest())
        self.assertEqual((query.language, query.narrative, query.variant, query.tags), ("es", None, None, ()))
        different = self.study(query=prompt.strip(), language="es").queries[0]
        self.assertNotEqual(query.id, different.id)

    def test_language_selection(self):
        for kwargs in ({"language": "en"}, {"query": "trial"}, {"query": "trial", "language": "de"},
                       {"query": "   ", "language": "en"}, {"runs": 0}):
            with self.subTest(kwargs=kwargs), self.assertRaises(StudyError):
                self.study(**kwargs)
        mono = BASE.replace('["en", "es"]', '["es"]')
        self.assertEqual(self.study(mono, query="uno").queries[0].language, "es")
        with self.assertRaisesRegex(StudyError, "--language"):
            self.study(mono, query="uno", language="es")

    def test_language_tag_syntax(self):
        for tag in ("zh-Hant-TW", "es-419", "de-CH-1901", "en-u-ca-gregory", "x-field", "i-default"):
            with self.subTest(tag=tag):
                cfg = BASE.replace('["en", "es"]', f'["{tag}"]')
                self.assertEqual(self.study(cfg, query="one").queries[0].language, tag)
        for tag in ("en-u", "en-x", "es--MX", "i-madeup", "en-u-ca-u-nu", "sl-rozaj-rozaj"):
            with self.subTest(tag=tag), self.assertRaisesRegex(StudyError, "language tags"):
                self.study(BASE.replace('["en", "es"]', f'["{tag}"]'), query="one")

    def test_adhoc_skips_file_io(self):
        config = BASE + '[[queries.files]]\nid="absent"\npath="absent.txt"\nlanguage="en"\n'
        self.assertEqual(self.study(config, query="one", language="en").queries[0].text, "one")
