import json
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


class CloudFormationLoader(yaml.SafeLoader):
    pass


def construct_intrinsic(loader, tag_suffix, node):
    key = {
        "Ref": "Ref",
        "Sub": "Fn::Sub",
        "GetAtt": "Fn::GetAtt",
        "Join": "Fn::Join",
        "Select": "Fn::Select",
        "Equals": "Fn::Equals",
    }[tag_suffix]
    if isinstance(node, yaml.ScalarNode):
        value = loader.construct_scalar(node)
    elif isinstance(node, yaml.SequenceNode):
        value = loader.construct_sequence(node)
    else:
        value = loader.construct_mapping(node)
    return {key: value}


CloudFormationLoader.add_multi_constructor("!", construct_intrinsic)


def load_template():
    return yaml.load((ROOT / "template.yaml").read_text(), Loader=CloudFormationLoader)


def test_lambda_cost_and_concurrency_guardrails():
    template = load_template()
    resources = template["Resources"]
    crawler = resources["CrawlerFunction"]["Properties"]
    compactor = resources["CompactorFunction"]["Properties"]
    query = resources["QueryFunction"]["Properties"]

    assert crawler["Architectures"] == ["arm64"]
    assert compactor["Architectures"] == ["arm64"]
    assert query["Architectures"] == ["arm64"]
    assert crawler["MemorySize"] == 512
    assert crawler["Timeout"] == 180
    assert crawler["ReservedConcurrentExecutions"] == 1
    assert compactor["MemorySize"] == 1769
    assert compactor["Timeout"] == 300
    assert compactor["EphemeralStorage"]["Size"] == 2048
    assert query["MemorySize"] == 1769
    assert query["Timeout"] == 15
    function_url = resources["QueryFunctionUrl"]["Properties"]
    assert function_url["AuthType"] == {"Ref": "QueryAuthType"}
    assert function_url["Cors"]["AllowMethods"] == ["GET", "POST"]
    assert function_url["Cors"]["AllowHeaders"] == ["content-type", "authorization"]
    assert template["Parameters"]["QueryAuthType"]["Default"] == "NONE"
    assert resources["QueryFunctionUrlPermission"]["Condition"] == "PublicQueryUrl"


def test_jwt_auth_uses_external_master_environment_without_token_storage():
    template = load_template()
    assert "MasterApiKey" not in template["Parameters"]
    assert "TokenDefaultTtlSec" not in template["Parameters"]
    maximum_ttl = template["Parameters"]["TokenMaxTtlSec"]
    assert maximum_ttl["Type"] == "String"
    assert maximum_ttl["Default"] == "3600"
    assert "AllowedPattern" in maximum_ttl
    query = template["Resources"]["QueryFunction"]["Properties"]
    environment = query["Environment"]["Variables"]
    assert "MASTER_API_KEY" not in environment
    assert environment["TOKEN_TTL_SEC"] == "900"
    assert environment["TOKEN_MAX_TTL_SEC"] == {"Ref": "TokenMaxTtlSec"}
    assert "auth/tokens" not in json.dumps(query["Policies"])


def test_no_always_on_or_nat_infrastructure():
    template = load_template()
    resource_types = {resource["Type"] for resource in template["Resources"].values()}
    assert not resource_types.intersection(
        {
            "AWS::EC2::Instance",
            "AWS::RDS::DBInstance",
            "AWS::RDS::DBCluster",
            "AWS::OpenSearchService::Domain",
            "AWS::EC2::NatGateway",
            "AWS::EC2::VPC",
        }
    )
    bucket = template["Resources"]["TorrentBucket"]["Properties"]
    assert all(bucket["PublicAccessBlockConfiguration"].values())


def test_step_functions_loop_waits_on_crawler_output_and_survives_errors():
    definition = json.loads((ROOT / "statemachine/sequential_crawl.asl.json").read_text())
    states = definition["States"]
    assert definition["StartAt"] == "RunCrawler"
    assert states["RunCrawler"]["Next"] == "CrawlerResult"
    assert states["RunCrawler"]["ResultPath"] == "$.crawler"
    assert states["RunCrawler"]["Catch"][0]["Next"] == "CheckErrorDelay"
    assert states["RunCrawler"]["Catch"][0]["ResultPath"] == "$.error"
    assert states["CrawlerResult"]["Parameters"]["delay_sec.$"] == "$.crawler.Payload.delay_sec"
    assert states["CrawlerResult"]["Next"] == "WaitDelay"
    assert states["UseDefaultDelay"]["Parameters"]["delay_sec.$"] == "States.StringToJson('${DefaultDelaySec}')"
    assert states["WaitDelay"] == {
        "Type": "Wait",
        "SecondsPath": "$.delay_sec",
        "Next": "RunCrawler",
    }


def test_iam_is_scoped_to_bucket_and_titan_model():
    template = load_template()
    resources = template["Resources"]
    for function_name in ("CrawlerFunction", "CompactorFunction", "QueryFunction"):
        statements = resources[function_name]["Properties"]["Policies"][0]["Statement"]
        rendered = json.dumps(statements)
        assert "TorrentBucket.Arn" in rendered
        assert "*" not in [statement.get("Resource") for statement in statements]
    for function_name in ("CrawlerFunction", "QueryFunction"):
        statements = resources[function_name]["Properties"]["Policies"][0]["Statement"]
        bedrock = next(statement for statement in statements if statement["Sid"] == "InvokeTitanEmbedding")
        assert bedrock["Action"] == ["bedrock:InvokeModel"]
        assert "amazon.titan-embed-text-v2:0" in bedrock["Resource"]["Fn::Sub"]
