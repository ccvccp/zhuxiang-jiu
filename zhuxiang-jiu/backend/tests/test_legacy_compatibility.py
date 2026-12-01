import importlib

import pytest


@pytest.mark.parametrize(
    "module_name",
    [
        "routes.hive_routes",
        "routes.bugfix_routes",
        "routes.document_parser_routes",
        "routes.pgops_routes",
        "services.hive_client",
        "services.vectordb_agent_scheduler",
    ],
)
def test_legacy_modules_import(module_name):
    assert importlib.import_module(module_name)
