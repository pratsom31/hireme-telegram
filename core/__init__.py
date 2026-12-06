"""Shared engine of the HireMe Telegram bot.

watch -> filter -> remember -> score -> deliver

    config    env vars, .env loading, JSON config files, secret redaction
    memory    dedupe memory + small key/value store, persisted as JSON
    telegram  send messages / files / buttons, read replies
    llm       one function to call any LLM provider (Groq by default)
    http      polite HTTP GET with browser impersonation when available
"""
