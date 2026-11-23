"""RiskWise on AWS: the whole production topology in one CDK stack.

    CloudFront ─┬─ /*      → S3 (static Next.js dashboard, private via OAC)
                └─ /api/*  → ALB → ECS Fargate (FastAPI + LangGraph agents)  ──► Amazon Bedrock (LLM + Titan embeddings)
                                         │                                    ──► GDELT news (internet)
    EventBridge (cron) → ECS Fargate task: python -m app.jobs.rescan ──► SNS alerts (email)
                                         │
           RDS PostgreSQL 17 + pgvector (isolated subnets) · DynamoDB sessions (TTL) · S3 reports
           CloudWatch: JSON logs, EMF agent metrics, dashboard, 5xx alarm → SNS

Cost notes: no NAT gateway (tasks run in public subnets with public IPs and
security groups that only admit the ALB; RDS sits in isolated subnets), a
db.t4g.micro instance, one 0.5 vCPU task, and PAY_PER_REQUEST DynamoDB.
"""

from __future__ import annotations

from pathlib import Path

from aws_cdk import Annotations, CfnOutput, Duration, Fn, RemovalPolicy, Stack
from aws_cdk import aws_applicationautoscaling as appscaling
from aws_cdk import aws_cloudfront as cloudfront
from aws_cdk import aws_cloudfront_origins as origins
from aws_cdk import aws_cloudwatch as cw
from aws_cdk import aws_cloudwatch_actions as cw_actions
from aws_cdk import aws_dynamodb as dynamodb
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_ecr_assets as ecr_assets
from aws_cdk import aws_ecs as ecs
from aws_cdk import aws_ecs_patterns as ecs_patterns
from aws_cdk import aws_elasticloadbalancingv2 as elbv2
from aws_cdk import aws_iam as iam
from aws_cdk import aws_logs as logs
from aws_cdk import aws_rds as rds
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_s3_deployment as s3deploy
from aws_cdk import aws_sns as sns
from aws_cdk import aws_sns_subscriptions as subs
from constructs import Construct

ROOT = Path(__file__).resolve().parent.parent
BACKEND_DIR = ROOT / "backend"
FRONTEND_OUT = ROOT / "frontend" / "out"
ORIGIN_HEADER = "X-Origin-Verify"
AGENTS = ("router", "assistant_agent", "scheduler_agent", "political_risk_agent", "reporting_agent")

# Static export writes /chat/index.html; S3 (via OAC) doesn't resolve directory indexes, so CloudFront does.
INDEX_REWRITE_JS = """
function handler(event) {
  var request = event.request;
  var uri = request.uri;
  if (uri.endsWith('/')) {
    request.uri += 'index.html';
  } else if (uri.split('/').pop().indexOf('.') === -1) {
    request.uri += '/index.html';
  }
  return request;
}
"""


class RiskWiseStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)
        ctx = lambda key, default="": self.node.try_get_context(key) or default  # noqa: E731

        # ---------------------------------------------------------------- network
        vpc = ec2.Vpc(
            self,
            "Vpc",
            max_azs=2,
            nat_gateways=0,
            subnet_configuration=[
                ec2.SubnetConfiguration(name="public", subnet_type=ec2.SubnetType.PUBLIC, cidr_mask=24),
                ec2.SubnetConfiguration(name="data", subnet_type=ec2.SubnetType.PRIVATE_ISOLATED, cidr_mask=24),
            ],
        )
        app_sg = ec2.SecurityGroup(self, "AppSg", vpc=vpc, description="RiskWise API and rescan tasks")

        # ---------------------------------------------------------------- data
        db = rds.DatabaseInstance(
            self,
            "Db",
            engine=rds.DatabaseInstanceEngine.postgres(version=rds.PostgresEngineVersion.VER_17),
            instance_type=ec2.InstanceType.of(ec2.InstanceClass.BURSTABLE4_GRAVITON, ec2.InstanceSize.MICRO),
            vpc=vpc,
            vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_ISOLATED),
            credentials=rds.Credentials.from_generated_secret("riskwise"),
            database_name="riskwise",
            allocated_storage=20,
            max_allocated_storage=50,
            storage_encrypted=True,
            publicly_accessible=False,
            backup_retention=Duration.days(1),
            deletion_protection=False,
            removal_policy=RemovalPolicy.SNAPSHOT,
        )
        db.connections.allow_default_port_from(app_sg, "RiskWise tasks")

        sessions = dynamodb.Table(
            self,
            "Sessions",
            partition_key=dynamodb.Attribute(name="session_id", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="ts", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            time_to_live_attribute="expires_at",
            removal_policy=RemovalPolicy.DESTROY,
        )

        reports = s3.Bucket(
            self,
            "Reports",
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            encryption=s3.BucketEncryption.S3_MANAGED,
            enforce_ssl=True,
            removal_policy=RemovalPolicy.RETAIN,
            lifecycle_rules=[s3.LifecycleRule(expiration=Duration.days(365))],
        )

        alerts = sns.Topic(self, "Alerts", display_name="RiskWise alerts")
        if email := ctx("alertEmail"):
            alerts.add_subscription(subs.EmailSubscription(email))

        # ---------------------------------------------------------------- compute
        cluster = ecs.Cluster(self, "Cluster", vpc=vpc, container_insights_v2=ecs.ContainerInsights.ENABLED)
        image = ecs.ContainerImage.from_asset(
            str(BACKEND_DIR),
            platform=ecr_assets.Platform.LINUX_AMD64,
            exclude=["var", "tests", "evals", ".env", "**/__pycache__", ".pytest_cache"],
        )
        environment = {
            "LLM_PROVIDER": ctx("llmProvider", "bedrock"),
            "BEDROCK_MODEL_ID": ctx("bedrockModelId", "us.amazon.nova-pro-v1:0"),
            "EMBEDDINGS_PROVIDER": ctx("embeddingsProvider", "bedrock"),
            "NEWS_PROVIDER": ctx("newsProvider", "gdelt"),
            "AWS_REGION": self.region,
            "DB_NAME": "riskwise",
            "SESSIONS_BACKEND": "dynamodb",
            "DYNAMODB_TABLE": sessions.table_name,
            "REPORTS_BACKEND": "s3",
            "S3_BUCKET": reports.bucket_name,
            "SNS_TOPIC_ARN": alerts.topic_arn,
            "LOG_FORMAT": "json",
            "METRICS_ENABLED": "true",
            "CORS_ORIGINS": "",  # same origin behind CloudFront
        }
        assert db.secret is not None
        secrets = {
            "DB_HOST": ecs.Secret.from_secrets_manager(db.secret, "host"),
            "DB_PORT": ecs.Secret.from_secrets_manager(db.secret, "port"),
            "DB_USER": ecs.Secret.from_secrets_manager(db.secret, "username"),
            "DB_PASSWORD": ecs.Secret.from_secrets_manager(db.secret, "password"),
        }

        api = ecs_patterns.ApplicationLoadBalancedFargateService(
            self,
            "Api",
            cluster=cluster,
            cpu=512,
            memory_limit_mib=1024,
            desired_count=1,
            public_load_balancer=True,
            assign_public_ip=True,
            task_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PUBLIC),
            security_groups=[app_sg],
            circuit_breaker=ecs.DeploymentCircuitBreaker(rollback=True),
            min_healthy_percent=100,  # start the new task before stopping the old one: zero-downtime deploys
            health_check_grace_period=Duration.seconds(90),
            task_image_options=ecs_patterns.ApplicationLoadBalancedTaskImageOptions(
                image=image,
                container_port=8080,
                environment=environment,
                secrets=secrets,
                log_driver=ecs.LogDrivers.aws_logs(stream_prefix="api", log_retention=logs.RetentionDays.ONE_MONTH),
            ),
        )
        api.target_group.configure_health_check(path="/api/health", healthy_http_codes="200")
        # Full scans with live news can take a while; keep WebSockets and long requests open.
        api.load_balancer.set_attribute("idle_timeout.timeout_seconds", "120")

        # Only CloudFront may reach the ALB: CloudFront adds a secret header (this stack's UUID,
        # which never appears in any public URL), the listener forwards only requests carrying it,
        # and everything else gets a 403.
        origin_secret = Fn.select(2, Fn.split("/", self.stack_id))
        api.listener.add_action(
            "FromCloudFrontOnly",
            priority=1,
            conditions=[elbv2.ListenerCondition.http_header(ORIGIN_HEADER, [origin_secret])],
            action=elbv2.ListenerAction.forward([api.target_group]),
        )
        api.listener.node.default_child.add_property_override(  # type: ignore[union-attr]
            "DefaultActions",
            [{"Type": "fixed-response", "FixedResponseConfig": {"StatusCode": "403", "ContentType": "text/plain", "MessageBody": "Forbidden"}}],
        )

        rescan = ecs_patterns.ScheduledFargateTask(
            self,
            "Rescan",
            cluster=cluster,
            schedule=appscaling.Schedule.expression(ctx("rescanSchedule", "cron(0 */6 * * ? *)")),
            subnet_selection=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PUBLIC),  # public IP assigned for egress
            security_groups=[app_sg],
            scheduled_fargate_task_image_options=ecs_patterns.ScheduledFargateTaskImageOptions(
                image=image,
                command=["python", "-m", "app.jobs.rescan"],
                cpu=512,
                memory_limit_mib=1024,
                environment=environment,
                secrets=secrets,
                log_driver=ecs.LogDrivers.aws_logs(stream_prefix="rescan", log_retention=logs.RetentionDays.ONE_MONTH),
            ),
        )

        bedrock_policy = iam.PolicyStatement(
            actions=["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"],
            resources=[
                "arn:aws:bedrock:*::foundation-model/*",
                f"arn:aws:bedrock:*:{self.account}:inference-profile/*",
            ],
        )
        for role in (api.task_definition.task_role, rescan.task_definition.task_role):
            role.add_to_principal_policy(bedrock_policy)
            sessions.grant_read_write_data(role)
            reports.grant_read_write(role)
            alerts.grant_publish(role)

        # ---------------------------------------------------------------- web
        site = s3.Bucket(
            self,
            "Site",
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            encryption=s3.BucketEncryption.S3_MANAGED,
            enforce_ssl=True,
            removal_policy=RemovalPolicy.DESTROY,
            auto_delete_objects=True,
        )
        index_rewrite = cloudfront.Function(
            self,
            "IndexRewrite",
            code=cloudfront.FunctionCode.from_inline(INDEX_REWRITE_JS),
            runtime=cloudfront.FunctionRuntime.JS_2_0,
        )
        distribution = cloudfront.Distribution(
            self,
            "Web",
            default_root_object="index.html",
            price_class=cloudfront.PriceClass.PRICE_CLASS_100,
            default_behavior=cloudfront.BehaviorOptions(
                origin=origins.S3BucketOrigin.with_origin_access_control(site),
                viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
                cache_policy=cloudfront.CachePolicy.CACHING_OPTIMIZED,
                function_associations=[
                    cloudfront.FunctionAssociation(function=index_rewrite, event_type=cloudfront.FunctionEventType.VIEWER_REQUEST)
                ],
            ),
            additional_behaviors={
                "/api/*": cloudfront.BehaviorOptions(
                    origin=origins.LoadBalancerV2Origin(
                        api.load_balancer,
                        protocol_policy=cloudfront.OriginProtocolPolicy.HTTP_ONLY,
                        read_timeout=Duration.seconds(60),
                        custom_headers={ORIGIN_HEADER: origin_secret},
                    ),
                    viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.HTTPS_ONLY,
                    allowed_methods=cloudfront.AllowedMethods.ALLOW_ALL,
                    cache_policy=cloudfront.CachePolicy.CACHING_DISABLED,
                    # forwards query strings and the WebSocket upgrade headers
                    origin_request_policy=cloudfront.OriginRequestPolicy.ALL_VIEWER_EXCEPT_HOST_HEADER,
                )
            },
        )

        if FRONTEND_OUT.is_dir():
            s3deploy.BucketDeployment(
                self,
                "DeploySite",
                sources=[s3deploy.Source.asset(str(FRONTEND_OUT))],
                destination_bucket=site,
                distribution=distribution,
                distribution_paths=["/*"],
            )
        else:
            Annotations.of(self).add_warning("frontend/out not found: run `npm run build` in frontend/ before `cdk deploy`.")

        # ---------------------------------------------------------------- observability
        api_5xx = api.load_balancer.metrics.http_code_target(
            elbv2.HttpCodeTarget.TARGET_5XX_COUNT, period=Duration.minutes(5), statistic="Sum"
        )
        alarm = cw.Alarm(
            self,
            "Api5xxAlarm",
            metric=api_5xx,
            threshold=5,
            evaluation_periods=1,
            treat_missing_data=cw.TreatMissingData.NOT_BREACHING,
            alarm_description="RiskWise API returned 5 or more 5xx responses in 5 minutes",
        )
        alarm.add_alarm_action(cw_actions.SnsAction(alerts))

        dashboard = cw.Dashboard(self, "Dashboard", dashboard_name="RiskWise")
        dashboard.add_widgets(
            cw.GraphWidget(
                title="Agent latency p90 (ms)",
                width=12,
                left=[
                    cw.Metric(
                        namespace="RiskWise",
                        metric_name="AgentLatencyMs",
                        dimensions_map={"Agent": a},
                        statistic="p90",
                        period=Duration.minutes(5),
                        label=a,
                    )
                    for a in AGENTS
                ],
            ),
            cw.GraphWidget(
                title="Agent runs by intent / outcome",
                width=12,
                left=[
                    cw.MathExpression(
                        expression="SEARCH('{RiskWise,Intent,Outcome} MetricName=\"Runs\"', 'Sum', 300)",
                        label="runs",
                        period=Duration.minutes(5),
                    )
                ],
            ),
        )
        dashboard.add_widgets(
            cw.GraphWidget(
                title="Severe (High + Critical) items per full scan",
                width=12,
                left=[cw.Metric(namespace="RiskWise", metric_name="SevereItems", statistic="Maximum", period=Duration.hours(1))],
            ),
            cw.GraphWidget(
                title="API: 5xx and p90 response time",
                width=12,
                left=[api_5xx],
                right=[api.load_balancer.metrics.target_response_time(statistic="p90", period=Duration.minutes(5))],
            ),
        )

        # ---------------------------------------------------------------- outputs
        CfnOutput(self, "SiteUrl", value=f"https://{distribution.distribution_domain_name}")
        CfnOutput(self, "ApiDocsUrl", value=f"https://{distribution.distribution_domain_name}/api/docs")
        CfnOutput(self, "ReportsBucket", value=reports.bucket_name)
        CfnOutput(self, "AlertsTopicArn", value=alerts.topic_arn)
        CfnOutput(self, "DbSecretArn", value=db.secret.secret_arn)
