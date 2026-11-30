import json
import os
import platform


def handler(event, context):
    """Return a greeting so the deploy spike can be verified end to end."""
    body = {
        "message": "Hello from Lockmaxxing! Role-free deploy works.",
        "python": platform.python_version(),
        "region": os.environ.get("AWS_REGION"),
        "function": context.function_name if context else None,
    }
    print(json.dumps(body))
    return body
