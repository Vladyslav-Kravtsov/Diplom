import os
from sqlalchemy import create_engine
from sqlalchemy.orm import declarative_base, sessionmaker

# Отримуємо повний шлях до папки, де лежить цей файл
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# База буде лежати на один рівень вище папки app (у корені проєкту)
DB_PATH = os.path.join(BASE_DIR, "..", "production.db")

SQLALCHEMY_DATABASE_URL = f"sqlite:///{os.path.abspath(DB_PATH)}"

engine = create_engine(SQLALCHEMY_DATABASE_URL, connect_args={"check_same_thread": False})
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

Base = declarative_base()
