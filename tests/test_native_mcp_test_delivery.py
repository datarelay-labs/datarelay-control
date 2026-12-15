"""Private PostgreSQL + test-owned literal loopback receiver qualification."""
import json
import socket
from dataclasses import replace
from datetime import timedelta
from unittest.mock import patch

import pytest
from sqlalchemy import select, update
from sqlalchemy.orm import sessionmaker

from app.audit.models import AuditLog
from app.config_concurrency import as_utc
from app.delivery.syslog_sender import _invalidate_tcp_socket
from app.destinations.models import Destination
from app.native_mcp.test_delivery import (
    OwnedFixtureReceiver, TestDeliveryDraft as DeliveryDraft,
    review_fixture_delivery, send_reviewed_fixture,
)
from app.native_mcp.topology_plan import TopologyRejected
from tests.test_native_mcp_topology_transaction import fixture_request, counts


def seed(db, port, dtype):
    dest=Destination(name="owned fixture",destination_type=dtype,enabled=True,
        config_json={"host":"127.0.0.1","port":port,"timeout_seconds":1},
        rate_limit_json={})
    db.add(dest)
    db.commit()
    draft=DeliveryDraft(destination_id=dest.id,destination_updated_at=as_utc(dest.updated_at),count=3)
    factory=sessionmaker(bind=db.get_bind(),autoflush=False)
    db.rollback()
    return factory,draft,OwnedFixtureReceiver(dtype,port)


def parse(line):
    # Existing syslog formatter may supply a message prefix.
    return json.loads(line[line.index(b"{"):])


@pytest.mark.parametrize("dtype",["SYSLOG_TCP","SYSLOG_UDP"])
def test_actual_receiver_matches_adapter_receipt(db_session,dtype):
    tcp=dtype=="SYSLOG_TCP"
    with socket.socket(socket.AF_INET,socket.SOCK_STREAM if tcp else socket.SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1",0))
        sock.settimeout(2)
        if tcp:
            sock.listen(1)
        port=sock.getsockname()[1]
        factory,draft,target=seed(db_session,port,dtype)
        with factory() as db: before=counts(db)
        attempt=review_fixture_delivery(factory,draft,request=fixture_request(),receiver=target)
        with factory() as db: assert counts(db)==before
        try:
            receipt=send_reviewed_fixture(factory,draft,request=fixture_request(),attempt=attempt,receiver=target)
            assert receipt.send_status=="ADAPTER_COMPLETED" and not receipt.receiver_confirmed
            assert not receipt.activated and not receipt.checkpoint_advanced
            if tcp:
                connection,_=sock.accept()
                with connection:
                    connection.settimeout(2)
                    data=b""
                    while data.count(b"\n")<draft.count:
                        chunk=connection.recv(16384)
                        assert chunk
                        data+=chunk
                    events=[parse(line) for line in data.splitlines()]
            else:
                events=[parse(sock.recv(16384)) for _ in range(draft.count)]
            assert len(events)==3
            assert [e["sequence"] for e in events]==[1,2,3]
            assert all(e["datarelay_test_delivery"] is True for e in events)
            assert {e["test_delivery_id"] for e in events}=={receipt.test_delivery_id}
            with pytest.raises(TopologyRejected,match="ATTEMPT_ALREADY_USED"):
                send_reviewed_fixture(factory,draft,request=fixture_request(),attempt=attempt,receiver=target)
            with factory() as db:
                assert counts(db)=={**before,"audit_logs":1,"platform_audit_events":1}
                assert db.scalar(select(AuditLog.action))=="DESTINATION_TEST_DELIVERY_SENT"
                assert as_utc(db.get(Destination,draft.destination_id).updated_at)==draft.destination_updated_at
        finally:
            if tcp:
                _invalidate_tcp_socket(f"syslog-tcp:127.0.0.1:{port}")


def test_closed_receiver_failure_and_no_repeat(db_session):
    # Keep an owned bound TCP port without listening, so no other receiver is targeted.
    with socket.socket(socket.AF_INET,socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1",0))
        port=sock.getsockname()[1]
        factory,draft,target=seed(db_session,port,"SYSLOG_TCP")
        attempt=review_fixture_delivery(factory,draft,request=fixture_request(),receiver=target)
        receipt=send_reviewed_fixture(factory,draft,request=fixture_request(),attempt=attempt,receiver=target)
        assert receipt.send_status=="SEND_UNCONFIRMED"
        assert receipt.test_delivery_id is None and not receipt.receiver_confirmed
        with pytest.raises(TopologyRejected,match="ATTEMPT_ALREADY_USED"):
            send_reviewed_fixture(factory,draft,request=fixture_request(),attempt=attempt,receiver=target)
        with factory() as db:
            assert db.scalar(select(AuditLog.action))=="DESTINATION_TEST_DELIVERY_FAILED"
            assert counts(db)["checkpoints"]==0


@pytest.mark.parametrize("kind",["stale","changed_config","disabled","count","receiver"])
def test_review_rejects_changed_request_before_sender(db_session,kind):
    with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1",0))
        factory,draft,target=seed(db_session,sock.getsockname()[1],"SYSLOG_UDP")
        attempt=review_fixture_delivery(factory,draft,request=fixture_request(),receiver=target)
        if kind=="count":
            draft=draft.model_copy(update={"count":4})
        elif kind=="receiver":
            target=replace(target,port=target.port-1)
        else:
            values=({"updated_at":draft.destination_updated_at+timedelta(seconds=1)} if kind=="stale"
                else {"config_json":{"host":"127.0.0.1","port":target.port,"timeout_seconds":2},
                      "updated_at":draft.destination_updated_at} if kind=="changed_config"
                else {"enabled":False,"updated_at":draft.destination_updated_at})
            with factory.begin() as db:
                db.execute(update(Destination).where(Destination.id==draft.destination_id).values(**values))
        with patch("app.native_mcp.test_delivery.run_bounded_destination_test_delivery") as send:
            with pytest.raises(TopologyRejected):
                send_reviewed_fixture(factory,draft,request=fixture_request(),attempt=attempt,receiver=target)
            send.assert_not_called()
        with factory() as db: assert counts(db)["audit_logs"]==0
