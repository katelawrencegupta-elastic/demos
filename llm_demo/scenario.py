"""The fictional company and the numbers shared by the data generator and the trigger script."""
COMPANY = "Aurora Outfitters"

# --- Amazon Bedrock -------------------------------------------------------------------
BEDROCK_ACCOUNT = "492018340051"
BEDROCK_REGION = "us-east-1"
BEDROCK_MODELS = {
    # model id: (share of traffic, input tokens (lo, hi), output tokens (lo, hi), latency ms (lo, hi))
    "us.anthropic.claude-haiku-4-5-20251001-v1:0": (0.60, (500, 1600), (120, 420), (700, 1800)),
    "us.anthropic.claude-sonnet-4-5-20250929-v1:0": (0.40, (900, 3200), (250, 900), (1600, 4200)),
}
# Image models: metrics only (output_image_count), shown on the "Output: Generated images" panels.
# model id: (share of the hourly image-generation volume, latency ms (lo, hi))
BEDROCK_IMAGE_MODELS = {
    "amazon.nova-canvas-v1:0": (0.65, (4500, 9000)),
    "amazon.titan-image-generator-v2:0": (0.35, (3500, 7500)),
}
# Streaming (InvokeModelWithResponseStream) share of extra traffic, logged with first-byte + total latency.
# model id: (fraction of the first-byte latency relative to total latency (lo, hi))
BEDROCK_STREAM_TTFB = {
    "us.anthropic.claude-haiku-4-5-20251001-v1:0": (0.18, 0.32),
    "us.anthropic.claude-sonnet-4-5-20250929-v1:0": (0.30, 0.48),
}
# role -> (guardrail id, enforcing?)
BEDROCK_CALLERS = {
    "aurora-support-assistant": ("gr-support-prod", True),
    "aurora-returns-bot": ("gr-support-prod", True),
    "aurora-hr-pilot": ("gr-hr-pilot", False),  # detect-only: never blocks (the compliance gap)
}
CALLER_WEIGHTS = {"aurora-support-assistant": 0.62, "aurora-returns-bot": 0.28, "aurora-hr-pilot": 0.10}

# --- OpenAI ---------------------------------------------------------------------------
OPENAI_PROJECTS = {
    "proj_aurora_support": "Aurora Support",
    "proj_aurora_marketing": "Aurora Marketing",
}
# (project, rate-limit model name, usage snapshot name): TPM limit
OPENAI_LIMITS = {
    ("proj_aurora_support", "gpt-4o-mini", "gpt-4o-mini-2024-07-18"): 2_000_000,
    ("proj_aurora_support", "gpt-4o", "gpt-4o-2024-08-06"): 600_000,
    ("proj_aurora_marketing", "gpt-4o", "gpt-4o-2024-08-06"): 400_000,   # <- the one that gets close to throttling
}

# --- Anthropic API (anthropic_metrics) -------------------------------------------------
ANTHROPIC_WORKSPACES = {
    "wrkspc_aurora_support_prod": "Support (prod)",
    "wrkspc_aurora_support_staging": "Support (staging)",
    "wrkspc_aurora_data_science": "Data science",
}
# model id: (display name used in cost descriptions, $/MTok input, $/MTok output)
ANTHROPIC_MODELS = {
    "claude-sonnet-4-5-20250929": ("Claude Sonnet 4.5", 3.0, 15.0),
    "claude-haiku-4-5-20251001": ("Claude Haiku 4.5", 1.0, 5.0),
    "claude-opus-4-5-20251101": ("Claude Opus 4.5", 5.0, 25.0),
}
# monthly budget used by the demo alert (cents). Alert fires at 80% of $1,000.
MONTHLY_BUDGET_CENTS = 100_000
BUDGET_ALERT_FRACTION = 0.8
