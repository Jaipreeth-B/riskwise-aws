#!/usr/bin/env python3
"""CDK entry point:  cdk deploy  (or  python app.py  to synthesize only)."""

import os

import aws_cdk as cdk

from riskwise_stack import RiskWiseStack

app = cdk.App()
RiskWiseStack(
    app,
    "RiskWise",
    env=cdk.Environment(account=os.getenv("CDK_DEFAULT_ACCOUNT"), region=os.getenv("CDK_DEFAULT_REGION", "us-east-1")),
    description="RiskWise: multi-agent supply chain risk analysis (Bedrock, ECS Fargate, RDS pgvector, DynamoDB, S3, CloudFront)",
)
app.synth()
