"""Optional real-image API/worker runtime; JWT-protected routes only."""
from aws_cdk import (
    CfnOutput, CfnParameter, Duration, RemovalPolicy, Stack, Fn,
    aws_apigatewayv2 as gateway, aws_apigatewayv2_authorizers as auth,
    aws_apigatewayv2_integrations as integrations, aws_ec2 as ec2,
    aws_ecs as ecs, aws_elasticloadbalancingv2 as elb, aws_logs as logs,
    aws_cloudwatch_actions as alarm_actions,
    aws_cloudwatch as cloudwatch, aws_applicationautoscaling as scaling,
    aws_kms as kms, aws_s3 as s3, aws_secretsmanager as sm, aws_sqs as sqs, aws_ecr as ecr,
)
from constructs import Construct
from cdk_nag import NagSuppressions
from .backend_config import BackendConfig
from .backend_data_stack import BackendDataStack


class BackendRuntimeStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, *, data: BackendDataStack,
                 config: BackendConfig, **kwargs):
        config.validate_runtime()
        super().__init__(scope, construct_id, **kwargs)
        image_digests = {
            name: CfnParameter(self, name.title() + "ImageDigest", type="String",
                default=image.split("@")[1], allowed_pattern=r"sha256:[a-f0-9]{64}",
                description="Immutable application image; retain the previous value on infrastructure updates.")
            for name, image in [("api", config.api_image), ("worker", config.worker_image)]
        }
        api_sg = ec2.SecurityGroup.from_security_group_id(
            self, "ApiIngressTarget", data.api_sg.security_group_id
        )
        # Import grant targets into this stack so IAM grants cannot create
        # reverse dependencies from retained data resources to runtime roles.
        key = kms.Key.from_key_arn(self, "DataKeyRef", data.key.key_arn)
        public_bucket = s3.Bucket.from_bucket_attributes(
            self, "PublicBucketRef", bucket_arn=data.public_bucket.bucket_arn, encryption_key=key)
        tenant_bucket = s3.Bucket.from_bucket_attributes(
            self, "TenantBucketRef", bucket_arn=data.tenant_bucket.bucket_arn, encryption_key=key)
        queue = sqs.Queue.from_queue_attributes(
            self, "QueueRef", queue_arn=data.queue.queue_arn, queue_url=data.queue.queue_url, key_arn=key.key_arn)
        dlq = data.dlq
        if config.import_queue_name:
            queue = sqs.Queue.from_queue_arn(self, 'ImportQueueRef', self.format_arn(service='sqs', resource=config.import_queue_name))
            dlq = sqs.Queue.from_queue_arn(self, 'ImportDlqRef', self.format_arn(service='sqs', resource=config.import_dlq_name))
        public_secret = sm.Secret.from_secret_attributes(
            self, "PublicCredentialsRef", secret_complete_arn=data.credentials["public_reader"].secret_arn,
            encryption_key=key)
        runtime_secrets = {name: sm.Secret.from_secret_attributes(self, name+'RuntimeCredentials',
            secret_complete_arn=data.credentials[name].secret_arn, encryption_key=key) for name in ('api','worker')}
        environment = {
            "AWS_REGION": self.region, "SPIP_DB_HOST": data.database.db_instance_endpoint_address,
            "SPIP_PUBLIC_DATA_BUCKET": data.public_bucket.bucket_name,
            "SPIP_TENANT_DATA_BUCKET": data.tenant_bucket.bucket_name,
            "SPIP_IMPORT_QUEUE_URL": queue.queue_url, "SPIP_IMPORT_DLQ_URL": dlq.queue_url,
            "SPIP_RUNTIME_POSTGRES": "1",
            "SPIP_IMPORT_LEASE_SECONDS": "120",
            "SPIP_UPLOAD_URL_TTL_SECONDS": str(config.upload_url_ttl_seconds),
            "SPIP_ALLOWED_ORIGINS": ",".join(config.allowed_origins),
            "SPIP_JWT_ISSUER": config.jwt_issuer, "SPIP_JWT_AUDIENCE": ",".join(config.jwt_audience),
            "SPIP_AUTH_ENABLED": "true", "SPIP_AUTH_ISSUER": config.jwt_issuer,
            "SPIP_AUTH_CLIENT_ID": config.jwt_audience[0], "SPIP_AUTH_SCOPE": config.authorization_scopes[0],
            "SPIP_API_PREFIX": "", "SPIP_JOB_LEASE_SECONDS": str(config.job_lease_seconds),
            "PGSSLROOTCERT": "/opt/spip-cloud/rds-ca.pem",
        }
        secrets = {
            "SPIP_PUBLIC_DB_CREDENTIALS": ecs.Secret.from_secrets_manager(public_secret),
        }
        self.api_task = ecs.FargateTaskDefinition(self, "ApiTask", cpu=config.api_cpu, memory_limit_mib=config.api_memory_mib)
        self.worker_task = ecs.FargateTaskDefinition(self, "WorkerTask", cpu=config.worker_cpu, memory_limit_mib=config.worker_memory_mib)
        import re
        for name, task, image, command in [
            ("api", self.api_task, config.api_image,
             # Keep-alive outlives the ALB's 60 s idle timeout, so the balancer never
             # reuses a connection uvicorn has already closed (a classic source of 502s).
             ["python", "-m", "uvicorn", "spip.api:app", "--host", "0.0.0.0", "--port", "8000",
              "--timeout-keep-alive", "75"]),
            ("worker", self.worker_task, config.worker_image, list(config.worker_command)),
        ]:
            group = logs.LogGroup(self, f"{name}Log", encryption_key=key,
                                  retention=logs.RetentionDays.ONE_MONTH, removal_policy=RemovalPolicy.RETAIN)
            account, region, repository, digest = re.fullmatch(
                r"(\d{12})\.dkr\.ecr\.([a-z0-9-]+)\.amazonaws\.com/(.+)@(sha256:[a-f0-9]{64})", image
            ).groups()
            image_repository = ecr.Repository.from_repository_attributes(
                self, f"{name}ImageRepository", repository_name=repository,
                repository_arn=f"arn:{self.partition}:ecr:{region}:{account}:repository/{repository}")
            container_environment = dict(environment)
            container_environment["SPIP_DB_POOL_SIZE"] = str(
                config.api_db_pool_size if name == "api" else config.worker_db_pool_size)
            if name == "worker" and config.persist_uploads:
                container_environment["SPIP_PERSIST_UPLOADS"] = "1"
            container = task.add_container(
                name, image=ecs.ContainerImage.from_registry(
                    image_repository.repository_uri + "@" + image_digests[name].value_as_string),
                entry_point=["python", "/opt/spip-cloud/entrypoint.py"], command=command,
                environment=container_environment, secrets={**secrets, 'SPIP_TENANT_DB_CREDENTIALS': ecs.Secret.from_secrets_manager(runtime_secrets[name])},
                stop_timeout=Duration.seconds(120),
                logging=ecs.LogDrivers.aws_logs(stream_prefix=name, log_group=group),
            )
            image_repository.grant_pull(task.execution_role)
            if name == "api":
                container.add_port_mappings(ecs.PortMapping(container_port=8000))
        public_bucket.grant_read(self.api_task.task_role)
        key.grant_decrypt(self.api_task.execution_role)
        key.grant_decrypt(self.worker_task.execution_role)
        public_bucket.grant_read(self.worker_task.task_role)
        # Tenant-data access is granted explicitly rather than through
        # Bucket.grant_read/grant_put, because those always attach an
        # unscoped s3:ListBucket on the whole bucket. A shared task role
        # that can ListBucket without an s3:prefix condition can enumerate
        # every tenant's directory names under tenants/ (a cross-tenant
        # metadata leak), even though object reads are prefix-scoped and the
        # backend additionally enforces owns_upload_key + Postgres RLS.
        # Object Get/Put keep the exact prefixes used before; only the
        # ability to LIST across tenants is removed.
        self._grant_tenant_object_access(
            tenant_bucket, key,
            api_read=["tenants/*/uploads/*"],
            api_write=["tenants/*/uploads/*"],
            worker_read=["tenants/*/uploads/*"],
            worker_write=[],
        )
        queue.grant_send_messages(self.api_task.task_role)
        queue.grant_consume_messages(self.worker_task.task_role)
        queue.grant_send_messages(self.worker_task.task_role)
        dlq.grant_consume_messages(self.worker_task.task_role)

        self.api_service = api_service = ecs.FargateService(
            self, "ApiService", cluster=data.cluster, task_definition=self.api_task,
            desired_count=None if config.autoscaling_enabled else 1, min_healthy_percent=100, max_healthy_percent=200, assign_public_ip=True, security_groups=[api_sg],
            vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PUBLIC),
            circuit_breaker=ecs.DeploymentCircuitBreaker(rollback=True),
            health_check_grace_period=Duration.seconds(60),
        )
        self.worker_service = ecs.FargateService(
            self, "WorkerService", cluster=data.cluster, task_definition=self.worker_task,
            desired_count=None if config.autoscaling_enabled else 1, min_healthy_percent=100, max_healthy_percent=200, assign_public_ip=True, security_groups=[data.worker_sg],
            vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PUBLIC),
            circuit_breaker=ecs.DeploymentCircuitBreaker(rollback=True),
        )
        link_sg = ec2.SecurityGroup(self, "VpcLinkSecurityGroup", vpc=data.vpc)
        alb_sg = ec2.SecurityGroup(self, "AlbSecurityGroup", vpc=data.vpc)
        alb_sg.add_ingress_rule(link_sg, ec2.Port.tcp(80), "HTTP API VPC link only")
        api_sg.add_ingress_rule(alb_sg, ec2.Port.tcp(8000), "Internal ALB only")
        balancer = elb.ApplicationLoadBalancer(
            self, "InternalAlb", vpc=data.vpc, internet_facing=False, security_group=alb_sg,
            vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_ISOLATED),
        )
        access_logs = s3.Bucket(self, 'AlbAccessLogs', encryption=s3.BucketEncryption.S3_MANAGED,
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL, enforce_ssl=True, removal_policy=RemovalPolicy.RETAIN)
        balancer.log_access_logs(access_logs, 'alb')
        NagSuppressions.add_resource_suppressions(access_logs, [{'id':'AwsSolutions-S1','reason':'This is the dedicated ALB access-log destination; recursive S3 server access logging is not configured.'}])
        listener = balancer.add_listener("Http", port=80, open=False)
        target_group = listener.add_targets("Api", port=8000, targets=[api_service],
                             deregistration_delay=Duration.seconds(30),
                             health_check=elb.HealthCheck(path="/health", interval=Duration.seconds(15), healthy_threshold_count=2,
                                 # A CPU-saturated task still answers, only slowly: tolerate ~75 s so
                                 # autoscaling can add capacity instead of ECS killing the only task.
                                 unhealthy_threshold_count=5, timeout=Duration.seconds(10)))
        if config.autoscaling_enabled:
            api_capacity = api_service.auto_scale_task_count(min_capacity=config.api_min_tasks, max_capacity=config.api_max_tasks)
            api_capacity.scale_on_request_count("Requests", target_group=target_group,
                requests_per_target=config.api_requests_per_target,
                scale_out_cooldown=Duration.seconds(60), scale_in_cooldown=Duration.minutes(2))
            api_capacity.scale_on_cpu_utilization("Cpu", target_utilization_percent=config.api_cpu_target_percent,
                scale_out_cooldown=Duration.seconds(60), scale_in_cooldown=Duration.minutes(2))
            from pathlib import Path
            from aws_cdk import aws_lambda as lambda_, aws_iam as iam, aws_events as events, aws_events_targets as targets
            sampler = lambda_.Function(self, "QueueMetricSampler", runtime=lambda_.Runtime.PYTHON_3_14,
                handler="handler.handler", code=lambda_.Code.from_asset(str(Path(__file__).resolve().parents[2] / "runtime" / "scaling")),
                timeout=Duration.seconds(25), memory_size=128,
                environment={"QUEUE_URL": queue.queue_url, 'METRIC_QUEUE': 'backend-imports'})
            sampler.add_to_role_policy(iam.PolicyStatement(actions=["sqs:GetQueueAttributes"], resources=[queue.queue_arn]))
            sampler.add_to_role_policy(iam.PolicyStatement(actions=["cloudwatch:PutMetricData"], resources=["*"],
                conditions={"StringEquals": {"cloudwatch:namespace": "SPIP/Scaling"}}))
            events.Rule(self, "QueueMetricSchedule", schedule=events.Schedule.rate(Duration.minutes(1)),
                targets=[targets.LambdaFunction(sampler)])
            def queue_depth(name):
                return cloudwatch.Metric(namespace="SPIP/Scaling", metric_name=name,
                    dimensions_map={"Queue": "backend-imports"}, statistic="Maximum", period=Duration.minutes(1))
            worker_capacity = self.worker_service.auto_scale_task_count(
                min_capacity=config.worker_min_tasks, max_capacity=config.worker_max_tasks)
            # Positive changes only: a smaller backlog must never stop busy workers.
            worker_capacity.scale_on_metric("Backlog", metric=queue_depth("Visible"),
                scaling_steps=[scaling.ScalingInterval(upper=1, change=0), scaling.ScalingInterval(lower=1, upper=5, change=1), scaling.ScalingInterval(lower=5, change=3)],
                adjustment_type=scaling.AdjustmentType.CHANGE_IN_CAPACITY,
                evaluation_periods=1, datapoints_to_alarm=1, cooldown=Duration.minutes(1))
            # Conservative scale-in without touching backend code. Missing metrics do
            # not count as an empty queue; include leased and delayed work as well.
            outstanding = cloudwatch.MathExpression(expression="FILL(visible, 1) + FILL(inflight, 1) + FILL(delayed, 1)",
                period=Duration.minutes(1), using_metrics={
                    "visible": queue_depth("Visible"),
                    "inflight": queue_depth("InFlight"),
                    "delayed": queue_depth("Delayed"),
                })
            drained_action = scaling.StepScalingAction(self, "WorkerDrainedAction",
                scaling_target=worker_capacity.node.find_child("Target"),
                adjustment_type=scaling.AdjustmentType.EXACT_CAPACITY, cooldown=Duration.minutes(5))
            drained_action.add_adjustment(upper_bound=0, adjustment=config.worker_min_tasks)
            drained_alarm = cloudwatch.Alarm(self, "WorkerDrainedAlarm", metric=outstanding,
                threshold=0, comparison_operator=cloudwatch.ComparisonOperator.LESS_THAN_OR_EQUAL_TO_THRESHOLD,
                evaluation_periods=5, datapoints_to_alarm=5,
                treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING)
            drained_alarm.add_alarm_action(alarm_actions.ApplicationScalingAction(drained_action))
        link = gateway.VpcLink(self, "VpcLink", vpc=data.vpc, security_groups=[link_sg],
                               subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_ISOLATED))
        integration = integrations.HttpAlbIntegration(
            "ApiIntegration", listener, vpc_link=link,
            parameter_mapping=gateway.ParameterMapping().overwrite_path(gateway.MappingValue.request_path()),
        )
        authorizer = auth.HttpJwtAuthorizer("AccessToken", config.jwt_issuer, jwt_audience=list(config.jwt_audience))
        self.api = gateway.HttpApi(
            self, "HttpApi", cors_preflight=gateway.CorsPreflightOptions(
                allow_origins=list(config.allowed_origins),
                allow_headers=["Authorization", "Content-Type", "Idempotency-Key"],
                allow_methods=[gateway.CorsHttpMethod.GET, gateway.CorsHttpMethod.POST, gateway.CorsHttpMethod.OPTIONS],
            ),
        )
        self.api.add_routes(path="/health", methods=[gateway.HttpMethod.GET], integration=integration)
        request_log = logs.LogGroup(self, 'GatewayAccessLog', encryption_key=key, retention=logs.RetentionDays.ONE_MONTH,
            removal_policy=RemovalPolicy.RETAIN)
        self.api.default_stage.node.default_child.access_log_settings = gateway.CfnStage.AccessLogSettingsProperty(
            destination_arn=request_log.log_group_arn,
            format='{"requestId":"$context.requestId","status":"$context.status","route":"$context.routeKey","integrationError":"$context.integrationErrorMessage"}')
        for method, path in [(gateway.HttpMethod.GET, "/entities"),
                             (gateway.HttpMethod.GET, '/imports'), (gateway.HttpMethod.GET, '/imports/config'),
                             (gateway.HttpMethod.GET, '/imports/{job_id}'), (gateway.HttpMethod.POST, '/imports/s3'),
                             (gateway.HttpMethod.POST, "/uploads"),
                             (gateway.HttpMethod.GET, "/analysis/{entity_id}")]:
            self.api.add_routes(path=path, methods=[method], integration=integration,
                                authorizer=authorizer, authorization_scopes=list(config.authorization_scopes))
        # Operational visibility is independent of scaling policies.
        dashboard_name = f"spip-{self.stack_name}"
        dashboard = cloudwatch.Dashboard(self, "OperationsDashboard", dashboard_name=dashboard_name)
        CfnOutput(self, "DashboardUrl", value=f"https://{self.region}.console.aws.amazon.com/cloudwatch/home?region={self.region}#dashboards/dashboard/{dashboard_name}")
        dashboard.add_widgets(
            cloudwatch.GraphWidget(title="API requests per minute", left=[cloudwatch.Metric(namespace="AWS/ApiGateway", metric_name="Count", dimensions_map={"ApiId": self.api.api_id}, statistic="Sum", period=Duration.minutes(1))]),
            cloudwatch.GraphWidget(title="API 4xx / 5xx", left=[cloudwatch.Metric(namespace="AWS/ApiGateway", metric_name=name, dimensions_map={"ApiId": self.api.api_id}, statistic="Sum", period=Duration.minutes(1)) for name in ("4xx", "5xx")]),
            cloudwatch.GraphWidget(title="API and worker memory percent", left=[api_service.metric_memory_utilization(), self.worker_service.metric_memory_utilization()]),
            cloudwatch.GraphWidget(title="API and worker CPU", left=[api_service.metric_cpu_utilization(), self.worker_service.metric_cpu_utilization()]),
            cloudwatch.GraphWidget(title="Queue backlog and age", left=[queue.metric_approximate_number_of_messages_visible()], right=[queue.metric_approximate_age_of_oldest_message()]),
            cloudwatch.GraphWidget(title="ALB response time", left=[balancer.metric_target_response_time(statistic="p95")]),
            cloudwatch.GraphWidget(title="Database connections", left=[cloudwatch.Metric(namespace="AWS/RDS", metric_name="DatabaseConnections", dimensions_map={"DBInstanceIdentifier": data.database_identifier})]),
        )
        from aws_cdk import aws_sns as sns
        alerts = sns.Topic(self, "OperationalAlerts", display_name="SPIP operational alerts", enforce_ssl=True)
        from aws_cdk import aws_sns_subscriptions as subscriptions
        for email in config.alert_emails:
            alerts.add_subscription(subscriptions.EmailSubscription(email))
        if config.autoscaling_enabled:
            # An empty queue still emits zeros. Missing samples indicate a broken
            # scheduler, invocation, or publishing path, not an idle workload.
            missing_samples = cloudwatch.MathExpression(
                expression="IF(FILL(visible, -1) < 0, 1, 0) + IF(FILL(inflight, -1) < 0, 1, 0) + IF(FILL(delayed, -1) < 0, 1, 0)",
                period=Duration.minutes(1), using_metrics={
                    "visible": queue_depth("Visible"),
                    "inflight": queue_depth("InFlight"),
                    "delayed": queue_depth("Delayed"),
                })
            for alarm_id, metric, periods, missing in [
                ("QueueSamplerErrors", sampler.metric_errors(period=Duration.minutes(1), statistic="Sum"), 1, cloudwatch.TreatMissingData.NOT_BREACHING),
                ("QueueSamplerThrottles", sampler.metric_throttles(period=Duration.minutes(1), statistic="Sum"), 1, cloudwatch.TreatMissingData.NOT_BREACHING),
                ("QueueSamplerMissing", missing_samples, 5, cloudwatch.TreatMissingData.BREACHING),
            ]:
                alarm = cloudwatch.Alarm(self, alarm_id, metric=metric, threshold=1,
                    comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
                    evaluation_periods=periods, datapoints_to_alarm=periods,
                    treat_missing_data=missing)
                alarm.add_alarm_action(alarm_actions.SnsAction(alerts))
                alarm.add_ok_action(alarm_actions.SnsAction(alerts))
        for alarm_id, metric, threshold in [
            ("QueueAge", queue.metric_approximate_age_of_oldest_message(), 300),
            ("ApiErrors", balancer.metric_http_code_target(elb.HttpCodeTarget.TARGET_5XX_COUNT), 5),
            ("DeadLetters", dlq.metric_approximate_number_of_messages_visible(statistic='Maximum'), 1),
        ]:
            alarm = cloudwatch.Alarm(self, alarm_id, metric=metric, threshold=threshold,
                evaluation_periods=2, treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING)
            alarm.add_alarm_action(alarm_actions.SnsAction(alerts))
        CfnOutput(self, "OperationalAlertsTopicArn", value=alerts.topic_arn)
        CfnOutput(self, "ApiEndpoint", value=self.api.api_endpoint)
        CfnOutput(self, "ApiTaskDefinitionArn", value=self.api_task.task_definition_arn)
        CfnOutput(self, "WorkerTaskDefinitionArn", value=self.worker_task.task_definition_arn)
        CfnOutput(self, "ApiServiceArn", value=self.api_service.service_arn)
        CfnOutput(self, "WorkerServiceArn", value=self.worker_service.service_arn)
        CfnOutput(self, "ClusterName", value=data.cluster.cluster_name)
        for task in (self.api_task, self.worker_task):
            NagSuppressions.add_resource_suppressions(task, [{'id':'AwsSolutions-ECS2','reason':'Only non-secret routing/configuration values are environment variables; database credentials use ECS secret injection.'}])
            NagSuppressions.add_resource_suppressions(task.execution_role, [{'id':'AwsSolutions-IAM5','appliesTo':['Resource::*'],'reason':'ECR GetAuthorizationToken requires a wildcard resource; repository image pull actions are scoped.'}], apply_to_children=True)
            NagSuppressions.add_resource_suppressions(task.task_role, [{'id':'AwsSolutions-IAM5','reason':'S3 object ARN wildcards are confined to public objects or tenants/*/uploads/*; KMS uses the single data key, no tenant bucket listing is allowed.'}], apply_to_children=True)
        if config.autoscaling_enabled:
            NagSuppressions.add_resource_suppressions(sampler.role, [
                {'id':'AwsSolutions-IAM4','reason':'The sampler uses AWSLambdaBasicExecutionRole only for its execution logs; application access is separate, scoped inline policy.'},
                {'id':'AwsSolutions-IAM5','appliesTo':['Resource::*'],'reason':'CloudWatch PutMetricData requires wildcard resource and is constrained to namespace SPIP/Scaling.'},
            ], apply_to_children=True)
        for route in self.api.node.find_all():
            if isinstance(route, gateway.CfnRoute) and route.route_key == 'GET /health':
                NagSuppressions.add_resource_suppressions(route, [{'id':'AwsSolutions-APIG4','reason':'The health route exposes only process liveness; every business route requires a JWT with the API access scope.'}])

    def _grant_tenant_object_access(self, tenant_bucket, key, *, api_read, api_write, worker_read, worker_write):
        """Grant only Get/Put on upload prefixes; never allow tenant enumeration."""
        from aws_cdk import aws_iam as iam
        bucket_arn = tenant_bucket.bucket_arn

        def obj_arns(prefixes):
            return [f"{bucket_arn}/{p}" for p in prefixes]

        grants = [
            (self.api_task.task_role, api_read, api_write),
            (self.worker_task.task_role, worker_read, worker_write),
        ]
        for role, read_prefixes, write_prefixes in grants:
            all_prefixes = sorted(set(read_prefixes) | set(write_prefixes))
            if read_prefixes:
                role.add_to_principal_policy(iam.PolicyStatement(
                    actions=["s3:GetObject", "s3:GetObjectVersion"],
                    resources=obj_arns(read_prefixes),
                ))
            if write_prefixes:
                role.add_to_principal_policy(iam.PolicyStatement(
                    actions=["s3:PutObject"],
                    resources=obj_arns(write_prefixes),
                ))
            # Reading encrypted objects requires the data key.
            if write_prefixes:
                key.grant(role, 'kms:GenerateDataKey', 'kms:Decrypt')
            else:
                key.grant_decrypt(role)
