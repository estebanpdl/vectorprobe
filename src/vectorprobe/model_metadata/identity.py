"""Compare literal model identifiers, including vendor-qualified gateway IDs."""

_PROVIDER_NAMES = {"google": "gemini", "mistralai": "mistral", "x-ai": "xai"}


def model_identity(provider, model):
    provider, model = provider.casefold(), model.strip().casefold()
    if provider == "openrouter" and "/" in model:
        provider, model = model.split("/", 1)
    return _PROVIDER_NAMES.get(provider, provider), model


def _comparable(provider, model):
    if not isinstance(provider, str) or not isinstance(model, str):
        return None
    provider = provider.strip()
    if provider.casefold() == "openrouter" and "/" not in model:
        return None
    identity = model_identity(provider, model)
    return identity if all(identity) and "unknown" not in identity else None


def drafting_model_matches(provenance, provider, requested, returned, version):
    """Keep the study assignment and the independent receipt evidence distinct."""
    draft = _comparable(provenance.get("provider"), provenance.get("model"))
    target = _comparable(provider, requested)
    observed = _comparable(provider, returned)
    requested_match = draft == target if draft and target else None
    returned_match = draft == observed if draft and observed else None
    # A matching full model ID can appear in a version field. An opaque build
    # string alone cannot establish a different model.
    if draft and _comparable(provider, version) == draft:
        returned_match = True
    return requested_match, returned_match
