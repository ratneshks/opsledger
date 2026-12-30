"""Talks to the Gemini model.

Stage 1 only proves that one real tool call works. Run it by hand with:
python -m app.agent
In stage 5 this file becomes the full agent loop, called by app/main.py.
"""

import os
from pathlib import Path

from google import genai
from google.genai import errors, types

ENV_FILE = Path(__file__).resolve().parent.parent / ".env"
DEFAULT_MODEL = "gemini-3.5-flash-lite"
MODEL_TIMEOUT_MS = 12_000  # The SDK counts in milliseconds, not seconds.
MODEL_ATTEMPTS = 2  # The SDK default is 5, which could use up our time limit.

LOOKUP_ORDER_DECLARATION = types.FunctionDeclaration(
    name="lookup_order",
    description="Look up one order by its ID.",
    parameters_json_schema={
        "type": "object",
        "properties": {"order_id": {"type": "string"}},
        "required": ["order_id"],
    },
)


def load_env_file():
    """Copy the settings from .env into the environment, if .env exists."""
    if not ENV_FILE.exists():
        return  # On Render there is no .env. Settings come from its dashboard.
    for line in ENV_FILE.read_text(encoding="utf-8-sig").splitlines():
        name, equals_sign, value = line.partition("=")
        name = name.strip()
        value = value.strip().strip("\"'")
        if name.startswith("#") or not equals_sign or not value:
            continue  # Skip comments and blank settings, so defaults still work.
        os.environ.setdefault(name, value)


def create_client():
    """Create the Gemini client with a short timeout and few retries."""
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY is missing. Add it to the .env file.")
    http_options = types.HttpOptions(
        timeout=MODEL_TIMEOUT_MS,
        retry_options=types.HttpRetryOptions(attempts=MODEL_ATTEMPTS),
    )
    return genai.Client(api_key=api_key, http_options=http_options)


def build_config():
    """Tell the model which tools exist and how hard to think."""
    return types.GenerateContentConfig(
        tools=[types.Tool(function_declarations=[LOOKUP_ORDER_DECLARATION])],
        # Our own code must decide what runs, never the SDK.
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        thinking_config=types.ThinkingConfig(thinking_level=types.ThinkingLevel.MEDIUM),
    )


def sample_lookup_order(order_id):
    """Return made-up data. The real database arrives in stage 2."""
    return {"order_id": order_id, "item": "Desk lamp", "status": "delivered"}


def build_tool_result(function_call):
    """Run the sample tool and pack its result for the model."""
    order = sample_lookup_order(function_call.args["order_id"])
    # The same id and name tell the model which call this result answers.
    function_response = types.FunctionResponse(
        id=function_call.id, name=function_call.name, response=order
    )
    return types.Part(function_response=function_response)


def check_one_tool_call(client):
    """Ask one question, answer the model's tool calls, return its final text."""
    model = os.environ.get("GEMINI_MODEL", DEFAULT_MODEL)
    config = build_config()
    question = types.Part(text="What is the status of order ORD-1001?")
    history = [types.Content(role="user", parts=[question])]

    first_reply = client.models.generate_content(
        model=model, contents=history, config=config
    )
    if not first_reply.function_calls:
        raise RuntimeError("The model answered without calling the tool.")
    for function_call in first_reply.function_calls:
        print("Model asked for:", function_call.name, function_call.args)

    # Keep the model's whole message. It carries a thought signature Gemini needs back.
    history.append(first_reply.candidates[0].content)
    tool_results = [build_tool_result(call) for call in first_reply.function_calls]
    history.append(types.Content(role="user", parts=tool_results))

    final_reply = client.models.generate_content(
        model=model, contents=history, config=config
    )
    return final_reply.text


def main():
    """Run the stage 1 check and print what happened."""
    load_env_file()
    try:
        print("Final answer:", check_one_tool_call(create_client()))
    except errors.APIError as error:
        raise SystemExit(f"Gemini returned an error: {error.code} {error.message}")
    except RuntimeError as error:
        raise SystemExit(str(error))


if __name__ == "__main__":
    main()
