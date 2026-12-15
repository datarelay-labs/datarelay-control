"""Independent exact-source audit using only private PG and loopback HTTP."""
import json
import threading
from uuid import uuid4
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import pytest
from app.checkpoints.route_delivery_state import strip_route_delivery_state
from app.delivery.connection_pool import invalidate_httpx_client
from app.destinations.models import Destination
from app.sources.models import Source
from app.streams.models import Stream
from app.runtime.manual_run_attempt import ManualRunAttempt, ManualRunRejected, read_manual_run_evidence
from tests.test_native_mcp_topology_transaction import fixture_request
from tests.test_run_once_silent_noop_guard import client
from tests.test_stream_runner_e2e import _seed_stream_runtime, _checkpoint_value, _delivery_logs


@pytest.mark.parametrize("failure",[False,True])
@pytest.mark.parametrize("reserved",[False,True])
def test_actual_run_once_receiver_and_checkpoint(client,db_session,failure,monkeypatch,reserved):
    seed=_seed_stream_runtime(db_session,failure_policies=[
        "LOG_AND_CONTINUE","PAUSE_STREAM_ON_FAILURE"])
    sid=seed["stream_id"]
    from app.runners import stream_runtime_lock, stream_loader
    from app.runners.stream_runner import StreamRunner

    original_load = stream_loader.load_stream_context
    loaded = []
    def observed_load(*args, **kwargs):
        assert StreamRunner.is_lock_held(sid)
        assert stream_runtime_lock.is_held("run", sid)
        context = original_load(*args, **kwargs)
        loaded.append(context.stream["id"])
        return context
    monkeypatch.setattr(stream_loader, "load_stream_context", observed_load)
    received={0:[],1:[]}
    source_paths=[]
    class Fixture(BaseHTTPRequestHandler):
        def log_message(self,*args):
            pass
        def do_GET(self):
            source_paths.append(self.path)
            data=json.dumps({"items":[{"id":"evt-10","message":"first","vendor":"Fixture"},
                                      {"id":"evt-11","message":"second","vendor":"Fixture"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type","application/json")
            self.send_header("Content-Length",str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        def do_POST(self):
            idx=int(self.path.rsplit("/",1)[-1])
            body=json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if not (failure and idx==1):
                received[idx].extend(body if isinstance(body,list) else [body])
            self.send_response(503 if failure and idx==1 else 200)
            self.send_header("Content-Length","0")
            self.end_headers()
    server=ThreadingHTTPServer(("127.0.0.1",0),Fixture)
    thread=threading.Thread(target=server.serve_forever,daemon=True)
    thread.start()
    base=f"http://127.0.0.1:{server.server_port}"
    urls=[]
    try:
        stream=db_session.get(Stream,sid)
        stream.enabled=False
        stream.status="STOPPED"
        source=db_session.get(Source,stream.source_id)
        source.config_json={"base_url":base,"verify_ssl":True,"timeout_seconds":2,"retry_count":0}
        source.auth_json={"auth_type":"no_auth"}
        for i,did in enumerate(seed["destination_ids"]):
            url=f"{base}/ingest/{i}"
            urls.append(url)
            db_session.get(Destination,did).config_json={
                "url":url,"payload_mode":"BATCH_JSON_ARRAY","batch_size":100,
                "timeout_seconds":2,"retry_count":0}
        db_session.commit()
        before=_checkpoint_value(db_session,sid)
        if reserved:
            attempt=ManualRunAttempt(sid,str(uuid4()),"a"*64,fixture_request())
            def loader():
                return stream_loader.load_stream_context(db_session,sid,require_enabled_stream=False)
            summary=StreamRunner().run({"id":sid},db=db_session,context_loader=loader,
                                       manual_attempt=attempt)
            body={**summary,"runtime_run_id":summary["run_id"]}
            db_session.expire_all()
            observed=read_manual_run_evidence(db_session,attempt)
            assert observed.state=="RUNTIME_COMPLETED" and not observed.receiver_confirmed
            assert observed.checkpoint_updated is (not failure)
            assert body["runtime_run_id"]==attempt.run_id
        else:
            res=client.post(f"/api/v1/runtime/streams/{sid}/run-once")
            assert res.status_code==200,res.text
            body=res.json()
        assert body["runtime_run_id"] and body["transaction_committed"]
        assert loaded == [sid]
        assert source_paths==["/events"]
        assert [e["event_id"] for e in received[0]]==["evt-10","evt-11"]
        assert [e["event_id"] for e in received[1]]==([] if failure else ["evt-10","evt-11"])
        db_session.expire_all()
        after=_checkpoint_value(db_session,sid)
        assert body["checkpoint_updated"] is (not failure)
        if failure:
            assert strip_route_delivery_state(after)==before
        else:
            assert after["last_success_event"]["event_id"]=="evt-11"
        logs=_delivery_logs(db_session,sid)
        assert {row.route_id for row in logs if row.stage=="route_send_success"}==(
            {seed["route_ids"][0]} if failure else set(seed["route_ids"]))
        assert not db_session.get(Stream,sid).enabled
        if reserved:
            with pytest.raises(ManualRunRejected,match="ATTEMPT_ALREADY_USED"):
                StreamRunner().run({"id":sid},db=db_session,context_loader=loader,
                                   manual_attempt=replace(attempt,request=fixture_request()))
            assert source_paths==["/events"]
            assert len(received[0])==2 and len(received[1])==(0 if failure else 2)
            assert {row.run_id for row in logs}=={attempt.run_id}
        print("fixture evidence:",body["runtime_run_id"],"fetches",len(source_paths),
              "receipts",[len(received[i]) for i in (0,1)],"checkpoint_updated",body["checkpoint_updated"])
    finally:
        for url in urls:
            invalidate_httpx_client(f"webhook:{url}")
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
