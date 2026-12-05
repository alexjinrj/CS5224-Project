import json
from pathlib import Path
import aws_cdk as cdk
from aws_cdk.assertions import Template
from infra.backend_config import BackendConfig
from infra.backend_data_stack import BackendDataStack
from infra.backend_operations_stack import BackendOperationsStack


def test_operator_tasks_keep_import_and_migration_credentials_separate_and_decryptable():
    app = cdk.App()
    env = cdk.Environment(account="825990809862", region="ap-southeast-1")
    config = BackendConfig.from_dict(json.loads((Path(__file__).parents[1] / "fixtures/backend-runtime.json").read_text()))
    data = BackendDataStack(app, "BackendDataStack", config=config, env=env)
    ops = BackendOperationsStack(app, "BackendOperationsStack", data=data, config=config, env=env)
    app.synth()
    template = Template.from_stack(ops)
    tasks = list(template.find_resources("AWS::ECS::TaskDefinition").values())
    assert len(tasks) == 4
    for task in tasks:
        container = task["Properties"]["ContainerDefinitions"][0]
        names = {v["Name"] for v in container["Secrets"]}
        if container["Name"] == "PublicImport":
            assert names == {"SPIP_PUBLIC_DB_CREDENTIALS"}
        elif container["Name"] == "Membership":
            assert names == {"SPIP_TENANT_DB_CREDENTIALS"}
            assert container["EntryPoint"] == ["python", "/opt/spip-cloud/operations.py", "membership"]
            assert container["Command"] == ["--help"]
        elif container["Name"] == "TenantErasure":
            assert names == {"SPIP_TENANT_DB_CREDENTIALS"}
            assert container["EntryPoint"] == ["python", "/opt/spip-cloud/operations.py", "erase-tenant"]
            assert container["Command"] == ["--help"]
            assert "SPIP_TENANT_DATA_BUCKET" in {v["Name"] for v in container["Environment"]}
        else:
            assert container["Name"] == "Migration"
            assert names == {"SPIP_PUBLIC_DB_CREDENTIALS", "SPIP_TENANT_DB_CREDENTIALS"}
        assert "SPIP_ADMIN_CREDENTIALS" not in names
    policies = template.find_resources("AWS::IAM::Policy")
    assert len(policies) == 5  # four execution roles + the erasure task role
    erasure = []
    for policy in policies.values():
        statements = policy["Properties"]["PolicyDocument"]["Statement"]
        if any(str(v["Action"]).startswith("s3:") or "s3:" in str(v["Action"]) for v in statements):
            erasure.append(statements)
            continue
        decrypt = [v for v in statements if v["Action"] == "kms:Decrypt"]
        assert len(decrypt) == 1 and decrypt[0]["Resource"] != "*"
    # The erasure role lists and deletes versions only under tenants/ and cannot read or decrypt.
    [statements] = erasure
    actions = {a for v in statements for a in ([v["Action"]] if isinstance(v["Action"], str) else v["Action"])}
    assert actions == {"s3:ListBucketVersions", "s3:DeleteObject", "s3:DeleteObjectVersion"}
    listing = next(v for v in statements if v["Action"] == "s3:ListBucketVersions")
    assert listing["Condition"] == {"StringLike": {"s3:prefix": ["tenants/*"]}}
    delete = next(v for v in statements if v is not listing)
    assert "/tenants/*" in json.dumps(delete["Resource"])
    template.resource_count_is("AWS::ECS::Service", 0)
