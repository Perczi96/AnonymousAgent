from app.server import _rebind_branch_attachment_owners
from nanomuse.schema import Message


def test_branch_rebinds_attachment_owner_without_moving_shared_file():
    shared_path = "/tmp/shared-branch-attachment.txt"
    attachments = [{"id": "a1", "owner_session_id": "parent", "path": shared_path}]
    message = Message.user("Zobacz załącznik")
    message.meta["attachment_refs"] = [{"id": "a1", "owner_session_id": "parent", "name": "plik.txt"}]
    _rebind_branch_attachment_owners([message], attachments, "child-123")
    assert attachments[0]["owner_session_id"] == "child-123"
    assert attachments[0]["path"] == shared_path
    assert message.meta["attachment_refs"][0]["owner_session_id"] == "child-123"
