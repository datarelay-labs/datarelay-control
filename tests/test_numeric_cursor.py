import pytest
from app.runtime.numeric_cursor import numeric_cursor,NumericCursorRejected
from app.http.shared_request_builder import build_shared_http_request

def config():
    return {"method":"GET","endpoint":"/events","event_array_path":"$.items",
        "event_root_path":"","incremental_fetch":{"strategy":"cursor","cursor_field":"$.id",
        "cursor_semantics":"exclusive_numeric"},
        "pagination":{"type":"Cursor based","cursor_param":"after"},
        "params":{"after":"{{checkpoint.next_cursor}}"}}

def test_numeric_position_and_builder():
    cfg=config()
    spec=numeric_cursor(cfg)
    assert spec.position(None)==0
    assert spec.values([{"id":1},{"id":2}],after=0)==[1,2]
    for pos in (None,{"next_cursor":42}):
        plan=build_shared_http_request(source_config={"base_url":"https://fixture.invalid"},
            stream_config=cfg,mode="runtime",checkpoint_value=pos)
        assert plan.params=={"after":str(spec.position(pos))}

@pytest.mark.parametrize("events",[[{"id":0}],[{"id":True}],[{"id":"2"}],[{"id":2},{"id":2}],
    [{"id":3},{"id":2}],[{}],[{"id":2**53}]])
def test_reject_bad_cursor(events):
    with pytest.raises(NumericCursorRejected):
        numeric_cursor(config()).values(events,after=0)

def test_reject_unrecognized_position_or_query():
    spec=numeric_cursor(config())
    with pytest.raises(NumericCursorRejected):
        spec.position({"last_success_event":{"id":12}})
    cfg=config()
    cfg["params"]["extra"]="1"
    with pytest.raises(NumericCursorRejected):
        numeric_cursor(cfg)
