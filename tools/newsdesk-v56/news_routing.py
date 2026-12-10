"""Editorial model priorities across providers."""

from news_gemini import FLASH_FALLBACK, MODEL, PRIMARY_TEXT_MODEL
from news_inference import GROQ_QWEN, OPENROUTER_GEMMA, OPENROUTER_SUPER, OPENROUTER_ULTRA


TEXT_MODELS = (
    ("google", PRIMARY_TEXT_MODEL),
    ("groq", GROQ_QWEN),
    ("openrouter", OPENROUTER_ULTRA),
    ("google", MODEL),
    ("openrouter", OPENROUTER_SUPER),
    ("google", "gemini-3.1-flash-lite"),
    ("google", FLASH_FALLBACK),
    ("openrouter", OPENROUTER_GEMMA),
    ("google", "gemma-4-26b-a4b-it"),
    ("cloudflare", "@cf/google/gemma-4-26b-a4b-it"),
    ("cloudflare", "@cf/zai-org/glm-4.7-flash"),
    ("cloudflare", "@cf/openai/gpt-oss-120b"),
)

VISION_MODELS = (
    ("google", PRIMARY_TEXT_MODEL),
    ("google", MODEL),
    ("openrouter", OPENROUTER_GEMMA),
    ("groq", GROQ_QWEN),
    ("openrouter", OPENROUTER_SUPER),
    ("google", "gemini-3.1-flash-lite"),
    ("google", FLASH_FALLBACK),
    ("google", "gemma-4-26b-a4b-it"),
)


def ranked_inference(gemini, chat, cloudflare, messages, tokens, limit, stage, *, images=()):
    models = VISION_MODELS if images else TEXT_MODELS
    for provider, model in models:
        if provider == "google":
            result = gemini.call(messages, tokens, limit, stage, images, models=(model,))
        elif provider == "cloudflare":
            result = cloudflare.call(messages, tokens, limit, stage, models=(model,))
        else:
            result = chat.call(provider, model, messages, tokens, limit, stage, images=images)
        if result is not None:
            return result
    return None
