from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker
import os

class Base(DeclarativeBase):
    pass


database_url = os.getenv(
    "DATABASE_URL",
    "sqlite:///users.db"
)

engine = create_engine(database_url)

session_local = sessionmaker(bind=engine)