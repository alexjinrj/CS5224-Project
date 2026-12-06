from pathlib import Path
import json
import re

import pytest

from infra.backend_config import expand_environment, load_config_file

INFRA = Path(__file__).resolve().parents[2]
ENV = {
    "SPIP_AWS_ACCOUNT_ID": "123456789012",
    "SPIP_FRONTEND_ORIGIN": "https://example.cloudfront.net",
    "SPIP_COGNITO_USER_POOL_ID": "ap-southeast-1_Example",
    "SPIP_COGNITO_CLIENT_ID": "exampleclient",
}


def test_placeholders_expand_in_nested_strings_only():
    data = {"a": ["${SPIP_FRONTEND_ORIGIN}"], "b": "x/${SPIP_AWS_ACCOUNT_ID}/y", "n": 3, "t": True}
    assert expand_environment(data, ENV) == {
        "a": ["https://example.cloudfront.net"], "b": "x/123456789012/y", "n": 3, "t": True}


def test_missing_or_empty_variable_fails_instead_of_deploying_blank_values():
    with pytest.raises(ValueError, match="SPIP_AWS_ACCOUNT_ID"):
        expand_environment("${SPIP_AWS_ACCOUNT_ID}", {})
    with pytest.raises(ValueError, match="SPIP_AWS_ACCOUNT_ID"):
        expand_environment("${SPIP_AWS_ACCOUNT_ID}", {"SPIP_AWS_ACCOUNT_ID": ""})


def test_tracked_sandbox_config_needs_only_documented_variables():
    text = (INFRA / "backend.sandbox.json").read_text()
    documented = set(re.findall(r"^([A-Z][A-Z0-9_]*)=", (INFRA.parent / ".env.example").read_text(), re.M))
    assert set(re.findall(r"\$\{([A-Z][A-Z0-9_]*)\}", text)) <= documented
    assert not re.search(r"\b\d{12}\b", text)  # no literal account ID
    config = load_config_file(INFRA / "backend.sandbox.json", ENV)
    assert config.api_image.startswith("123456789012.dkr.ecr.ap-southeast-1.amazonaws.com/spip-backend@sha256:")
    assert config.allowed_origins == ("https://example.cloudfront.net",)
    assert config.jwt_issuer.endswith("/ap-southeast-1_Example")
    assert json.loads(text)["api_image"].split("@")[1] == config.api_image.split("@")[1]
