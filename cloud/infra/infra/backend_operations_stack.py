"""Unstarted migration/import/membership/erasure tasks; runtime services receive none of these secrets."""
from aws_cdk import CfnOutput, Stack, RemovalPolicy, aws_ecs as ecs, aws_ecr as ecr, aws_iam as iam, aws_logs as logs
from cdk_nag import NagSuppressions
from constructs import Construct
from .backend_data_stack import BackendDataStack
from .backend_config import BackendConfig


class BackendOperationsStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, *, data: BackendDataStack,
                 config: BackendConfig, **kwargs):
        super().__init__(scope, construct_id, **kwargs)
        config.validate_runtime()
        repository = ecr.Repository.from_repository_name(self, "Images", "spip-backend")
        digest = config.api_image.split("@")[1]
        entry = {"Membership": ["membership"], "TenantErasure": ["erase-tenant"]}
        for label, command, credentials in [
            ("Migration", ["migrate"], {"PUBLIC": "public_migrator", "TENANT": "tenant_migrator"}),
            ("PublicImport", ["import-baseline", "--dry-run"], {"PUBLIC": "public_writer"}),
            ("Membership", ["--help"], {"TENANT": "tenant_migrator"}),
            ("TenantErasure", ["--help"], {"TENANT": "tenant_migrator"}),
        ]:
            task = ecs.FargateTaskDefinition(self, label + "Task", cpu=512, memory_limit_mib=1024)
            environment = {"SPIP_DB_HOST": data.database.db_instance_endpoint_address,
                           "PGSSLROOTCERT": "/opt/spip-cloud/rds-ca.pem"}
            if label == "TenantErasure":
                environment["SPIP_TENANT_DATA_BUCKET"] = data.tenant_bucket.bucket_name
                self._grant_erasure(task.task_role, data.tenant_bucket.bucket_arn)
            # Execution-role grants live in this stack: avoid reverse stack references.
            from aws_cdk import aws_secretsmanager as sm, aws_kms as kms
            key = kms.Key.from_key_arn(self, label + "Key", data.key.key_arn)
            secrets = {}
            for name, role in credentials.items():
                secret = sm.Secret.from_secret_attributes(self, label + role,
                    secret_complete_arn=data.credentials[role].secret_arn, encryption_key=key)
                secrets[f"SPIP_{name}_DB_CREDENTIALS"] = ecs.Secret.from_secrets_manager(secret)
            task.add_container(label, image=ecs.ContainerImage.from_ecr_repository(repository, tag=digest),
                entry_point=["python", "/opt/spip-cloud/operations.py"] + entry.get(label, []), command=command,
                environment=environment, secrets=secrets,
                logging=ecs.LogDrivers.aws_logs(stream_prefix=label,
                    log_group=logs.LogGroup(self, label + "Log", retention=logs.RetentionDays.ONE_MONTH, removal_policy=RemovalPolicy.RETAIN)))
            key.grant_decrypt(task.execution_role)
            NagSuppressions.add_resource_suppressions(task, [{'id':'AwsSolutions-ECS2','reason':'Only database hostname and CA path are environment variables; migration credentials use ECS Secrets Manager injection.'}])
            NagSuppressions.add_resource_suppressions(task.execution_role, [{'id':'AwsSolutions-IAM5','appliesTo':['Resource::*'],'reason':'ECR GetAuthorizationToken requires a wildcard resource; image pulls and secret reads are scoped to the reviewed repository and role credentials.'}], apply_to_children=True)
            CfnOutput(self, label + "TaskDefinitionArn", value=task.task_definition_arn)

    def _grant_erasure(self, role, bucket_arn):
        """Version listing and permanent deletion, confined to the tenants/ prefix.

        Deleting needs no KMS decrypt, so the erasure role cannot read objects.
        """
        role.add_to_principal_policy(iam.PolicyStatement(
            actions=["s3:ListBucketVersions"], resources=[bucket_arn],
            conditions={"StringLike": {"s3:prefix": ["tenants/*"]}}))
        role.add_to_principal_policy(iam.PolicyStatement(
            actions=["s3:DeleteObject", "s3:DeleteObjectVersion"], resources=[bucket_arn + "/tenants/*"]))
        NagSuppressions.add_resource_suppressions(role, [{'id': 'AwsSolutions-IAM5', 'reason': 'Operator erasure deletes object versions only under tenants/*; the tenant ID is validated by the command and the role has no read access.'}], apply_to_children=True)
