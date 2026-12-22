"""Security properties of the synthesized template, plus the one error synth can't see: circular references."""

import json
import re
from graphlib import TopologicalSorter

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Match, Template

from riskwise_stack import RiskWiseStack, bedrock_model_arns


def synth(**context) -> Template:
    env = cdk.Environment(account="111111111111", region="us-east-1")
    return Template.from_stack(RiskWiseStack(cdk.App(context=context), "RiskWise", env=env))


@pytest.fixture(scope="module")
def template():
    return synth(adminEmail="admin@example.com", alertEmail="ops@example.com")


@pytest.fixture(scope="module")
def resources(template):
    return template.to_json()["Resources"]


def of_type(resources, kind):
    return {k: v["Properties"] for k, v in resources.items() if v["Type"] == kind}


def references(node) -> set[str]:
    if isinstance(node, list):
        return set().union(*map(references, node)) if node else set()
    if not isinstance(node, dict):
        return set()
    found = {node["Ref"]} if isinstance(node.get("Ref"), str) else set()
    if isinstance(att := node.get("Fn::GetAtt"), list):
        found.add(att[0])
    if sub := node.get("Fn::Sub"):
        found |= set(re.findall(r"\$\{(\w+)", sub if isinstance(sub, str) else sub[0]))
    return found.union(*(references(v) for v in node.values()))


def test_no_circular_dependencies(resources):
    graph = {}
    for name, res in resources.items():
        depends = res.get("DependsOn", [])
        graph[name] = (references(res.get("Properties", {})) | set([depends] if isinstance(depends, str) else depends)) & set(resources)
    TopologicalSorter(graph).prepare()  # raises CycleError


def test_load_balancer_is_closed_except_to_cloudfront(resources):
    alb = next(iter(of_type(resources, "AWS::ElasticLoadBalancingV2::LoadBalancer").values()))
    alb_sg = alb["SecurityGroups"][0]["Fn::GetAtt"][0]
    assert not resources[alb_sg]["Properties"].get("SecurityGroupIngress")
    rules = [r for r in of_type(resources, "AWS::EC2::SecurityGroupIngress").values() if r["GroupId"]["Fn::GetAtt"][0] == alb_sg]
    assert len(rules) == 1 and "SourcePrefixListId" in rules[0]
    assert "0.0.0.0/0" not in json.dumps([r.get("SecurityGroupIngress", []) for r in of_type(resources, "AWS::EC2::SecurityGroup").values()])

    listener = next(iter(of_type(resources, "AWS::ElasticLoadBalancingV2::Listener").values()))
    assert listener["DefaultActions"][0]["FixedResponseConfig"]["StatusCode"] == "403"
    rule = next(iter(of_type(resources, "AWS::ElasticLoadBalancingV2::ListenerRule").values()))
    assert "resolve:secretsmanager" in json.dumps(rule["Conditions"])


def test_api_requires_cognito_and_never_sees_the_owner_password(resources):
    tasks = of_type(resources, "AWS::ECS::TaskDefinition")
    api = next(t for t in tasks.values() if len(t["ContainerDefinitions"]) == 2)
    rescan = next(t for t in tasks.values() if len(t["ContainerDefinitions"]) == 1)
    web, migrate = api["ContainerDefinitions"]
    env = {e["Name"]: e["Value"] for e in web["Environment"]}
    assert migrate["Name"] == "migrate" and web["DependsOn"] == [{"Condition": "SUCCESS", "ContainerName": "migrate"}]
    assert env["AUTH_PROVIDER"] == "cognito" and env["API_DOCS"] == "false"
    assert {"COGNITO_CLIENT_ID", "COGNITO_USER_POOL_ID", "COGNITO_DOMAIN", "PUBLIC_URL"} <= set(env)
    for c in (web, *rescan["ContainerDefinitions"]):
        cenv = {e["Name"]: e["Value"] for e in c["Environment"]}
        assert cenv["DB_USER"] == "riskwise_app" and cenv["DB_MANAGE_SCHEMA"] == "false" and cenv["DB_SSLMODE"] == "verify-full"
        assert [s["Name"] for s in c["Secrets"]] == ["DB_PASSWORD"] and "AppDbSecret" in json.dumps(c["Secrets"])
    assert all(c["ReadonlyRootFilesystem"] for t in tasks.values() for c in t["ContainerDefinitions"])


