from modules.chats.models import AgentMessage, Message, MessageDirectionEnum
from modules.chats.services import save_turn
from modules.utils.database import engine


class RecordingSession:
    def __init__(self) -> None:
        self.calls: list[object] = []

    def add(self, row: object) -> None:
        self.calls.append(row)

    async def flush(self) -> None:
        self.calls.append("flush")

    async def commit(self) -> None:
        self.calls.append("commit")


async def test_save_turn_inserts_the_rows_in_order_and_commits_once():
    # tests/test_chat_store_postgres.py checks the same against a real database.
    agent_message = AgentMessage(user_id=1, message_list="[]")
    outgoing = Message(message="Hi", direction=MessageDirectionEnum.outgoing, user_id=1)
    incoming = Message(message="Hello.", direction=MessageDirectionEnum.incoming, user_id=1)
    session = RecordingSession()

    await save_turn(session, agent_message, outgoing, incoming)

    assert session.calls == [
        agent_message,
        "flush",
        outgoing,
        "flush",
        incoming,
        "flush",
        "commit",
    ]


def test_database_errors_leave_out_the_row_values():
    assert engine.sync_engine.hide_parameters
