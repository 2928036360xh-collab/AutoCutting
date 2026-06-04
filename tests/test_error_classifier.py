from autocutting.fuzz.error_classifier import (
    AutoBanRegistry,
    BAN_THRESHOLD,
    classify_exception,
)


def test_classify_parser_error():
    assert classify_exception("Neo.ClientError.Statement.SyntaxError: blah") == "parser_error"
    assert classify_exception("Invalid input 'X' (line 1, column 5)") == "parser_error"


def test_classify_unsupported():
    assert classify_exception("There is no procedure with the name `gds.wcc.stream`") == "unsupported_feature"
    assert classify_exception("Unknown function 'foo'") == "unsupported_feature"


def test_classify_timeout():
    assert classify_exception("The transaction has been terminated due to timeout") == "timeout"


def test_classify_resource_limit():
    assert classify_exception(
        "Buffer manager exception: Unable to allocate memory! The buffer pool is full"
    ) == "resource_limit"


def test_classify_entity_not_found():
    assert classify_exception("EntityNotFound: Unable to load NODE 42") == "entity_not_found"


def test_classify_runtime_default():
    assert classify_exception("totally novel surprise") == "runtime_error"
    assert classify_exception(None) == "runtime_error"


def test_auto_ban_after_threshold():
    reg = AutoBanRegistry()
    for i in range(BAN_THRESHOLD - 1):
        assert reg.record(
            "gds_wcc", "kuzu", "unsupported_feature", hint="CYPHER planner=idp"
        ) is False
        assert not reg.is_banned("gds_wcc", "kuzu", hint="CYPHER planner=idp")
    assert reg.record(
        "gds_wcc", "kuzu", "unsupported_feature", hint="CYPHER planner=idp"
    ) is True
    assert reg.is_banned("gds_wcc", "kuzu", hint="CYPHER planner=idp")
    assert not reg.is_banned("gds_wcc", "kuzu", hint="")
    # No double-bans:
    assert reg.record(
        "gds_wcc", "kuzu", "unsupported_feature", hint="CYPHER planner=idp"
    ) is False


def test_runtime_errors_do_not_ban():
    reg = AutoBanRegistry()
    for _ in range(BAN_THRESHOLD * 2):
        reg.record("path", "neo4j", "runtime_error", hint="CYPHER runtime=slotted")
        reg.record("path", "neo4j", "entity_not_found", hint="CYPHER runtime=slotted")
        reg.record("path", "neo4j", "timeout", hint="CYPHER runtime=slotted")
    assert not reg.is_banned("path", "neo4j", hint="CYPHER runtime=slotted")


def test_gds_runtime_errors_not_misclassified_as_unsupported():
    # Previously "gds." substring matched these messages and falsely
    # auto-banned bug-yielding GDS templates. With the tightened
    # patterns these must classify as runtime_error / timeout.
    assert classify_exception(
        "Failed to invoke procedure `gds.pageRank.stream`: integer overflow"
    ) == "runtime_error"
    assert classify_exception(
        "gds.scc.stream: parameter 'orientation' value out of range"
    ) == "runtime_error"
    # But the genuine "GDS plugin missing" wording must still strike.
    assert classify_exception(
        "There is no procedure with the name `gds.wcc.stream` registered"
    ) == "unsupported_feature"
    assert classify_exception(
        "Unknown procedure: gds.pageRank.stream"
    ) == "unsupported_feature"
