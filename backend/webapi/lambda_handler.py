"""AWS Lambda entry point: the web API behind an API Gateway HTTP API.

Handler: ``webapi.lambda_handler.handler``. The deploy bundle has ``webapi`` and
the ``cluster`` data layer at its root.
"""

from __future__ import annotations

from apig_wsgi import make_lambda_handler

from webapi import create_app

handler = make_lambda_handler(create_app(), binary_support=True)