def test_bedrock_is_limited_to_two_models(resources):
    for policy in of_type(resources, "AWS::IAM::Policy").values():
        for st in policy["PolicyDocument"]["Statement"]:
            if "bedrock" in json.dumps(st["Action"]):
                assert st["Action"] == "bedrock:InvokeModel"
                assert st["Resource"] == [
                    "arn:aws:bedrock:us-east-1:111111111111:inference-profile/us.amazon.nova-pro-v1:0",
                    "arn:aws:bedrock:*::foundation-model/amazon.nova-pro-v1:0",
                    "arn:aws:bedrock:us-east-1::foundation-model/amazon.titan-embed-text-v2:0",
                ]


def test_model_arns():
    assert bedrock_model_arns("amazon.nova-pro-v1:0", "us-east-1", "1") == ["arn:aws:bedrock:us-east-1::foundation-model/amazon.nova-pro-v1:0"]
    assert bedrock_model_arns("global.amazon.nova-2-lite-v1:0", "us-east-1", "1")[1] == "arn:aws:bedrock:*::foundation-model/amazon.nova-2-lite-v1:0"


def test_users_are_invited_and_use_mfa(template):
    template.has_resource_properties(
        "AWS::Cognito::UserPool",
        {"AdminCreateUserConfig": {"AllowAdminCreateUserOnly": True}, "MfaConfiguration": "ON", "EnabledMfas": ["SOFTWARE_TOKEN_MFA"]},
    )
    template.has_resource_properties(
        "AWS::Cognito::UserPoolClient", {"AllowedOAuthFlows": ["code"], "GenerateSecret": False, "PreventUserExistenceErrors": "ENABLED"}
    )
    template.resource_count_is("AWS::Cognito::UserPoolUser", 1)


def test_waf_and_security_headers_are_attached(template):
    template.has_resource_properties("AWS::CloudFront::Distribution", {"DistributionConfig": {"WebACLId": Match.any_value()}})
    template.has_resource_properties("AWS::WAFv2::WebACL", {"Scope": "CLOUDFRONT", "Rules": Match.any_value()})
    dist = next(iter(template.find_resources("AWS::CloudFront::Distribution").values()))["Properties"]["DistributionConfig"]
    assert all("ResponseHeadersPolicyId" in b for b in [dist["DefaultCacheBehavior"], *dist["CacheBehaviors"]])


def test_storage_is_private_and_encrypted(resources):
    for bucket in of_type(resources, "AWS::S3::Bucket").values():
        assert all(bucket["PublicAccessBlockConfiguration"].values()) and bucket["BucketEncryption"]
    db = next(iter(of_type(resources, "AWS::RDS::DBInstance").values()))
    assert db["StorageEncrypted"] is True and db["PubliclyAccessible"] is False


def test_custom_domain_encrypts_the_origin_hop():
    t = synth(originDomainName="origin.example.com", originCertificateArn="arn:aws:acm:us-east-1:111111111111:certificate/x")
    t.has_resource_properties("AWS::ElasticLoadBalancingV2::Listener", {"Protocol": "HTTPS", "Port": 443})
    dist = next(iter(t.find_resources("AWS::CloudFront::Distribution").values()))["Properties"]["DistributionConfig"]
    api = next(o for o in dist["Origins"] if o["DomainName"] == "origin.example.com")
    assert api["CustomOriginConfig"]["OriginProtocolPolicy"] == "https-only"


def test_bad_configuration_stops_the_deploy():
    with pytest.raises(ValueError, match="together"):
        synth(originDomainName="origin.example.com")
    with pytest.raises(ValueError, match="us-east-1"):
        RiskWiseStack(cdk.App(), "Other", env=cdk.Environment(account="1", region="eu-west-1"))
