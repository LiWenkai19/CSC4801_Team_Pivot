from sqlmodel import Session, create_engine
from contextlib import contextmanager
from functools import wraps
from app.core.config import settings

engine = create_engine(settings.DATABASE_URL,echo=False,pool_size = 10,max_overflow=20)

def get_db():
    with Session(engine) as session:
        yield session


@contextmanager
def read_snapshot(session: Session):
    """独立只读快照，不改变认证或写入事务的隔离级别。"""
    bind = session.get_bind()
    if bind.dialect.name != "postgresql":
        yield session
        return
    with Session(bind.execution_options(
        isolation_level="REPEATABLE READ", postgresql_readonly=True
    )) as reader:
        yield reader


def consistent_read(action):
    @wraps(action)
    def read(session, *args, **kwargs):
        with read_snapshot(session) as reader:
            return action(reader, *args, **kwargs)
    return read

